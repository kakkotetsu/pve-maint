"""Plan conservative online migrations back to saved guest placements."""
import math

from . import migration, operations, readonly
from .core import IneligibleGuest, MaintError, node_name, now, require, resource_rows

KIND = 'pve-placement-restore'


def _cluster(value):
    require(isinstance(value, list) and all(isinstance(row, dict) for row in value),
            'Cluster status must be a list of objects')
    nodes = [row for row in value if row.get('type') == 'node']
    require(nodes, 'Cluster identity has no nodes')
    names = [node_name(row.get('name')) for row in nodes]
    require(len(names) == len(set(names)), 'Duplicate cluster node identity')
    require(all(isinstance(row.get('name'), str) and row['name']
                for row in value if row.get('type') == 'cluster'), 'Invalid cluster name')
    return migration.cluster_identity(value)


def _guests(value):
    result = []
    for row in resource_rows(value):
        if row.get('type') not in ('qemu', 'lxc'):
            continue
        node_name(row.get('node'))
        require(isinstance(row.get('name', ''), str), 'Invalid guest name in resources')
        require(isinstance(row.get('status'), str) and row['status'], 'Missing guest status in resources')
        result.append({'type': row['type'], 'vmid': row['vmid'], 'node': row['node'],
                       'name': row.get('name', ''), 'status': row['status'], 'maxmem': row.get('maxmem'),
                       'template': bool(row.get('template', False))})
    require(len(result) == len({row['vmid'] for row in result}), 'Duplicate guest ID in resources')
    return sorted(result, key=lambda row: row['vmid'])


def _baseline(value):
    require(isinstance(value, dict) and value.get('schema') == 1 and 'inventory_error' not in value
            and value.get('complete') is not False, 'Baseline must be a complete schema 1 inventory or snapshot')
    require('cluster_status' in value and 'resources' in value, 'Baseline is missing inventory fields')
    identity = _cluster(value['cluster_status'])
    guests = _guests(value['resources'])
    members = {row['name'] for row in identity if row['type'] == 'node'}
    require(all(row['node'] in members for row in guests), 'Baseline guest node is not a cluster member')
    return {'schema': 1, 'cluster_status': identity, 'resources': guests}


def _ids(value, label, known):
    require(isinstance(value, (list, tuple)) and all(type(item) is int and item > 0 for item in value)
            and len(value) == len(set(value)), label + ' must contain distinct positive guest IDs')
    require(set(value) <= known, label + ' contains a guest absent from the baseline')
    return list(value)


def _order(resources, moves, separate, blockers):
    try:
        migration.validate_separation(resources, separate)
    except MaintError as exc:
        blockers.append('Initial separation constraint failed: ' + str(exc))
    simulated = [dict(row) for row in resources]
    pending = sorted(moves, key=lambda row: row['vmid'])
    ordered = []
    while pending:
        for move in pending:
            try:
                migration.validate_separation(simulated, separate, move['vmid'], move['target'])
            except MaintError:
                continue
            ordered.append(move)
            pending.remove(move)
            next(row for row in simulated if row['vmid'] == move['vmid'])['node'] = move['target']
            break
        else:
            blockers.append('No safe migration order satisfies separation; temporary-node moves are not planned')
            return ordered + pending
    try:
        migration.validate_separation(simulated, separate)
    except MaintError as exc:
        blockers.append(str(exc))
    return ordered


