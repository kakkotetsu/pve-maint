"""Plan and serialize guest snapshot mutations with fresh, conservative checks."""

from datetime import datetime, timezone, timedelta
import math
import re
import time

from .core import MaintError, api_bool, api_int, node_name, now, require
from .migration import Journal, cluster_identity, fingerprint
from . import operations
from .readonly import _object, _online, _rows


KIND = 'pve-guest-snapshot'
_PREFIX = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,15}')
_STAMP = '%Y%m%dT%H%M%S%fZ'


def _time(value):
    try:
        result = datetime.fromisoformat(value)
        require(result.tzinfo is not None, 'Timestamp must include a timezone')
        return result
    except (TypeError, ValueError) as exc:
        raise MaintError('Invalid timestamp') from exc


def _config_hash(config):
    return fingerprint({key: value for key, value in config.items() if key not in ('parent', 'digest')})


def _cluster_ready(status, selected):
    clusters = [row for row in status if row.get('type') == 'cluster']
    require(all(row.get('quorate') in (1, True, '1') for row in clusters), 'Cluster is not quorate')
    nodes = {}
    for row in status:
        if row.get('type') == 'node':
            name = row.get('name') or row.get('node')
            nodes[name] = nodes.get(name, True) and _online(row)
    require(all(nodes.get(row['node']) for row in selected), 'A selected guest node is offline or missing')


def _root(guest):
    return '/nodes/{}/{}/{}'.format(guest['node'], guest['type'], guest['vmid'])


def _base_guest(client, row, ha):
    guest_id = row['vmid']
    require(row.get('type') in ('qemu', 'lxc'), 'Unsupported guest type')
    node_name(row.get('node'))
    require(not row.get('template'), 'Guest {} is a template'.format(guest_id))
    services = [item.get('sid', item.get('id')) for item in _rows(ha)]
    require(all(isinstance(sid, str) and re.fullmatch(r'(?:vm|ct):[1-9][0-9]*', sid) for sid in services),
            'Cannot establish HA ownership from the resource response')
    managed = set(services)
    require('vm:{}'.format(guest_id) not in managed and 'ct:{}'.format(guest_id) not in managed,
            'Guest {} is HA managed'.format(guest_id))
    root = _root(row)
    config = _object(client.get(root + '/config'))
    require(not config.get('template'), 'Guest {} is a template'.format(guest_id))
    require(not config.get('lock') and not config.get('snapstate'), 'Guest {} is locked or has snapshot state'.format(guest_id))
    pending = _rows(client.get(root + '/pending'))
    require(not any('pending' in item or item.get('delete') for item in pending),
            'Guest {} has pending configuration changes'.format(guest_id))
    runtime = _object(client.get(root + '/status/current'))
    status = runtime.get('status')
    require(status in ('running', 'stopped') and status == row.get('status'),
            'Guest {} runtime and resource status differ or are unsupported'.format(guest_id))
    require(row['type'] != 'qemu' or status != 'running' or runtime.get('qmpstatus') == 'running',
            'Guest {} is paused or not running normally'.format(guest_id))
    return {'vmid': guest_id, 'type': row['type'], 'node': row['node'], 'status': status,
            'config_sha256': _config_hash(config)}


def _snapshot_rows(client, root):
    rows = _rows(client.get(root + '/snapshot'))
    names = [item.get('name') for item in rows]
    require(all(isinstance(name, str) and name for name in names) and len(names) == len(set(names)),
            'Malformed or duplicate snapshot names')
    return rows


def _eligible(name, prefix):
    if not isinstance(name, str) or not name.startswith(prefix + '-'):
        return False
    stamp = name[len(prefix) + 1:]
    if not re.fullmatch(r'\d{8}T\d{12}Z', stamp):
        return False
    try:
        return datetime.strptime(stamp, _STAMP).strftime(_STAMP) == stamp
    except ValueError:
        return False


def _snapshot_time(value):
    value = api_int(value, 'snapshot snaptime', 1)
    require(value <= _time(now()).timestamp(),
            'Snapshot has a missing, invalid or future snaptime')
    return value


