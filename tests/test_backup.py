import copy
import unittest
from unittest.mock import patch

from pve_maint.backup import backup_freshness
from pve_maint.core import MaintError


NOW = 1800000000


def archive(vmid=100, kind='qemu', ctime=NOW - 3600, storage='archive', pbs=False):
    if pbs:
        tag = {'qemu': 'vm', 'lxc': 'ct'}[kind]
        name = '{}/{}/2027-01-01T00:00:00Z'.format(tag, vmid)
        fmt = 'pbs-' + tag
    else:
        fmt = 'vma' if kind == 'qemu' else 'tar'
        name = 'vzdump-{}-{}-2027_01_01-00_00_00.{}.zst'.format(kind, vmid, fmt)
    return {'vmid': vmid, 'volid': storage + ':backup/' + name, 'format': fmt,
            'ctime': ctime, 'size': 4096, 'subtype': kind}


class FakeClient:
    def __init__(self):
        self.data = {
            '/cluster/resources': [
                {'type': 'node', 'node': 'node-a', 'status': 'online'},
                {'type': 'qemu', 'vmid': 100, 'node': 'node-a'},
                {'type': 'lxc', 'vmid': 101, 'node': 'node-a', 'template': 1}],
            '/nodes/node-a/storage': [{'storage': 'archive', 'active': 1, 'shared': 0}],
            '/nodes/node-a/storage/archive/content': [archive(), archive(101, 'lxc', pbs=True)],
        }
        self.calls = []

    def get(self, path, **params):
        self.calls.append((path, params))
        value = self.data[path]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch('pve_maint.backup.now', return_value='2027-01-15T08:00:00+00:00')
        self.clock.start()
        self.addCleanup(self.clock.stop)
        # Keep the fixture clock explicitly tied to a UNIX timestamp.
        from datetime import datetime
        self.assertEqual(datetime.fromisoformat('2027-01-15T08:00:00+00:00').timestamp(), NOW)

    def test_fresh_vzdump_pbs_and_templates_and_query_parameters(self):
        client = FakeClient()
        report = backup_freshness(client, 24)
        self.assertTrue(report['healthy'])
        self.assertEqual(report['schema'], 1)
        self.assertEqual([g['type'] for g in report['guests']], ['qemu', 'lxc'])
        self.assertTrue(report['guests'][1]['template'])
        self.assertEqual(report['guests'][0]['age_hours'], 1)
        self.assertEqual(report['guests'][0]['latest_backup']['storage'], 'archive')
        self.assertIn(('/nodes/node-a/storage', {'content': 'backup', 'enabled': 1}), client.calls)
        self.assertIn(('/nodes/node-a/storage/archive/content', {'content': 'backup'}), client.calls)
        self.assertFalse(any('task' in path for path, _ in client.calls))

    def test_fresh_boundary_stale_and_missing(self):
        client = FakeClient()
        self.assertTrue(backup_freshness(client, 1)['healthy'])
        report = backup_freshness(client, 0.5)
        self.assertFalse(report['healthy'])
        self.assertEqual(report['guests'][0]['freshness'], 'stale')
        client.data['/nodes/node-a/storage/archive/content'] = []
        report = backup_freshness(client, 24)
        self.assertFalse(report['healthy'])
        self.assertEqual(report['guests'][0]['freshness'], 'missing')
        self.assertIsNone(report['guests'][0]['latest_backup'])
        self.assertEqual(report['errors'], [])

    def test_latest_existing_backup_not_task_history(self):
        client = FakeClient()
        old = archive(ctime=NOW - 172800)
        client.data['/nodes/node-a/storage/archive/content'] = [old]
        report = backup_freshness(client, 24, vmid=(100,))
        self.assertEqual(report['guests'][0]['latest_backup']['ctime'], old['ctime'])
        self.assertFalse(report['healthy'])
        new = archive(ctime=NOW - 300)
        new['volid'] = new['volid'].replace('00_00_00', '01_00_00')
        client.data['/nodes/node-a/storage/archive/content'].append(new)
        self.assertEqual(backup_freshness(client, 24, vmid=(100,))['guests'][0]['latest_backup']['ctime'], new['ctime'])

    def test_selection_exclusion_and_invalid_ids(self):
        for kwargs in ({'vmid': (100,)}, {'exclude': (101,)}):
            report = backup_freshness(FakeClient(), 24, **kwargs)
            self.assertEqual([guest['vmid'] for guest in report['guests']], [100])
            self.assertTrue(report['healthy'])
        for kwargs in ({'vmid': (999,)}, {'exclude': (999,)}, {'vmid': (100, 100)},
                       {'exclude': (100, 100)}, {'vmid': (100,), 'exclude': (100,)},
                       {'vmid': (True,)}, {'exclude': ('-1',)}, {'vmid': (1.5,)}):
            with self.subTest(kwargs=kwargs), self.assertRaises(MaintError):
                backup_freshness(FakeClient(), 24, **kwargs)
        report = backup_freshness(FakeClient(), 24, exclude=(100, 101))
        self.assertTrue(report['healthy'])
        self.assertEqual(report['scope']['selected_guest_count'], 0)
        client = FakeClient()
        client.data['/cluster/resources'] = []
        self.assertTrue(backup_freshness(client, 24)['healthy'])
        with self.assertRaises(MaintError):
            backup_freshness(client, 24, vmid=(100,))

    def test_invalid_age_rejected_before_api(self):
        for age in (0, -1, float('nan'), float('inf'), -float('inf'), True, None, 'bad'):
            client = FakeClient()
            with self.subTest(age=age), self.assertRaises(MaintError):
                backup_freshness(client, age)
            self.assertEqual(client.calls, [])

    def test_shared_dedup_local_node_separation(self):
        for shared, count in ((1, 1), (0, 2)):
            client = FakeClient()
            client.data['/cluster/resources'].append({'type': 'node', 'node': 'node-b', 'status': 'online'})
            for node in ('node-a', 'node-b'):
                client.data['/nodes/{}/storage'.format(node)] = [{'storage': 'archive', 'active': 1, 'shared': shared}]
                client.data['/nodes/{}/storage/archive/content'.format(node)] = [archive()]
            report = backup_freshness(client, 24, vmid=(100,))
            self.assertTrue(report['healthy'])
            self.assertEqual(report['guests'][0]['backup_count'], count)

    def test_incomplete_collection_retains_proven_freshness_but_latest_unknown(self):
        for failure in ('offline', 'inactive', 'storage-api', 'content-api', 'malformed'):
            with self.subTest(failure=failure):
                client = FakeClient()
                client.data['/cluster/resources'].append({'type': 'node', 'node': 'node-b', 'status': 'online'})
                client.data['/nodes/node-b/storage'] = [{'storage': 'archive', 'active': 1}]
                client.data['/nodes/node-b/storage/archive/content'] = []
                if failure == 'offline':
                    client.data['/cluster/resources'][-1]['status'] = 'offline'
                elif failure == 'inactive':
                    client.data['/nodes/node-b/storage'][0]['active'] = 0
                elif failure == 'storage-api':
                    client.data['/nodes/node-b/storage'] = MaintError('storage unavailable')
                elif failure == 'content-api':
                    client.data['/nodes/node-b/storage/archive/content'] = MaintError('content unavailable')
                else:
                    client.data['/nodes/node-b/storage'] = {}
                report = backup_freshness(client, 24)
                self.assertFalse(report['healthy'])
                self.assertTrue(report['errors'])
                self.assertEqual(report['guests'][0]['freshness'], 'fresh')
                self.assertFalse(report['guests'][0]['latest_complete'])
                self.assertIsNotNone(report['guests'][0]['latest_backup'])
                self.assertEqual(report['errors'][0]['affected_vmids'], [100, 101])
                self.assertIn('historical', report['errors'][0]['scope_reason'])
                report = backup_freshness(client, 0.5)
                self.assertEqual(report['guests'][0]['freshness'], 'unknown')

    def test_bad_timestamps_and_archive_types_fail_closed(self):
        mutations = [{'ctime': value} for value in (None, True, 0, -1, NOW + 1, float('nan'))]
        mutations += [{'volid': 'archive:backup/vzdump-openvz-100-2027_01_01-00_00_00.tar.gz'},
                      {'volid': 'archive:backup/vzdump-qemu-100-2027_01_01-00_00_00.vma.dat'},
                      {'vmid': None}, {'subtype': 'lxc'}, {'volid': 'other:backup/unknown'}]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                client = FakeClient()
                client.data['/nodes/node-a/storage/archive/content'][0].update(mutation)
                report = backup_freshness(client, 24)
                self.assertFalse(report['healthy'])
                self.assertEqual(report['guests'][0]['freshness'], 'unknown')
                self.assertTrue(report['errors'])

    def test_pbs_incomplete_failed_verification_and_unverified(self):
        for mutation in ({'size': None}, {'size': 0}, {'format': 'pbs-host'},
                         {'verification': {'state': 'failed'}}):
            with self.subTest(mutation=mutation):
                client = FakeClient()
                client.data['/nodes/node-a/storage/archive/content'][1].update(mutation)
                report = backup_freshness(client, 24)
                self.assertFalse(report['healthy'])
                self.assertTrue(report['errors'])
        client = FakeClient()
        client.data['/nodes/node-a/storage/archive/content'][1]['verification'] = {'state': 'ok'}
        self.assertTrue(backup_freshness(client, 24)['healthy'])
        del client.data['/nodes/node-a/storage/archive/content'][1]['verification']
        self.assertTrue(backup_freshness(client, 24)['healthy'])

    def test_numeric_strings_normalized_and_bad_api_integer_types_rejected(self):
        client = FakeClient()
        for row in client.data['/cluster/resources']:
            if 'vmid' in row:
                row['vmid'] = str(row['vmid'])
        for row in client.data['/nodes/node-a/storage/archive/content']:
            for key in ('vmid', 'ctime', 'size'):
                row[key] = str(row[key])
        report = backup_freshness(client, 24)
        self.assertTrue(report['healthy'])
        self.assertEqual(report['guests'][0]['vmid'], 100)
        self.assertEqual(report['guests'][0]['latest_backup']['ctime'], NOW - 3600)
        # A numeric string owner outside selection must be ignored before archive validation.
        client.data['/nodes/node-a/storage/archive/content'][1]['ctime'] = 'bad'
        self.assertTrue(backup_freshness(client, 24, vmid=(100,))['healthy'])
        for field in ('vmid', 'ctime', 'size'):
            for value in (True, 100.0, '-1', '+100', ' 100', '100 ', '1.0', '1e2', '１００'):
                with self.subTest(field=field, value=value):
                    client = FakeClient()
                    client.data['/nodes/node-a/storage/archive/content'][1][field] = value
                    report = backup_freshness(client, 24)
                    self.assertFalse(report['healthy'])
                    self.assertTrue(report['errors'])
        for value in (True, 100.0, '+100', ' 100', '1.0', '1e2', '１００'):
            with self.subTest(resource_vmid=value):
                client = FakeClient()
                client.data['/cluster/resources'][1]['vmid'] = value
                self.assertFalse(backup_freshness(client, 24)['healthy'])

    def test_archive_error_only_affects_known_owner_and_unknown_owner_affects_all(self):
        for owner, affected in (('101', [101]), (None, [100, 101])):
            with self.subTest(owner=owner):
                client = FakeClient()
                client.data['/nodes/node-a/storage/archive/content'][1].update(vmid=owner, ctime=NOW + 1)
                report = backup_freshness(client, 24)
                self.assertEqual(report['errors'][0]['affected_vmids'], affected)
                self.assertTrue(report['errors'][0]['scope_reason'])
                self.assertEqual(report['guests'][0]['freshness'], 'unknown' if owner is None else 'fresh')
                self.assertEqual(report['guests'][1]['freshness'], 'unknown')

    def test_inconsistent_archive_owner_is_unknown_even_when_row_owner_is_excluded(self):
        client = FakeClient()
        client.data['/nodes/node-a/storage/archive/content'][0]['vmid'] = '101'
        report = backup_freshness(client, 24, vmid=(100,))
        self.assertFalse(report['healthy'])
        self.assertEqual(report['guests'][0]['freshness'], 'unknown')
        self.assertEqual(report['errors'][0]['affected_vmids'], [100])
        self.assertEqual(report['errors'][0]['scope_reason'], 'archive owner is unknown')

    def test_pbs_in_progress_warns_and_previous_completed_backup_can_be_fresh(self):
        client = FakeClient()
        rows = client.data['/nodes/node-a/storage/archive/content']
        pending = archive(101, 'lxc', ctime=NOW - 60, pbs=True)
        pending.update(size='1')
        rows.append(pending)
        report = backup_freshness(client, 24)
        self.assertTrue(report['healthy'])
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['warnings'][0]['affected_vmids'], [101])
        self.assertEqual(report['guests'][1]['backup_count'], 1)
        self.assertTrue(report['guests'][1]['latest_complete'])
        rows.remove(rows[1])
        report = backup_freshness(client, 24)
        self.assertFalse(report['healthy'])
        self.assertEqual(report['guests'][1]['freshness'], 'missing')
        # In-progress classification must not hide other archive errors.
        for mutation in ({'verification': {'state': 'failed'}}, {'ctime': NOW + 1}):
            with self.subTest(mutation=mutation):
                original = copy.deepcopy(pending)
                pending.update(mutation)
                report = backup_freshness(client, 24)
                self.assertTrue(report['errors'])
                self.assertEqual(report['guests'][1]['freshness'], 'unknown')
                pending.clear()
                pending.update(original)

    def test_unavailable_local_storage_may_contain_backups_of_moved_guests(self):
        client = FakeClient()
        client.data['/cluster/resources'].append({'type': 'node', 'node': 'node-b', 'status': 'online'})
        client.data['/nodes/node-b/storage'] = [{'storage': 'old-local', 'active': 1, 'shared': 0}]
        client.data['/nodes/node-b/storage/old-local/content'] = MaintError('unavailable')
        client.data['/nodes/node-a/storage/archive/content'] = [archive(101, 'lxc', pbs=True)]
        report = backup_freshness(client, 24)
        self.assertEqual(report['errors'][0]['affected_vmids'], [100, 101])
        self.assertEqual(report['guests'][0]['freshness'], 'unknown')
        self.assertEqual(report['guests'][1]['freshness'], 'fresh')
        self.assertFalse(report['guests'][1]['latest_complete'])

    def test_resources_failure_and_missing_guest_node(self):
        for data in (MaintError('resources unavailable'), {}, [{'type': 'qemu', 'vmid': 100, 'node': 'node-a'}]):
            client = FakeClient()
            client.data['/cluster/resources'] = data
            report = backup_freshness(client, 24)
            self.assertFalse(report['healthy'])
            self.assertTrue(report['errors'])


if __name__ == '__main__':
    unittest.main()