def make_plan(client, baseline, vmid=(), exclude=(), reserve_gib=8, separate=(), ceph=False,
              ceph_node=None, allow_ceph_noout=False, *, planned_ids=None):
    baseline = _baseline(baseline)
    require(type(reserve_gib) in (int, float) and math.isfinite(reserve_gib) and reserve_gib >= 0,
            'Invalid memory reserve')
    require(type(ceph) is bool and type(allow_ceph_noout) is bool, 'Invalid Ceph policy')
    require(ceph or not (ceph_node or allow_ceph_noout), 'Ceph options require --ceph')
    if ceph_node is not None:
        node_name(ceph_node)
    original = {row['vmid']: row for row in baseline['resources']}
    vmid = _ids(vmid, '--vmid', set(original))
    exclude = _ids(exclude, '--exclude', set(original))
    require(not set(vmid) & set(exclude), '--vmid and --exclude must not overlap')
    require(isinstance(separate, (list, tuple)) and all(isinstance(group, (list, tuple))
            and len(group) >= 2 and all(type(item) is int and item > 0 for item in group)
            and len(group) == len(set(group)) for group in separate), 'Invalid separation groups')
    separate = [list(group) for group in separate]
    status = client.get('/cluster/status')
    identity = _cluster(status)
    require(identity == baseline['cluster_status'], 'Baseline belongs to a different cluster identity')
    current = _guests(client.get('/cluster/resources'))
    by_id = {row['vmid']: row for row in current}
    nodes = {row['name']: row for row in status if row.get('type') == 'node'}
    selected = sorted((set(vmid) if vmid else set(original)) - set(exclude))
    candidates = selected if planned_ids is None else _ids(planned_ids, 'Planned moves', set(selected))
    blockers, unchanged, skipped, moves = [], [], [], []
    try:
        report = readonly.health(client, ceph=ceph, ceph_node=ceph_node, allow_ceph_noout=allow_ceph_noout)
        require(report['healthy'], 'Cluster health gate failed: ' + str(report))
    except MaintError as exc:
        blockers.append(str(exc))
    ha = client.get('/cluster/ha/resources') if candidates else []
    for guest_id in candidates:
        saved, row = original[guest_id], by_id.get(guest_id)
        try:
            require(row is not None, 'Guest is missing from current resources')
            require(row['type'] == saved['type'], 'Guest type changed since baseline')
            require(row['name'] == saved['name'],
                    'Guest name changed since baseline; identity is uncertain')
            source, target = row['node'], saved['node']
            require(all(name in nodes and nodes[name].get('online') in (1, True, '1')
                        for name in (source, target)), 'Source and target must be online cluster members')
            if source == target:
                unchanged.append(row)
                continue
            expected = migration.vm_preflight(client, source, target, guest_id, current, ha)
            moves.append({**expected, 'source': source, 'target': target})
        except IneligibleGuest as exc:
            skipped.append({key: row[key] for key in ('vmid', 'type', 'node', 'status')}
                           | {'target': target, 'reason': exc.reason})
        except (MaintError, KeyError, TypeError, ValueError) as exc:
            blockers.append('Guest {}: {}'.format(guest_id, exc))
    free, required = {}, {}
    for move in moves:
        target = move['target']
        required[target] = required.get(target, 0) + move['maxmem']
    for target in sorted(required):
        try:
            free[target] = migration.target_free(client, target)
            require(free[target] >= required[target] + int(reserve_gib * migration.GIB),
                    'Target {} free RAM {} < incoming VM maximum RAM {} + reserve {}'.format(
                        target, free[target], required[target], int(reserve_gib * migration.GIB)))
        except (MaintError, TypeError, ValueError) as exc:
            blockers.append(str(exc))
    moves = _order(current, moves, separate, blockers)
    scope = {item for group in separate for item in group}
    scope_guests = [{key: row[key] for key in ('vmid', 'type', 'node', 'name')}
                    for row in current if row['vmid'] in scope]
    return {'schema': 4, 'kind': KIND, 'created_at': now(), 'cluster_identity': identity,
            'baseline': baseline, 'baseline_sha256': migration.fingerprint(baseline),
            'vmid': vmid, 'exclude': exclude, 'selected': selected, 'reserve_gib': reserve_gib,
            'separate': separate, 'ceph': ceph, 'ceph_node': ceph_node,
            'allow_ceph_noout': allow_ceph_noout, 'moves': moves, 'current_guests': current,
            'unchanged': unchanged, 'skipped': skipped, 'scope_guests': scope_guests,
            'excluded': [original[item] for item in sorted(exclude)],
            'new_guests': [row for row in current if row['vmid'] not in original],
            'target_free_bytes': free, 'required_vm_bytes': required,
            'blockers': blockers, 'executable': not blockers}


def refresh_plan(client, plan):
    try:
        operations.check_plan(client, plan, KIND, schema=4)
        require(migration.fingerprint(plan['baseline']) == plan['baseline_sha256'], 'Baseline fingerprint changed')
        original = {row['vmid'] for row in _baseline(plan['baseline'])['resources']}
        selected = sorted((set(_ids(plan['vmid'], '--vmid', original)) if plan['vmid'] else original)
                          - set(_ids(plan['exclude'], '--exclude', original)))
        require(plan['selected'] == selected and all(type(item) is int for item in plan['selected']),
                'Selected guest IDs changed')
        reports = [plan[key] for key in ('moves', 'skipped', 'unchanged')]
        require(all(isinstance(rows, list) and all(isinstance(row, dict) for row in rows) for rows in reports),
                'Invalid restore guest reports')
        reported = [row['vmid'] for rows in reports for row in rows]
        require(sorted(_ids(reported, 'Restore guest reports', set(selected))) == selected,
                'Restore guest reports do not match selection')
        move_ids = [row['vmid'] for row in plan['moves']]
        fresh = make_plan(client, planned_ids=move_ids, **{key: plan[key] for key in
                                    ('baseline', 'vmid', 'exclude', 'reserve_gib', 'separate', 'ceph',
                                     'ceph_node', 'allow_ceph_noout')})
        require(fresh['executable'], 'Fresh restore preflight failed: ' + '; '.join(fresh['blockers']))
        for key in ('baseline_sha256', 'cluster_identity', 'moves', 'scope_guests',
                    'vmid', 'exclude', 'selected', 'excluded'):
            require(fresh[key] == plan.get(key), key + ' changed since planning; generate a new plan')
        # These reports describe the reviewed selection, including guests outside execution scope.
        fresh.update({key: plan[key] for key in ('skipped', 'unchanged')})
        return fresh
    except (KeyError, TypeError, ValueError) as exc:
        raise MaintError('Malformed placement restore plan') from exc