def _inspect(client, row, ha, action, prefix, snapname, cutoff):
    expected = _base_guest(client, row, ha)
    root = _root(row)
    snapshots = _snapshot_rows(client, root)
    expected['snapshot_names'] = sorted(item['name'] for item in snapshots if item['name'] != 'current')
    expected['snapshots'] = []
    if action == 'create':
        feature = _object(client.get(root + '/feature', feature='snapshot'))
        require(api_bool(feature.get('hasFeature'), 'snapshot hasFeature'),
                'Guest {} does not support snapshots'.format(row['vmid']))
        require(snapname not in expected['snapshot_names'], 'Snapshot name already exists: ' + snapname)
    else:
        for item in snapshots:
            name = item['name']
            if name == 'current' or not _eligible(name, prefix):
                continue
            snaptime = _snapshot_time(item.get('snaptime'))
            if snaptime > _time(cutoff).timestamp():
                continue
            config = _object(client.get(root + '/snapshot/' + name + '/config'))
            require(not config.get('lock') and not config.get('snapstate'), 'Snapshot is locked or incomplete: ' + name)
            require(_snapshot_time(config.get('snaptime')) == snaptime, 'Snapshot time differs between list and config: ' + name)
            expected['snapshots'].append({'name': name, 'snaptime': snaptime,
                                          'config_sha256': _config_hash(config)})
        expected['snapshots'].sort(key=lambda snapshot: (snapshot['snaptime'], snapshot['name']))
    return expected


def make_plan(client, vmid, prefix, mode='online', vmstate=False, action='create',
              older_than_hours=None, *, snapname=None, cutoff=None):
    require(isinstance(prefix, str) and _PREFIX.fullmatch(prefix),
            'Snapshot prefix must start with a letter and contain 1-16 letters, digits, underscores or hyphens')
    require(mode in ('online', 'stopped') and type(vmstate) is bool, 'Invalid snapshot mode or vmstate setting')
    require(action in ('create', 'cleanup'), 'Snapshot action must be create or cleanup')
    created = now()
    if action == 'cleanup':
        require(not vmstate and mode == 'online', 'Cleanup does not accept vmstate or stopped mode')
        require(type(older_than_hours) in (int, float) and math.isfinite(older_than_hours) and older_than_hours > 0,
                'Cleanup requires finite, positive older_than_hours')
        require(snapname is None, 'Cleanup does not accept a snapshot name')
        if cutoff is None:
            try:
                cutoff = (_time(created) - timedelta(hours=older_than_hours)).isoformat()
            except OverflowError as exc:
                raise MaintError('Cleanup age is outside the supported range') from exc
        require(_time(cutoff) <= _time(created), 'Cleanup cutoff must not be in the future')
    else:
        require(older_than_hours is None and cutoff is None, 'Create does not accept cleanup age or cutoff')
        snapname = snapname if snapname is not None else prefix + '-' + _time(created).astimezone(timezone.utc).strftime(_STAMP)
        require(_eligible(snapname, prefix), 'Snapshot name does not match the prefix and UTC timestamp format')
    selected = operations.select_guests(client, vmid)
    status = _rows(client.get('/cluster/status'))
    ha = _rows(client.get('/cluster/ha/resources'))
    blockers, expected = [], []
    try:
        _cluster_ready(status, selected)
    except MaintError as exc:
        blockers.append(str(exc))
    for row in selected:
        try:
            guest = _inspect(client, row, ha, action, prefix, snapname, cutoff)
            require(not vmstate or (row['type'] == 'qemu' and guest['status'] == 'running' and mode == 'online'),
                    'vmstate requires a running QEMU guest in online mode')
            expected.append(guest)
        except (MaintError, ValueError, TypeError, KeyError) as exc:
            blockers.append('Guest {}: {}'.format(row['vmid'], exc))
    warnings = ['Snapshots are not backups. Retained snapshots consume space and I/O and may prevent local disk migration.']
    if vmstate:
        warnings.append('vmstate saves guest RAM, requires additional storage capacity and briefly pauses the guest.')
    if action == 'create' and mode == 'stopped':
        warnings.append('Running guests will be shut down. A failed or uncertain operation may leave a guest stopped; no automatic restart or rollback is attempted.')
    return {'schema': 1, 'kind': KIND, 'created_at': created,
            'cluster_identity': cluster_identity(status), 'vmid': [row['vmid'] for row in selected],
            'prefix': prefix, 'mode': mode, 'vmstate': vmstate, 'action': action,
            'snapname': snapname, 'cutoff': cutoff, 'older_than_hours': older_than_hours,
            'guests': expected, 'blockers': blockers, 'executable': not blockers, 'warnings': warnings}


