"""Read-only freshness of existing, completed guest backup archives."""

from datetime import datetime, timezone
import math
import re

from .core import MaintError, api_int, node_name, now
from .readonly import _online, _rows


def _ids(values, label):
    result = []
    for value in values:
        if isinstance(value, bool) or not re.fullmatch(r'[1-9][0-9]*', str(value)):
            raise MaintError('{} entries must be positive VM IDs'.format(label))
        value = int(value)
        if value in result:
            raise MaintError('Duplicate {} VM ID: {}'.format(label, value))
        result.append(value)
    return sorted(result)


class _IncompleteArchive(ValueError):
    """PBS lists snapshots without a completed manifest with size 1."""


def _archive_name(row, storage):
    volid = row.get('volid')
    if not isinstance(volid, str) or not volid.startswith(storage + ':backup/'):
        raise ValueError('missing or invalid backup volume ID')
    name = volid.split(':backup/', 1)[1]
    pbs = re.fullmatch(r'(vm|ct)/([1-9][0-9]*)/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', name)
    vzdump = re.fullmatch(
        r'vzdump-(qemu|lxc)-([1-9][0-9]*)-\d{4}_\d{2}_\d{2}-\d{2}_\d{2}_\d{2}\.(vma|tar)(?:\.(?:gz|lzo|zst|bz2))?', name)
    if not (pbs or vzdump):
        raise ValueError('unsupported backup archive type or name')
    return pbs, vzdump


def _owner(row, storage):
    try:
        owner = api_int(row.get('vmid'), 'backup owner VM ID', minimum=1)
        pbs, vzdump = _archive_name(row, storage)
        return owner if owner == int((pbs or vzdump)[2]) else None
    except (MaintError, ValueError):
        return None


