"""Plan a node evacuation, then submit and verify one online QEMU task at a time."""
import hashlib
import json
import math
import os
import re
import time

from .core import IneligibleGuest, MaintError, api_bool, api_int, node_name, now, require, resource_rows

GIB = 1024 ** 3


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def cluster_identity(status):
    return sorted([{k: row[k] for k in ('type', 'name', 'id', 'ip', 'nodeid') if k in row}
                   for row in status if row.get('type') in ('cluster', 'node')],
                  key=lambda row: (row['type'], row.get('name', '')))


def guests(resources):
    rows = [row for row in resource_rows(resources) if row.get('type') in ('qemu', 'lxc')]
    require(len(rows) == len({row['vmid'] for row in rows}), 'Duplicate guest IDs in resources')
    return {row['vmid']: row for row in rows}


def eligible(condition, reason):
    if not condition:
        raise IneligibleGuest(reason)


def validate_separation(resources, separate, moving=None, target=None):
    by_id = guests(resources)
    for group in separate:
        require(len(group) >= 2 and len(group) == len(set(group)), 'Separation groups need distinct VM IDs')
        locations = []
        for vmid in group:
            require(vmid in by_id, f'Separation VM {vmid} is missing')
            locations.append(target if vmid == moving else by_id[vmid]['node'])
        require(len(locations) == len(set(locations)), f'Separation would be violated for {group}')


def vm_preflight(client, source, target, vmid, resources, ha):
    row = guests(resources).get(vmid)
    require(row is not None and row.get('node') == source, f'VM {vmid} is missing or moved from {source}')
    eligible(row.get('type') == 'qemu', 'unsupported guest type (online QEMU only)')
    require(row.get('status') in ('running', 'stopped'), 'Unsupported guest runtime status')
    eligible(row.get('status') == 'running', 'guest is not running')
    eligible(not row.get('template'), 'guest is a template')
    require(isinstance(ha, list) and all(isinstance(entry, dict) and
            isinstance(entry.get('sid', entry.get('id')), str) and
            re.fullmatch(r'(vm|ct):[1-9][0-9]*', entry.get('sid', entry.get('id'))) for entry in ha), 'Unsupported HA response')
    managed = {entry.get('sid', entry.get('id')) for entry in ha}
    eligible(f'vm:{vmid}' not in managed, 'guest is HA managed')
    root = f'/nodes/{source}/qemu/{vmid}'
    config = client.get(root + '/config')
    require(isinstance(config, dict), 'Unsupported guest config response')
    eligible(not api_bool(config.get('template', False), 'template'), 'guest is a template')
    require(config.get('lock') is None or config['lock'] in
            ('backup', 'clone', 'create', 'migrate', 'rollback', 'snapshot', 'snapshot-delete', 'suspending', 'suspended'),
            'Unsupported guest lock response')
    eligible(not config.get('lock'), 'guest is locked')
    pending = client.get(root + '/pending')
    require(isinstance(pending, list) and all(isinstance(item, dict) and
            isinstance(item.get('key'), str) and item['key'] for item in pending), 'Unsupported pending response')
    eligible(not any('pending' in item or item.get('delete') for item in pending), 'guest has pending configuration changes')
    feasibility = client.get(root + '/migrate', target=target)
    require(isinstance(feasibility, dict), f'VM {vmid}: unsupported migration response (expected object)')
    for field in ('running', 'allowed_nodes', 'local_disks', 'local_resources'):
        require(field in feasibility, f'VM {vmid}: unsupported migration response; missing {field}')
    running = api_bool(feasibility['running'], 'migration running')
    require(isinstance(feasibility['allowed_nodes'], list)
            and all(isinstance(node, str) for node in feasibility['allowed_nodes'])
            and isinstance(feasibility['local_disks'], list)
            and isinstance(feasibility['local_resources'], list),
            f'VM {vmid}: unsupported migration response field types')
    eligible(running and target in feasibility['allowed_nodes'], 'online migration target is not allowed')
    eligible(not feasibility['local_disks'] and not feasibility['local_resources'], 'guest has local disks/resources')
    runtime = client.get(root + '/status/current')
    require(isinstance(runtime, dict) and runtime.get('status') in ('running', 'stopped'), 'Unsupported guest runtime response')
    if runtime['status'] == 'running':
        require(runtime.get('qmpstatus') in ('running', 'paused', 'suspended'), 'Unsupported QMP runtime status')
    eligible(runtime.get('status') == 'running' and runtime.get('qmpstatus') == 'running', 'guest is paused or not running normally')
    memory = api_int(runtime.get('maxmem', row.get('maxmem')), 'configured memory', 1)
    return {'vmid': vmid, 'name': row.get('name', ''), 'maxmem': memory,
            'config_sha256': fingerprint(config)}