def list_snapshots(client, vmid):
    report = {'schema': 1, 'captured_at': now(), 'healthy': True, 'guests': [], 'errors': []}
    for row in operations.select_guests(client, vmid):
        try:
            snapshots = _snapshot_rows(client, _root(row))
            report['guests'].append({'vmid': row['vmid'], 'type': row['type'], 'node': row['node'], 'snapshots': snapshots})
        except (MaintError, ValueError, TypeError, KeyError) as exc:
            report['errors'].append({'vmid': row['vmid'], 'error': str(exc)})
    report['healthy'] = not report['errors']
    return report


def refresh_plan(client, plan):
    try:
        operations.check_plan(client, plan, KIND)
        fresh = make_plan(client, **{key: plan[key] for key in
                                    ('vmid', 'prefix', 'mode', 'vmstate', 'action', 'older_than_hours', 'snapname', 'cutoff')})
        require(fresh['executable'], 'Fresh snapshot preflight failed: ' + '; '.join(fresh['blockers']))
        for key in ('cluster_identity', 'vmid', 'guests', 'snapname', 'cutoff'):
            require(fresh[key] == plan.get(key), key + ' changed since planning; generate a new plan')
    except (KeyError, TypeError, ValueError) as exc:
        raise MaintError('Malformed guest snapshot plan') from exc
    return fresh


def _live(client, plan, expected, status=None):
    cluster = _rows(client.get('/cluster/status'))
    require(cluster_identity(cluster) == plan['cluster_identity'], 'Cluster identity changed')
    rows = operations.select_guests(client, [expected['vmid']])
    _cluster_ready(cluster, rows)
    actual = _base_guest(client, rows[0], client.get('/cluster/ha/resources'))
    baseline = {key: expected[key] for key in ('vmid', 'type', 'node', 'status', 'config_sha256')}
    if status is not None:
        baseline['status'] = status
    require(actual == baseline, 'Guest {} changed since planning'.format(expected['vmid']))
    return rows[0]


def _wait_status(client, plan, guest, status, timeout, interval):
    # Resource status is cached; wait only for observations after a successful task.
    deadline = time.monotonic() + timeout
    reader = operations.DeadlineReader(client, deadline)
    while True:
        rows = operations.select_guests(reader, [guest['vmid']])
        row = rows[0]
        require(row['node'] == guest['node'] and row['type'] == guest['type'], 'Guest placement changed')
        runtime = _object(reader.get(_root(guest) + '/status/current'))
        if (row.get('status') == status and runtime.get('status') == status
                and (guest['type'] != 'qemu' or status != 'running' or runtime.get('qmpstatus') == 'running')):
            _live(reader, plan, guest, status)
            require(time.monotonic() <= deadline, 'Read deadline expired; inspect before retrying')
            return
        remaining = deadline - time.monotonic()
        require(remaining > 0, 'Guest did not reach the expected status; inspect before retrying')
        time.sleep(min(interval, remaining))