def _archive(row, storage, current):
    """Use API ctime, never parse vzdump's node-local filename time as UTC."""
    pbs, vzdump = _archive_name(row, storage)
    if pbs:
        guest_type = {'vm': 'qemu', 'ct': 'lxc'}[pbs[1]]
        if row.get('format') != 'pbs-' + pbs[1]:
            raise ValueError('unsupported or inconsistent PBS backup format')
        size = api_int(row.get('size'), 'PBS manifest size', minimum=1)
        # PBSPlugin maps a missing manifest size to 1, including running snapshots.
    elif vzdump:
        guest_type = vzdump[1]
        if (guest_type == 'qemu' and vzdump[3] != 'vma') or (guest_type == 'lxc' and vzdump[3] != 'tar'):
            raise ValueError('inconsistent vzdump backup format')
    archive_vmid = int((pbs or vzdump)[2])
    if api_int(row.get('vmid'), 'backup owner VM ID', minimum=1) != archive_vmid:
        raise ValueError('backup owner VM ID is missing or inconsistent')
    if row.get('subtype', guest_type) != guest_type:
        raise ValueError('backup guest type is inconsistent')
    ctime = api_int(row.get('ctime'), 'backup ctime', minimum=1)
    if ctime > current:
        raise ValueError('backup ctime must be a positive, non-future UNIX timestamp')
    try:
        timestamp = datetime.fromtimestamp(ctime, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError('backup ctime is outside the supported range') from exc
    if pbs and isinstance(row.get('verification'), dict) and row['verification'].get('state') == 'failed':
        raise ValueError('PBS backup verification failed')
    return archive_vmid, guest_type, ctime, timestamp, bool(pbs and size == 1)


def backup_freshness(client, max_age_hours, vmid=(), exclude=()):
    """Report observed complete backups and whether collection proves the latest."""
    try:
        age_limit = float(max_age_hours)
    except (ValueError, TypeError, OverflowError) as exc:
        raise MaintError('max_age_hours must be finite and positive') from exc
    if isinstance(max_age_hours, bool) or not math.isfinite(age_limit) or age_limit <= 0:
        raise MaintError('max_age_hours must be finite and positive')
    selected, excluded = _ids(vmid, 'vmid'), _ids(exclude, 'exclude')
    if set(selected) & set(excluded):
        raise MaintError('vmid and exclude must not overlap')
    captured_at = now()
    current = datetime.fromisoformat(captured_at).timestamp()
    report = {'schema': 1, 'captured_at': captured_at, 'max_age_hours': age_limit,
              'healthy': False, 'guests': [], 'errors': [], 'warnings': [],
              'latest_backup_basis': 'latest observed completed archive',
              'scope': {'vmid': selected, 'exclude': excluded,
                        'cluster_guest_count': None, 'selected_guest_count': 0}}

    incomplete, invalid = set(), set()

    def error(scope, exc, affected=None, reason='ownership or inventory is uncertain', collection=False):
        report['errors'].append({'scope': scope, 'error': str(exc),
                                 'affected_vmids': sorted(wanted if affected is None else affected),
                                 'scope_reason': reason})
        (incomplete if collection else invalid).update(wanted if affected is None else affected)

    wanted = set(selected)

    try:
        resources = _rows(client.get('/cluster/resources'))
    except (MaintError, ValueError, TypeError, KeyError) as exc:
        error('/cluster/resources', exc)
        return report
    guests = {}
    nodes = {}
    for row in resources:
        try:
            if row.get('type') == 'node':
                name = node_name(row.get('node'))
                nodes[name] = nodes.get(name, True) and _online(row)
            elif row.get('type') in ('qemu', 'lxc'):
                guest_id = api_int(row.get('vmid'), 'guest VM ID', minimum=1)
                if guest_id in guests:
                    raise ValueError('missing, invalid or duplicate guest VM ID')
                node_name(row.get('node'))
                guests[guest_id] = row
        except (MaintError, ValueError, TypeError) as exc:
            error('/cluster/resources', exc)
    report['scope']['cluster_guest_count'] = len(guests)
    unknown = (set(selected) | set(excluded)) - set(guests)
    if unknown:
        raise MaintError('Unknown VM IDs: {}'.format(','.join(map(str, sorted(unknown)))))
    wanted = (set(selected) if selected else set(guests)) - set(excluded)
    for item in report['errors']:
        item['affected_vmids'] = sorted(wanted)
        invalid.update(wanted)
    report['scope']['selected_guest_count'] = len(wanted)
    # Empty clusters and an explicit exclusion of all existing guests are successful no-ops.
    if not wanted:
        report['healthy'] = not report['errors']
        return report
    for guest_id in sorted(wanted):
        guest = guests[guest_id]
        if guest['node'] not in nodes:
            error('/cluster/resources', 'guest node has no node resource: ' + guest['node'],
                  {guest_id}, 'guest node is absent from inventory')
        report['guests'].append({'vmid': guest_id, 'type': guest['type'], 'node': guest['node'],
                                 'template': bool(guest.get('template', 0)), 'latest_backup': None,
                                 'backup_count': 0, 'age_hours': None, 'freshness': 'missing',
                                 'latest_complete': True})
    backups = {guest_id: [] for guest_id in wanted}
    seen = set()
    for node in sorted(nodes):
        if not nodes[node]:
            error('/nodes/' + node, 'node is offline; backup storage could not be enumerated',
                  reason='unlisted storage may contain historical backups of any selected guest', collection=True)
            continue
        path = '/nodes/{}/storage'.format(node)
        try:
            storage_rows = _rows(client.get(path, content='backup', enabled=1))
        except (MaintError, ValueError, TypeError, KeyError) as exc:
            error(path, exc, reason='unlisted storage may contain historical backups of any selected guest', collection=True)
            continue
        for storage_row in storage_rows:
            storage = storage_row.get('storage')
            scope = path + '/' + str(storage)
            try:
                if not isinstance(storage, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]*', storage):
                    raise ValueError('missing or invalid storage ID')
                if storage_row.get('active') not in (1, True, '1'):
                    raise ValueError('backup storage is inactive')
                shared = storage_row.get('shared', 0)
                if shared not in (0, 1, False, True, '0', '1'):
                    raise ValueError('invalid storage shared flag')
                shared = shared in (1, True, '1')
                rows = _rows(client.get(scope + '/content', content='backup'))
            except (MaintError, ValueError, TypeError, KeyError) as exc:
                error(scope, exc, reason='unavailable storage may contain historical backups of any selected guest', collection=True)
                continue
            for archive in rows:
                # Ignore known owners outside the requested scope before validation.
                owner = _owner(archive, storage)
                if owner is not None and owner not in wanted:
                    continue
                try:
                    guest_id, guest_type, ctime, timestamp, pending = _archive(archive, storage, current)
                    if guest_id not in wanted:
                        continue
                    if guests[guest_id]['type'] != guest_type:
                        raise ValueError('backup guest type differs from current guest')
                    if pending:
                        raise _IncompleteArchive('PBS manifest completion not established (size is 1); skipped')
                    key = (None if shared else node, archive['volid'])
                    if key in seen:
                        continue
                    seen.add(key)
                    backups[guest_id].append({'ctime': ctime, 'timestamp': timestamp,
                                              'volid': archive['volid'], 'storage': storage,
                                              'node': node, 'shared': shared})
                except (MaintError, ValueError, TypeError, KeyError) as exc:
                    affected = wanted if owner is None else {owner}
                    detail_scope = scope + '/content/' + str(archive.get('volid'))
                    reason = 'archive owner is unknown' if owner is None else 'archive owner VM ID identifies the affected guest'
                    if isinstance(exc, _IncompleteArchive):
                        report['warnings'].append({'scope': detail_scope, 'warning': str(exc),
                                                   'affected_vmids': sorted(affected), 'scope_reason': reason})
                    else:
                        error(detail_scope, exc, affected, reason)
    for guest in report['guests']:
        candidates = backups[guest['vmid']]
        guest['backup_count'] = len(candidates)
        if candidates:
            latest = max(candidates, key=lambda backup: (backup['ctime'], backup['volid'], backup['node']))
            guest['latest_backup'] = latest
            guest['age_hours'] = (current - latest['ctime']) / 3600
            guest['freshness'] = 'fresh' if guest['age_hours'] <= age_limit else 'stale'
        guest['latest_complete'] = guest['vmid'] not in incomplete | invalid
        if guest['vmid'] in invalid or (guest['vmid'] in incomplete and guest['freshness'] != 'fresh'):
            guest['freshness'] = 'unknown'
    report['healthy'] = not report['errors'] and all(guest['freshness'] == 'fresh' for guest in report['guests'])
    return report
