from datetime import datetime, timedelta, timezone
import unittest

from pve_maint.core import MaintError, api_bool, api_int, resource_rows
from pve_maint.guest_snapshot import make_plan as snapshot_plan
from pve_maint.migration import make_plan
from pve_maint.operations import select_guests
from pve_maint.readonly import health
from tests.test_migration import FakeClient as MigrationClient
from tests.test_readonly import FakeClient as HealthClient
from tests.test_guest_snapshot import FakeClient as SnapshotClient


class ApiTypeTests(unittest.TestCase):
    def test_integer_normalization_never_coerces_bool_float_sign_or_whitespace(self):
        for value in (0, 123, '0', '123', '00123'):
            self.assertEqual(int(value), api_int(value))
        for value in (True, False, 1.0, 1.5, -1, '-1', '+1', ' 1', '1 ', '1.0', '1e2', '１', '', None, [], {}):
            with self.subTest(value=value), self.assertRaises(MaintError):
                api_int(value)
        for value in (True, 1, '1'):
            self.assertTrue(api_bool(value))
        for value in (False, 0, '0'):
            self.assertFalse(api_bool(value))
        with self.assertRaises(MaintError):
            api_bool('2')

    def test_resources_and_selection_use_normalized_ids(self):
        client = MigrationClient()
        for row in client.resources:
            if row.get('type') == 'qemu':
                row['vmid'], row['maxmem'], row['template'] = str(row['vmid']), str(row['maxmem']), '0'
        self.assertEqual(100, select_guests(client, [100])[0]['vmid'])
        plan = make_plan(client, 'alpha', 'beta')
        self.assertTrue(plan['executable'], plan['blockers'])
        self.assertEqual([100, 101], [row['vmid'] for row in plan['vms']])
        for bad in (True, 1.5, '+100'):
            with self.subTest(bad=bad), self.assertRaises(MaintError):
                resource_rows([{'type': 'qemu', 'vmid': bad}])

    def test_ceph_counts_and_completed_task_timestamp_accept_digit_strings(self):
        client = HealthClient()
        ceph = client.data['/nodes/pve1/ceph/status']
        for key in ('num_osds', 'num_up_osds', 'num_in_osds'):
            ceph['osdmap']['osdmap'][key] = str(ceph['osdmap']['osdmap'][key])
        ceph['pgmap']['num_pgs'] = '32'
        ceph['pgmap']['pgs_by_state'][0]['count'] = '32'
        client.data['/nodes/pve1/tasks'] = [{'type': 'qmigrate', 'status': 'OK', 'endtime': '123'}]
        self.assertTrue(health(client, ceph=True)['healthy'])
        ceph['pgmap']['pgs_by_state'][0]['count'] = True
        self.assertFalse(health(client, ceph=True)['healthy'])

    def test_snapshot_feature_and_snapshot_time_accept_numeric_strings(self):
        client = SnapshotClient()
        client.features[100]['hasFeature'] = '1'
        self.assertTrue(snapshot_plan(client, [100], 'maint')['executable'])
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        client.add_snapshot('maint-' + old.strftime('%Y%m%dT%H%M%S%fZ'), str(int(old.timestamp())))
        plan = snapshot_plan(client, [100], 'maint', action='cleanup', older_than_hours=1)
        self.assertTrue(plan['executable'], plan['blockers'])
        self.assertIsInstance(plan['guests'][0]['snapshots'][0]['snaptime'], int)


if __name__ == '__main__':
    unittest.main()