def _task(client, journal, guest, operation, suffix, params, task_timeout, poll_interval, method='create'):
    qemu = guest['type'] == 'qemu'
    types = {'snapshot': ('qmsnapshot', 'vzsnapshot'), 'delete': ('qmdelsnapshot', 'vzdelsnapshot'),
             'shutdown': ('qmshutdown', 'vzshutdown'), 'start': ('qmstart', 'vzstart')}
    task_type = types[operation][0 if qemu else 1]
    label = operation + ('-' + suffix.rsplit('/', 1)[-1] if operation == 'delete' else '')
    return operations.task(client, journal, guest, label, _root(guest) + suffix, params, task_type,
                           task_timeout=task_timeout, poll_interval=poll_interval, method=method)


def execute(client, plan, journal_path, task_timeout=3600, poll_interval=3):
    operations.wait_settings(task_timeout, poll_interval, minimum=1)
    with Journal(journal_path) as journal:
        refresh_plan(client, plan)
        journal.write('start', plan=plan)
        completed = []
        for expected in plan['guests']:
            row = _live(client, plan, expected)
            actual = _inspect(client, row, client.get('/cluster/ha/resources'), plan['action'],
                              plan['prefix'], plan['snapname'], plan['cutoff'])
            require(actual == expected, 'Guest {} snapshot state changed since planning'.format(expected['vmid']))
            if plan['action'] == 'cleanup':
                for snapshot in expected['snapshots']:
                    _live(client, plan, expected)
                    name = snapshot['name']
                    require(name != 'current' and _eligible(name, plan['prefix']), 'Refusing snapshot outside the cleanup prefix')
                    config = _object(client.get(_root(expected) + '/snapshot/' + name + '/config'))
                    require(_config_hash(config) == snapshot['config_sha256'], 'Snapshot metadata changed before deletion: ' + name)
                    _task(client, journal, expected, 'delete', '/snapshot/' + name, {'force': 0}, task_timeout, poll_interval, 'delete')
                    require(name not in [item['name'] for item in _snapshot_rows(client, _root(expected))], 'Deleted snapshot is still listed: ' + name)
                    _live(client, plan, expected)
                    journal.write('snapshot_deleted', vmid=expected['vmid'], snapname=name)
            else:
                stopped_by_us = plan['mode'] == 'stopped' and expected['status'] == 'running'
                status = expected['status']
                if stopped_by_us:
                    journal.write('shutdown_warning', vmid=expected['vmid'], note='Any later failure may leave this guest stopped; no automatic restart is attempted.')
                    _task(client, journal, expected, 'shutdown', '/status/shutdown',
                          {'forceStop': 0, 'timeout': int(task_timeout)}, task_timeout, poll_interval)
                    status = 'stopped'
                    _wait_status(client, plan, expected, status, task_timeout, poll_interval)
                before = int(_time(now()).timestamp())
                params = {'snapname': plan['snapname']}
                if expected['type'] == 'qemu':
                    params['vmstate'] = int(plan['vmstate'])
                _task(client, journal, expected, 'snapshot', '/snapshot', params, task_timeout, poll_interval)
                config = _object(client.get(_root(expected) + '/snapshot/' + plan['snapname'] + '/config'))
                require(not config.get('lock') and not config.get('snapstate'), 'Created snapshot is locked or incomplete')
                require(_snapshot_time(config.get('snaptime')) >= before, 'Created snapshot has an unexpected snaptime')
                require(bool(config.get('vmstate')) == plan['vmstate'], 'Created snapshot vmstate differs from the plan')
                require(plan['snapname'] in [item['name'] for item in _snapshot_rows(client, _root(expected))], 'Created snapshot is not listed')
                _live(client, plan, expected, status)
                if stopped_by_us:
                    _task(client, journal, expected, 'start', '/status/start', {}, task_timeout, poll_interval)
                    _wait_status(client, plan, expected, 'running', task_timeout, poll_interval)
                journal.write('snapshot_created', vmid=expected['vmid'], snapname=plan['snapname'])
            completed.append(expected['vmid'])
            journal.write('guest_verified', vmid=expected['vmid'])
        result = {'completed': True, 'action': plan['action'], 'vmid': completed, 'snapname': plan['snapname']}
        journal.write('complete', result=result)
        return result