def cluster_gate(client, source, target, ceph, ceph_node=None, allow_ceph_noout=False):
    from .readonly import health
    report = health(client, ceph=ceph, ceph_node=ceph_node, allow_ceph_noout=allow_ceph_noout)
    require(report['healthy'], 'Cluster health gate failed: ' + json.dumps(report, ensure_ascii=False))
    nodes = {row['name']: row for row in client.get('/cluster/status') if row.get('type') == 'node'}
    require(all(node in nodes and nodes[node].get('online') == 1 for node in (source, target)),
            'Source and target must be online members of the same cluster')


def target_free(client, target):
    status = client.get(f'/nodes/{target}/status')
    return api_int(status.get('memory', {}).get('free'), 'target memory.free')


def make_plan(client, source, target, exclude=(), last=(), separate=(), reserve_gib=8, ceph=False,
              ceph_node=None, allow_ceph_noout=False):
    node_name(source)
    node_name(target)
    require(source != target, 'Source and target must differ')
    require(ceph or not (ceph_node or allow_ceph_noout), 'Ceph options require --ceph')
    if ceph_node is not None:
        node_name(ceph_node)
    require(math.isfinite(reserve_gib) and reserve_gib >= 0, 'Invalid memory reserve')
    require(len(last) == len(set(last)), 'Duplicate --last VM IDs')
    status = client.get('/cluster/status')
    resources = resource_rows(client.get('/cluster/resources'))
    ha = client.get('/cluster/ha/resources')
    blockers = []
    try:
        cluster_gate(client, source, target, ceph, ceph_node, allow_ceph_noout)
        validate_separation(resources, separate)
    except MaintError as error:
        blockers.append(str(error))
    local = [row for row in resources if row.get('node') == source and row.get('type') in ('qemu', 'lxc')]
    skipped = [{'vmid': row['vmid'], 'type': row['type'], 'status': row.get('status'),
                'reason': 'excluded' if row['vmid'] in exclude else 'not running'}
               for row in local if row['vmid'] in exclude or row.get('status') != 'running']
    selected = [row for row in local if row.get('status') == 'running' and row['vmid'] not in exclude]
    ids = {row['vmid'] for row in selected}
    require(set(last) <= ids, '--last includes a VM not selected on the source')
    require(set(exclude) <= {row['vmid'] for row in local}, '--exclude includes a VM not on the source')
    order = sorted(ids - set(last)) + list(last)
    rows = []
    simulated = [dict(row) for row in resources]
    for vmid in order:
        try:
            row = vm_preflight(client, source, target, vmid, resources, ha)
            validate_separation(simulated, separate, vmid, target)
            rows.append(row)
            next(item for item in simulated if item.get('vmid') == vmid)['node'] = target
        except MaintError as error:
            blockers.append(f'VM {vmid}: {error}')
    free = target_free(client, target)
    needed = sum(row['maxmem'] for row in rows)
    reserve = int(reserve_gib * GIB)
    if free < needed + reserve:
        blockers.append(f'Target free RAM {free} < VM maximum RAM {needed} + reserve {reserve}')
    skipped.sort(key=lambda row: row['vmid'])
    return {'schema': 2, 'kind': 'pve-online-evacuation', 'created_at': now(),
            'cluster_identity': cluster_identity(status), 'source': source, 'target': target,
            'exclude': list(exclude), 'last': list(last), 'separate': [list(group) for group in separate],
            'reserve_gib': reserve_gib, 'ceph': ceph, 'ceph_node': ceph_node,
            'allow_ceph_noout': allow_ceph_noout, 'vms': rows, 'skipped': skipped,
            'target_free_bytes': free, 'required_vm_bytes': needed,
            'blockers': blockers, 'executable': not blockers}


