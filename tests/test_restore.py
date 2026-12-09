import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pve_maint import restore
from pve_maint.core import MaintError
from pve_maint.migration import GIB, fingerprint
from pve_maint.migration import execute
from pve_maint.__main__ import main
from tests.test_migration import FakeClient


class RestoreClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.cluster.append({'type': 'node', 'name': 'gamma', 'id': 'node/gamma',
                             'ip': '192.0.2.3', 'online': 1})
        self.resources.append({'type': 'node', 'node': 'gamma', 'status': 'online'})
        self.resources.append({'type': 'lxc', 'vmid': 102, 'node': 'gamma', 'name': 'ct102',
                               'status': 'stopped', 'maxmem': GIB})
        self.free_by_node = {node: 64 * GIB for node in ('alpha', 'beta', 'gamma')}
        self.calls = []
        self.feasible['allowed_nodes'] = ['alpha', 'beta', 'gamma']
        self.resources[2]['node'] = 'beta'
        self.baseline = {'schema': 1, 'cluster_status': copy.deepcopy(self.cluster),
                         'resources': copy.deepcopy(self.resources), 'captured_at': 'historical'}
        self.baseline['resources'][2]['node'] = 'alpha'
        self.baseline['resources'][3]['node'] = 'gamma'

    def row(self, vmid):
        return next(row for row in self.resources if row.get('vmid') == vmid)

    def saved(self, vmid):
        return next(row for row in self.baseline['resources'] if row.get('vmid') == vmid)

    def get(self, path, **params):
        self.calls.append((path, params))
        if path.startswith('/nodes/') and path.endswith('/status') and len(path.split('/')) == 4:
            node = path.split('/')[2]
            return {'memory': {'free': self.free_by_node[node]}}
        if '/qemu/' in path and path.endswith('/status/current'):
            vmid = int(path.split('/qemu/')[1].split('/')[0])
            row = self.row(vmid)
            return {'status': row['status'], 'qmpstatus': 'paused' if self.paused else row['status'],
                    'maxmem': row.get('maxmem', GIB)}
        return super().get(path, **params)

    def migrate(self, source, target, vmid, **options):
        result = super().migrate(source, target, vmid, **options)
        result['upid'] = result['upid'].replace('UPID:alpha:', 'UPID:' + source + ':')
        return result


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.client = RestoreClient()

    def plan(self, **kwargs):
        return restore.make_plan(self.client, self.client.baseline, **kwargs)

    def test_multiple_routes_and_unchanged_stopped_container(self):
        plan = self.plan()
        self.assertTrue(plan['executable'], plan['blockers'])
        self.assertEqual((plan['schema'], plan['kind']), (4, 'pve-placement-restore'))
        self.assertEqual([(row['vmid'], row['source'], row['target']) for row in plan['moves']],
                         [(100, 'beta', 'alpha'), (101, 'alpha', 'gamma')])
        self.assertEqual([row['vmid'] for row in plan['unchanged']], [102])
        self.assertEqual(plan['selected'], [100, 101, 102])
        self.assertEqual(plan['required_vm_bytes'], {'alpha': GIB, 'gamma': GIB})
        self.assertEqual(plan['baseline_sha256'], fingerprint(plan['baseline']))
        self.assertNotIn('captured_at', plan['baseline'])
        self.assertEqual(self.client.created, [])
        for target in ('alpha', 'gamma'):
            self.assertEqual(sum(path == '/nodes/' + target + '/status'
                                 for path, _ in self.client.calls), 1)
        self.assertFalse(any('/lxc/' in path for path, _ in self.client.calls))

    def test_health_gate_is_called_once(self):
        from pve_maint import readonly
        with patch('pve_maint.restore.readonly.health', wraps=readonly.health) as health:
            self.assertTrue(self.plan()['executable'])
        self.assertEqual(health.call_count, 1)

    def test_already_placed_stopped_and_template_guests_are_unchanged(self):
        for guest_id in (100, 101):
            self.client.row(guest_id).update(node=self.client.saved(guest_id)['node'], status='stopped', template=1)
        plan = self.plan()
        self.assertTrue(plan['executable'], plan['blockers'])
        self.assertEqual(plan['moves'], [])
        self.assertEqual([row['vmid'] for row in plan['unchanged']], [100, 101, 102])
        self.assertEqual(plan['target_free_bytes'], {})

    def test_explicit_selection_exclusion_and_new_guest_reporting(self):
        self.client.resources.append({'type': 'qemu', 'vmid': 999, 'node': 'beta',
                                      'status': 'running', 'name': 'new-guest'})
        plan = self.plan(vmid=[101], exclude=[102])
        self.assertTrue(plan['executable'])
        self.assertEqual(plan['selected'], [101])
        self.assertEqual([row['vmid'] for row in plan['moves']], [101])
        self.assertEqual([row['vmid'] for row in plan['excluded']], [102])
        self.assertEqual([row['vmid'] for row in plan['new_guests']], [999])
        self.assertFalse(any('999/' in path for path, _ in self.client.calls))
        self.assertEqual(self.plan(exclude=[100, 101])['moves'], [])

    def test_wrong_cluster_and_incomplete_baselines_are_rejected(self):
        original = copy.deepcopy(self.client.baseline)
        for failure in ('schema', 'cluster', 'missing-resources', 'missing-status', 'error', 'partial',
                        'duplicate', 'bad-node', 'unknown-node', 'no-node-identity'):
            baseline = copy.deepcopy(original)
            if failure == 'schema':
                baseline['schema'] = 2
            elif failure == 'cluster':
                baseline['cluster_status'][0]['name'] = 'different'
            elif failure.startswith('missing-'):
                del baseline['resources' if failure == 'missing-resources' else 'cluster_status']
            elif failure == 'error':
                baseline['inventory_error'] = ''
            elif failure == 'partial':
                baseline['complete'] = False
            elif failure == 'duplicate':
                baseline['resources'].append(copy.deepcopy(baseline['resources'][2]))
            elif failure == 'bad-node':
                baseline['resources'][2]['node'] = '../bad'
            elif failure == 'unknown-node':
                baseline['resources'][2]['node'] = 'unknown'
            else:
                baseline['cluster_status'] = []
            with self.subTest(failure=failure), self.assertRaises(MaintError):
                restore.make_plan(self.client, baseline)

    def test_invalid_selection_and_memory_or_ceph_settings_rejected(self):
        for kwargs in ({'vmid': [100, 100]}, {'vmid': [999]}, {'exclude': [999]},
                       {'exclude': [True]}, {'vmid': [100], 'exclude': [100]},
                       {'reserve_gib': -1}, {'reserve_gib': True}, {'reserve_gib': float('inf')},
                       {'ceph_node': 'alpha'}, {'allow_ceph_noout': True},
                       {'separate': [[100]]}, {'separate': [[100, 100]]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(MaintError):
                self.plan(**kwargs)

    def test_missing_type_and_name_change_are_blockers(self):
        for failure in ('missing', 'type', 'name'):
            self.client = RestoreClient()
            if failure == 'missing':
                self.client.resources.remove(self.client.row(100))
            elif failure == 'type':
                self.client.row(100)['type'] = 'lxc'
            else:
                self.client.row(100)['name'] = 'reused-id'
            with self.subTest(failure=failure):
                plan = self.plan()
                self.assertFalse(plan['executable'])
                self.assertTrue(any('Guest 100' in error for error in plan['blockers']))
                self.assertNotIn(100, [row['vmid'] for row in plan['moves']])

    def test_known_ineligible_guests_are_skipped_without_blocking_eligible_routes(self):
        for failure in ('stopped', 'ct', 'template', 'ha', 'lock', 'pending', 'local_disks',
                        'local_resources', 'paused', 'target-not-allowed'):
            self.client = RestoreClient()
            if failure == 'stopped':
                self.client.row(100)['status'] = 'stopped'
            elif failure == 'ct':
                self.client.row(100)['type'] = self.client.saved(100)['type'] = 'lxc'
            elif failure == 'template':
                self.client.row(100)['template'] = 1
            elif failure == 'ha':
                self.client.ha = [{'sid': 'vm:100'}]
            elif failure == 'lock':
                self.client.config[100]['lock'] = 'backup'
            elif failure == 'pending':
                self.client.pending = [{'key': 'memory', 'pending': 2048}]
            elif failure in ('local_disks', 'local_resources'):
                self.client.feasible[failure] = ['local']
            elif failure == 'paused':
                self.client.paused = True
            else:
                self.client.feasible['allowed_nodes'] = []
            with self.subTest(failure=failure):
                plan = self.plan()
                self.assertTrue(plan['executable'], plan['blockers'])
                self.assertTrue(plan['skipped'])
                self.assertTrue(all(row['reason'] and row['node'] != row['target'] for row in plan['skipped']))
                self.assertNotIn(100, [row['vmid'] for row in plan['moves']])
                if failure in ('stopped', 'ct', 'template', 'ha', 'lock'):
                    self.assertEqual([101], [row['vmid'] for row in plan['moves']])
                self.assertEqual(self.client.created, [])

    def test_node_membership_online_and_health_failure_block(self):
        for failure in ('offline', 'source-missing', 'quorum'):
            self.client = RestoreClient()
            if failure == 'offline':
                self.client.cluster[1]['online'] = 0
            elif failure == 'source-missing':
                self.client.row(100)['node'] = 'unknown'
            else:
                self.client.cluster[0]['quorate'] = 0
            with self.subTest(failure=failure):
                self.assertFalse(self.plan()['executable'])

    def test_memory_sums_incoming_and_never_credits_outgoing(self):
        self.client.row(101)['node'] = 'gamma'
        self.client.saved(101)['node'] = 'alpha'
        self.client.free_by_node['alpha'] = 9 * GIB
        plan = self.plan()
        self.assertFalse(plan['executable'])
        self.assertEqual(plan['required_vm_bytes']['alpha'], 2 * GIB)
        self.assertEqual(sum(path == '/nodes/alpha/status' for path, _ in self.client.calls), 1)
        self.client = RestoreClient()
        self.client.saved(101)['node'] = 'beta'
        self.client.free_by_node['alpha'] = 0
        plan = self.plan(reserve_gib=0)
        self.assertFalse(plan['executable'])
        self.assertTrue(any('Target alpha free RAM' in error for error in plan['blockers']))

    def test_separation_reorders_routes_and_rejects_cycle(self):
        plan = self.plan(separate=[[100, 101]])
        self.assertTrue(plan['executable'], plan['blockers'])
        self.assertEqual([row['vmid'] for row in plan['moves']], [101, 100])
        self.client.saved(101)['node'] = 'beta'
        plan = self.plan(separate=[[100, 101]])
        self.assertFalse(plan['executable'])
        self.assertTrue(any('No safe migration order' in error for error in plan['blockers']))
        self.assertEqual(len(plan['moves']), 2)
        self.assertFalse(self.plan(separate=[[100, 999]])['executable'])

    def test_initial_separation_violation_is_not_silently_accepted(self):
        self.client.row(100)['node'] = 'alpha'
        report = self.plan(separate=[[100, 101]])
        self.assertFalse(report['executable'])
        self.assertTrue(any('Initial separation' in error for error in report['blockers']))

    def test_refresh_accepts_unchanged_plan_and_ignores_volatile_fields(self):
        plan = self.plan()
        self.client.row(100)['cpu'] = 0.9
        self.client.row(100)['mem'] = 12345
        fresh = restore.refresh_plan(self.client, plan)
        self.assertEqual(fresh['moves'], plan['moves'])
        self.assertEqual(fresh['baseline_sha256'], plan['baseline_sha256'])

    def test_refresh_rejects_planned_config_placement_and_state_drift(self):
        for failure in ('config', 'placement', 'name', 'ha', 'memory', 'maxmem', 'status'):
            self.client = RestoreClient()
            plan = self.plan()
            if failure == 'config':
                self.client.config[100]['memory'] = 2048
            elif failure == 'placement':
                self.client.row(100)['node'] = 'gamma'
            elif failure == 'maxmem':
                self.client.row(100)['maxmem'] *= 2
            elif failure == 'status':
                self.client.row(100)['status'] = 'stopped'
            elif failure == 'name':
                self.client.row(100)['name'] = 'other'
            elif failure == 'ha':
                self.client.ha = [{'sid': 'vm:100'}]
            else:
                self.client.free_by_node['alpha'] = 0
            with self.subTest(failure=failure), self.assertRaises(MaintError):
                restore.refresh_plan(self.client, plan)

    def test_refresh_ignores_guests_outside_moves_and_separation(self):
        self.client.row(100)['status'] = 'stopped'
        plan = self.plan()
        self.assertEqual([101], [row['vmid'] for row in plan['moves']])
        self.client.row(100)['status'] = 'running'
        self.client.row(102).update(status='running', node='beta')
        self.client.resources.append({'type': 'qemu', 'vmid': 999, 'node': 'beta',
                                      'status': 'running', 'name': 'new'})
        fresh = restore.refresh_plan(self.client, plan)
        self.assertEqual(plan['moves'], fresh['moves'])
        self.assertEqual([100], [row['vmid'] for row in fresh['skipped']])

    def test_refresh_separation_scope_tracks_identity_and_node_but_not_status(self):
        plan = self.plan(vmid=[100], separate=[[100, 102]])
        self.client.row(102)['status'] = 'running'
        self.assertEqual(plan['moves'], restore.refresh_plan(self.client, plan)['moves'])
        for field, value in (('node', 'alpha'), ('name', 'renamed'), ('type', 'qemu')):
            self.client = RestoreClient()
            plan = self.plan(vmid=[100], separate=[[100, 102]])
            self.client.row(102)[field] = value
            with self.subTest(field=field), self.assertRaises(MaintError):
                restore.refresh_plan(self.client, plan)

    def test_unknown_or_failed_preflight_is_blocking(self):
        for failure in ('unknown-response', 'unknown-status', 'runtime-status', 'config-shape', 'transport'):
            self.client = RestoreClient()
            if failure == 'unknown-response':
                del self.client.feasible['running']
            elif failure == 'unknown-status':
                self.client.row(100)['status'] = 'mystery'
            get = self.client.get
            def failed_get(path, **params):
                if path.endswith('/config'):
                    if failure == 'transport':
                        raise MaintError('read failed')
                    if failure == 'config-shape':
                        return []
                if path.endswith('/status/current') and failure == 'runtime-status':
                    return {'status': 'running', 'qmpstatus': 'mystery', 'maxmem': GIB}
                return get(path, **params)
            with self.subTest(failure=failure), patch.object(self.client, 'get', side_effect=failed_get):
                plan = self.plan()
                self.assertFalse(plan['executable'])
                self.assertEqual([], plan['skipped'])

    def test_api_integer_strings_are_normalized_and_invalid_numbers_rejected(self):
        def numeric_strings(rows):
            rows = copy.deepcopy(rows)
            for row in rows:
                if row.get('type') in ('qemu', 'lxc'):
                    for key in ('vmid', 'maxmem'):
                        row[key] = str(row[key])
                    row['template'] = '0'
            return rows
        self.client.baseline['resources'] = numeric_strings(self.client.baseline['resources'])
        get = self.client.get
        def numeric_get(path, **params):
            value = get(path, **params)
            return numeric_strings(value) if path == '/cluster/resources' else value
        with patch.object(self.client, 'get', side_effect=numeric_get):
            plan = self.plan()
        self.assertTrue(plan['executable'], plan['blockers'])
        self.assertEqual([100, 101], [row['vmid'] for row in plan['moves']])
        for field in ('vmid', 'maxmem', 'template'):
            for value in (([True] if field != 'template' else []) + [1.5, '-1', '１', '1.0', ' 1']):
                baseline = copy.deepcopy(self.client.baseline)
                baseline['resources'][2][field] = value
                with self.subTest(field=field, value=value), self.assertRaises(MaintError):
                    restore.make_plan(self.client, baseline)

    def test_refresh_rejects_inconsistent_guest_manifest(self):
        for failure in ('duplicate', 'missing', 'outside', 'string', 'overlap'):
            self.client = RestoreClient()
            plan = self.plan()
            if failure == 'duplicate':
                plan['moves'].append(copy.deepcopy(plan['moves'][0]))
            elif failure == 'missing':
                plan['moves'].pop()
            elif failure == 'outside':
                plan['moves'][0]['vmid'] = 999
            elif failure == 'string':
                plan['moves'][0]['vmid'] = '100'
            else:
                plan['skipped'].append(copy.deepcopy(plan['unchanged'][0]))
            with self.subTest(failure=failure), self.assertRaises(MaintError):
                restore.refresh_plan(self.client, plan)

    def test_refresh_rejects_expiry_and_tampered_baseline_or_selection(self):
        for failure in ('expired', 'baseline', 'selected', 'vmid', 'schema', 'cluster'):
            self.client = RestoreClient()
            plan = self.plan()
            if failure == 'expired':
                plan['created_at'] = '2000-01-01T00:00:00+00:00'
            elif failure == 'baseline':
                plan['baseline']['resources'][0]['node'] = 'gamma'
            elif failure == 'selected':
                plan['selected'] = [101]
            elif failure == 'vmid':
                plan['vmid'] = [101]
            elif failure == 'schema':
                plan['schema'] = 3
            else:
                self.client.cluster[0]['name'] = 'other'
            with self.subTest(failure=failure), self.assertRaises(MaintError):
                restore.refresh_plan(self.client, plan)

    def test_existing_migrate_executes_multiple_routes_without_claiming_drain(self):
        plan = self.plan()
        with tempfile.TemporaryDirectory() as directory:
            result = execute(self.client, plan, Path(directory) / 'restore.jsonl')
        self.assertTrue(result['completed'])
        self.assertEqual([100, 101], result['migrated'])
        self.assertEqual([('/nodes/beta/qemu/100/migrate', {'target': 'alpha', 'online': 1}),
                          ('/nodes/alpha/qemu/101/migrate', {'target': 'gamma', 'online': 1})], self.client.created)
        self.assertNotIn('drained', result)
        self.assertEqual('stopped', self.client.row(102)['status'])

    def test_restore_failure_does_not_submit_second_route(self):
        plan = self.plan()
        self.client.task_result = 'failure'
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(MaintError, 'task failed'):
            execute(self.client, plan, Path(directory) / 'failed.jsonl')
        self.assertEqual(1, len(self.client.created))

    def test_restore_with_no_moves_is_successful_without_mutations(self):
        for row in self.client.resources:
            if row.get('vmid') in (100, 101):
                row['node'] = self.client.saved(row['vmid'])['node']
        with tempfile.TemporaryDirectory() as directory:
            report = execute(self.client, self.plan(), Path(directory) / 'noop.jsonl')
        self.assertEqual([], report['migrated'])
        self.assertFalse(report['partial'])
        self.assertEqual([], report['not_restored'])
        self.assertEqual([], self.client.created)

    def test_all_skipped_restore_is_a_partial_noop(self):
        self.client.row(100)['status'] = self.client.row(101)['status'] = 'stopped'
        plan = self.plan()
        self.assertTrue(plan['executable'], plan['blockers'])
        self.assertEqual([100, 101], [row['vmid'] for row in plan['skipped']])
        with tempfile.TemporaryDirectory() as directory:
            result = execute(self.client, plan, Path(directory) / 'partial.jsonl')
        self.assertTrue(result['completed'])
        self.assertTrue(result['partial'])
        self.assertEqual(plan['skipped'], result['skipped'])
        self.assertEqual([100, 101], [row['vmid'] for row in result['not_restored']])
        self.assertTrue(all(row['reason'] and row['node'] != row['target'] for row in result['not_restored']))
        self.assertEqual([], result['migrated'])
        self.assertEqual([], self.client.created)

    def test_malformed_lock_pending_and_ha_are_blockers_not_skips(self):
        for invalid in ({'unexpected': 'shape'}, [], 1, False, 'unknown-lock'):
            with self.subTest(lock=invalid):
                self.client = RestoreClient()
                self.client.config[100]['lock'] = invalid
                plan = self.plan()
                self.assertFalse(plan['executable'])
                self.assertFalse(any(row['vmid'] == 100 for row in plan['skipped']))
        self.client = RestoreClient()
        self.client.pending = [{}]
        self.assertFalse(self.plan()['executable'])
        self.client = RestoreClient()
        self.client.ha = [{'sid': 'unsupported-service'}]
        self.assertFalse(self.plan()['executable'])

    def test_unselected_baseline_guest_is_explicit_in_partial_result(self):
        plan = self.plan(vmid=[101])
        with tempfile.TemporaryDirectory() as directory:
            result = execute(self.client, plan, Path(directory) / 'selected.jsonl')
        self.assertEqual([101], result['migrated'])
        self.assertTrue(result['partial'])
        self.assertEqual([100], [row['vmid'] for row in result['not_restored']])
        self.assertIn('not selected', result['not_restored'][0]['reason'])

    def test_cli_restoration_uses_migrate_dryrun_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / 'plan.json'
            plan.write_text(json.dumps(self.plan()))
            with patch('pve_maint.__main__.Client', return_value=self.client), patch('builtins.print'):
                self.assertEqual(0, main(['migrate', '--plan', str(plan)]))
        self.assertEqual([], self.client.created)


if __name__ == '__main__':
    unittest.main()
