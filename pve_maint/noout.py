"""Acquire noout with evidence, then consume that evidence once for release."""
import fcntl
import json
import os
import stat
import time
import uuid

from . import operations, readonly
from .core import MaintError, api_bool, node_name, now, require
from .migration import Journal, cluster_identity, fingerprint

KIND = 'pve-noout'
_PATH = '/cluster/ceph/flags/noout'


def _flags(value):
    require(isinstance(value, list) and all(isinstance(row, dict) for row in value),
            'Unsupported Ceph flags response')
    names = [row.get('name') for row in value]
    require(all(isinstance(name, str) and name for name in names)
            and len(names) == len(set(names)) and 'noout' in names,
            'Ceph flags must have distinct names and an explicit noout entry')
    return sorted(row['name'] for row in value if api_bool(row.get('value'), 'Ceph flag value'))


def _flag_list(value):
    require(isinstance(value, list) and all(isinstance(name, str) and name for name in value)
            and value == sorted(set(value)), 'Invalid recorded Ceph flags')
    return value


def _state(client, ceph_node):
    status = client.get('/cluster/status')
    require(isinstance(status, list) and all(isinstance(row, dict) for row in status),
            'Unsupported cluster status')
    identity = cluster_identity(status)
    require(identity and any(row['type'] == 'node' and row.get('name') == ceph_node for row in identity),
            'Ceph node missing from cluster identity')
    ceph = client.get(f'/nodes/{ceph_node}/ceph/status')
    require(isinstance(ceph, dict) and isinstance(ceph.get('fsid'), str) and ceph['fsid'].strip(),
            'Ceph fsid is missing or invalid')
    return identity, ceph['fsid'], _flags(client.get('/cluster/ceph/flags'))