def validate_plan(plan):
    try:
        from .operations import plan_header
        plan_header(plan, 'pve-online-evacuation', schema=2, unsupported='Unsupported migration plan; generate a fresh schema 2 plan')
        for key in ('source', 'target'):
            node_name(plan.get(key))
        require(plan['source'] != plan['target'], 'Source and target must differ')
        require(isinstance(plan['ceph'], bool), 'Invalid ceph setting')
        require(isinstance(plan['allow_ceph_noout'], bool), 'Invalid Ceph noout policy')
        if plan['ceph_node'] is not None:
            node_name(plan['ceph_node'])
        require(plan['ceph'] or not (plan['ceph_node'] or plan['allow_ceph_noout']), 'Ceph options require --ceph')
        require(isinstance(plan['reserve_gib'], (int, float)) and math.isfinite(plan['reserve_gib'])
                and plan['reserve_gib'] >= 0, 'Invalid reserve')
        for key in ('exclude', 'last'):
            require(isinstance(plan[key], list) and all(type(v) is int and v > 0 for v in plan[key]),
                    'Invalid VM ID list')
        require(isinstance(plan['separate'], list) and all(isinstance(group, list) and
                all(type(v) is int and v > 0 for v in group) for group in plan['separate']), 'Invalid separation')
        require(isinstance(plan['vms'], list) and all(isinstance(row, dict) and
                type(row.get('vmid')) is int and row['vmid'] > 0 for row in plan['vms']), 'Invalid VM list')
    except (KeyError, TypeError, ValueError) as error:
        raise MaintError('Malformed migration plan') from error


def refresh_plan(client, plan):
    if isinstance(plan, dict) and plan.get('kind') == 'pve-placement-restore':
        from . import restore
        return restore.refresh_plan(client, plan)
    validate_plan(plan)
    fresh = make_plan(client, **{key: plan[key] for key in
                               ('source', 'target', 'exclude', 'last', 'separate', 'reserve_gib',
                                'ceph', 'ceph_node', 'allow_ceph_noout')})
    require(fresh['executable'], 'Fresh preflight failed: ' + json.dumps(fresh['blockers'], ensure_ascii=False))
    for key in ('cluster_identity', 'vms', 'skipped'):
        require(fresh[key] == plan.get(key), f'{key} changed since planning; generate a new plan')
    return fresh


class Journal:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.stream = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w')

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        if kind is not None:
            try:
                self.write('halted', error=str(error) or kind.__name__,
                           note='Outcome may be unknown; task may still run and a guest may remain stopped. '
                                'With nested SSH, downstream SSH/pvesh may continue or stop; this is even less '
                                'certain than a single SSH hop. Stopping local waiting cannot stop remote processes. '
                                'No automatic retry/cancel/restart/rollback. Inspect task, logs and guest state.')
            except OSError:
                pass
        self.close()

    def write(self, event, **fields):
        self.stream.write(json.dumps({'at': now(), 'event': event, **fields}, ensure_ascii=False) + '\n')
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def close(self):
        self.stream.close()


def execute(client, plan, journal_path, task_timeout=3600, poll_interval=3):
    """Never retry a mutation, cancel a PVE task, or resume from an uncertain task."""
    from .operations import wait_settings, wait_task
    wait_settings(task_timeout, poll_interval)
    with Journal(journal_path) as journal:  # reserve evidence before submitting anything
        refresh_plan(client, plan)
        journal.write('start', plan=plan)
        restoring = plan.get('kind') == 'pve-placement-restore'
        moves = plan['moves'] if restoring else [dict(row, source=plan['source'], target=plan['target']) for row in plan['vms']]
        for move in moves:
            source, target = move['source'], move['target']
            expected = {key: move[key] for key in ('vmid', 'name', 'maxmem', 'config_sha256')}
            vmid = expected['vmid']
            # No earlier result substitutes for a fresh check immediately before each VM.
            require(cluster_identity(client.get('/cluster/status')) == plan['cluster_identity'], 'Cluster identity changed')
            cluster_gate(client, source, target, plan['ceph'], plan['ceph_node'], plan['allow_ceph_noout'])
            resources = client.get('/cluster/resources')
            actual = vm_preflight(client, source, target, vmid, resources, client.get('/cluster/ha/resources'))
            require(actual == expected, f'VM {vmid} changed since planning')
            validate_separation(resources, plan['separate'], vmid, target)
            require(target_free(client, target) >= actual['maxmem'] + int(plan['reserve_gib'] * GIB),
                    'Insufficient target RAM')
            deadline = time.monotonic() + task_timeout
            log_prefix = os.path.abspath(str(journal_path) + f'.vm-{vmid}')
            journal.write('submit_intent', vmid=vmid, source=source, target=target,
                          stdout_log=log_prefix + '.stdout.log', stderr_log=log_prefix + '.stderr.log')
            result = client.migrate(source, target, vmid, log_prefix=log_prefix, deadline=deadline,
                                    on_started=lambda **fields: journal.write('cli_started', vmid=vmid, **fields))
            journal.write('task_identified', vmid=vmid, **result)
            wait_task(client, journal, source, vmid, 'migration', result, deadline, poll_interval)
            # Check the authoritative runtime on the destination, not only cluster's cached resources.
            runtime = client.get(f'/nodes/{target}/qemu/{vmid}/status/current')
            require(runtime.get('status') == 'running' and runtime.get('qmpstatus') == 'running',
                    f'VM {vmid}: target is not running normally')
            for attempt in range(10):
                observed = client.get('/cluster/resources')
                located = guests(observed).get(vmid, {})
                if located.get('node') == target and located.get('status') == 'running':
                    break
                remaining = deadline - time.monotonic()
                if attempt < 9 and remaining > 0:
                    time.sleep(min(poll_interval, remaining))
                else:
                    break
            require(located.get('node') == target and located.get('status') == 'running',
                    f'VM {vmid}: target placement verification failed')
            validate_separation(observed, plan['separate'])
            cluster_gate(client, source, target, plan['ceph'], plan['ceph_node'], plan['allow_ceph_noout'])
            journal.write('vm_verified', vmid=vmid, target=target)
        observed = resource_rows(client.get('/cluster/resources'))
        if restoring:
            by_id = guests(observed)
            for move in moves:
                row = by_id.get(move['vmid'], {})
                require(row.get('node') == move['target'] and row.get('status') == 'running',
                        'Restored placement changed before completion')
            validate_separation(observed, plan['separate'])
            reasons = {row['vmid']: row['reason'] for row in plan['skipped']}
            reasons.update({row['vmid']: 'excluded from plan' for row in plan['excluded']})
            not_restored = [{'vmid': row['vmid'], 'node': by_id.get(row['vmid'], {}).get('node'),
                             'target': row['node'], 'reason': reasons.get(row['vmid'],
                              'not selected for restoration' if row['vmid'] not in plan['selected'] else 'outside frozen moves')}
                            for row in plan['baseline']['resources'] if by_id.get(row['vmid'], {}).get('node') != row['node']]
            result = {'completed': True, 'kind': plan['kind'], 'migrated': [row['vmid'] for row in moves],
                      'restored': [{'vmid': row['vmid'], 'node': row['target']} for row in moves],
                      'skipped': plan['skipped'], 'excluded': plan['excluded'], 'not_restored': not_restored,
                      'partial': bool(plan['skipped'] or plan['excluded'] or not_restored)}
        else:
            remaining = [row for row in observed if row.get('node') == plan['source']
                         and row.get('type') in ('qemu', 'lxc') and row.get('status') == 'running']
            unexpected = [row['vmid'] for row in remaining if int(row['vmid']) not in plan['exclude']]
            require(not unexpected, f'Running guests remain on source: {unexpected}')
            result = {'completed': True, 'source': plan['source'], 'target': plan['target'],
                      'migrated': [row['vmid'] for row in moves], 'remaining_running': remaining,
                      'drained': not remaining}
        journal.write('complete', result=result)
        return result