def _open_owner(path, writable=False):
    try:
        fd = os.open(path, (os.O_RDWR | os.O_APPEND if writable else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600,
                    'Owner journal must be a regular file with mode 0600')
            return fd
        except BaseException:
            os.close(fd)
            raise
    except OSError as exc:
        raise MaintError('Cannot securely open owner journal: ' + str(exc)) from exc


def _read_owner(fd):
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        with os.fdopen(os.dup(fd), 'r') as stream:
            rows = [json.loads(line) for line in stream]
        require(rows and all(isinstance(row, dict) for row in rows), 'Malformed owner journal')
        events = [row.get('event') for row in rows]
        require(events in (['start', 'result', 'complete'],
                           ['start', 'submit_intent', 'cli_started', 'result', 'complete']),
                'Owner journal is incomplete, halted, already claimed or malformed')
        plan, result = rows[0]['plan'], rows[-1]['result']
        require(isinstance(plan, dict) and isinstance(result, dict) and rows[-2]['result'] == result,
                'Owner result does not match its complete record')
        require(plan.get('schema') == 1 and plan.get('kind') == KIND and plan.get('action') == 'acquire'
                and plan.get('executable') is True and plan.get('blockers') == []
                and plan.get('owner_journal') is None and plan.get('owner_fingerprint') is None,
                'Owner journal must describe a completed acquire')
        before, after = _flag_list(result['before_flags']), _flag_list(result['after_flags'])
        owned = 'noout' not in before
        require(type(result.get('owned')) is bool and result['owned'] == owned
                and plan.get('owned') == owned and plan.get('before_flags') == before
                and after == sorted(set(before) | {'noout'})
                and result.get('completed') is True and result.get('action') == 'acquire',
                'Invalid owner flag transition')
        for key in ('cluster_identity', 'fsid', 'ownership_id'):
            require(result.get(key) == plan.get(key) and bool(result.get(key)), 'Owner ' + key + ' mismatch')
        require(isinstance(result['fsid'], str) and isinstance(result['cluster_identity'], list)
                and isinstance(result['ownership_id'], str)
                and str(uuid.UUID(result['ownership_id'])) == result['ownership_id'], 'Invalid owner identity')
        require((owned and len(events) == 5 and rows[1].get('path') == _PATH
                 and rows[1].get('method') == 'set' and rows[1].get('params') == {'value': 1}
                 and isinstance(result.get('api_result'), dict)
                 and type(result['api_result'].get('returncode')) is int and result['api_result']['returncode'] == 0)
                or (not owned and len(events) == 3 and result.get('api_result') is None),
                'Owner acquire lacks successful submission evidence')
        return result, fingerprint(rows)
    except (KeyError, TypeError, ValueError, UnicodeError, OSError) as exc:
        raise MaintError('Malformed owner journal') from exc


def _owner(path):
    fd = _open_owner(path)
    try:
        return _read_owner(fd)
    finally:
        os.close(fd)


def make_plan(client, action, ceph_node, owner_journal=None):
    node_name(ceph_node)
    require(action in ('acquire', 'release'), 'Noout action must be acquire or release')
    require((action == 'release') == (owner_journal is not None),
            'Release requires --owner-journal; acquire does not accept it')
    identity, fsid, flags = _state(client, ceph_node)
    blockers, warnings = [], []
    try:
        report = readonly.health(client, ceph=True, ceph_node=ceph_node, allow_ceph_noout=True)
        require(report['healthy'], 'Cluster health gate failed: ' + json.dumps(report, ensure_ascii=False))
    except MaintError as exc:
        (warnings if action == 'release' else blockers).append(str(exc))
    owner_path, owner_hash = None, None
    ownership_id = str(uuid.uuid4())
    owned = 'noout' not in flags
    if action == 'release':
        owner_path = os.path.abspath(owner_journal)
        evidence, owner_hash = _owner(owner_path)
        require(evidence['cluster_identity'] == identity and evidence['fsid'] == fsid,
                'Owner journal belongs to a different cluster or Ceph fsid')
        owned, ownership_id = evidence['owned'], evidence['ownership_id']
        require(flags == evidence['after_flags'], 'Ceph flags changed since acquire')
    return {'schema': 1, 'kind': KIND, 'created_at': now(), 'cluster_identity': identity,
            'fsid': fsid, 'ceph_node': ceph_node, 'action': action, 'before_flags': flags,
            'owned': owned, 'ownership_id': ownership_id, 'owner_journal': owner_path,
            'owner_fingerprint': owner_hash, 'blockers': blockers, 'warnings': warnings, 'executable': not blockers}


def refresh_plan(client, plan):
    try:
        operations.check_plan(client, plan, KIND)
        require(isinstance(plan.get('ownership_id'), str)
                and str(uuid.UUID(plan['ownership_id'])) == plan['ownership_id'], 'Invalid ownership ID')
        fresh = make_plan(client, plan['action'], plan['ceph_node'], plan['owner_journal'])
        require(fresh['executable'], 'Fresh noout preflight failed: ' + '; '.join(fresh['blockers']))
        for key in ('cluster_identity', 'fsid', 'before_flags', 'owned', 'owner_journal', 'owner_fingerprint'):
            require(type(fresh[key]) is type(plan.get(key)) and fresh[key] == plan.get(key),
                    key + ' changed since planning')
        if plan['action'] == 'release':
            require(fresh['ownership_id'] == plan['ownership_id'], 'Owner identity changed')
        fresh['ownership_id'] = plan['ownership_id']
        return fresh
    except (KeyError, TypeError, ValueError) as exc:
        raise MaintError('Malformed noout plan') from exc


def execute(client, plan, journal_path, task_timeout=3600, poll_interval=3):
    operations.wait_settings(task_timeout, poll_interval, minimum=1)
    owner_fd = None
    with Journal(journal_path) as journal:
        try:
            fresh = refresh_plan(client, plan)
            journal.write('start', plan=plan, warnings=fresh['warnings'])
            evidence = None
            if plan['action'] == 'release':
                owner_fd = _open_owner(plan['owner_journal'], writable=True)
                try:
                    fcntl.flock(owner_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise MaintError('Owner journal is locked by another release') from exc
                evidence, owner_hash = _read_owner(owner_fd)
                require(owner_hash == plan['owner_fingerprint'], 'Owner journal changed since planning')
                fresh = refresh_plan(client, plan)
                claim = json.dumps({'at': now(), 'event': 'release_claim', 'journal': journal.path,
                                    'ownership_id': plan['ownership_id']}) + '\n'
                data = claim.encode()
                require(os.write(owner_fd, data) == len(data), 'Incomplete owner release claim')
                os.fsync(owner_fd)
            expected = (sorted(set(plan['before_flags']) | {'noout'}) if plan['action'] == 'acquire'
                        else evidence['before_flags'])
            api_result = None
            if plan['owned']:
                value = int(plan['action'] == 'acquire')
                prefix = journal.path + '.noout'
                journal.write('submit_intent', method='set', path=_PATH, params={'value': value},
                              stdout_log=prefix + '.stdout.log', stderr_log=prefix + '.stderr.log')
                api_result = client.logged_api('set', _PATH, {'value': value}, log_prefix=prefix,
                                              deadline=time.monotonic() + task_timeout,
                                              on_started=lambda **fields: journal.write('cli_started', **fields))
                require(isinstance(api_result, dict) and type(api_result.get('returncode')) is int
                        and api_result['returncode'] == 0, 'Noout CLI failed; ownership outcome unknown')
            identity, fsid, flags = _state(client, plan['ceph_node'])
            require(identity == plan['cluster_identity'] and fsid == plan['fsid'] and flags == expected,
                    'Noout verification failed; ownership outcome unknown')
            result = {'completed': True, 'action': plan['action'], 'owned': plan['owned'],
                      'before_flags': plan['before_flags'], 'after_flags': flags,
                      'cluster_identity': identity, 'fsid': fsid, 'ownership_id': plan['ownership_id'],
                      'api_result': api_result, 'warnings': fresh['warnings']}
            journal.write('result', result=result)
            journal.write('complete', result=result)
            return result
        finally:
            if owner_fd is not None:
                os.close(owner_fd)
