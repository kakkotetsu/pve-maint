import copy
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pve_maint.core import Client, MaintError, save_json
from pve_maint.migration import execute, make_plan, refresh_plan
from pve_maint.__main__ import main


class FakeClient:
    def __init__(self):
        self.cluster = [{'type': 'cluster', 'name': 'test', 'quorate': 1},
                        {'type': 'node', 'name': 'alpha', 'id': 'node/alpha', 'ip': '192.0.2.1', 'online': 1},
                        {'type': 'node', 'name': 'beta', 'id': 'node/beta', 'ip': '192.0.2.2', 'online': 1}]
        self.resources = [{'type': 'node', 'node': name, 'status': 'online'} for name in ('alpha', 'beta')]
        self.resources += [{'type': 'qemu', 'vmid': vmid, 'node': 'alpha', 'name': f'vm{vmid}',
                            'status': 'running', 'maxmem': 1024 ** 3} for vmid in (100, 101)]
        self.config = {vmid: {'memory': 1024, 'digest': f'digest-{vmid}'} for vmid in (100, 101)}
        self.pending = []
        self.ha = []
        self.feasible = {'running': 1, 'allowed_nodes': ['beta'], 'local_disks': [], 'local_resources': []}
        self.free = 64 * 1024 ** 3
        self.created = []
        self.task_result = 'OK'
        self.task_running = False
        self.uncertain = False
        self.paused = False
        self.arrival = False

    def get(self, path, **params):
        if path == '/cluster/status':
            return copy.deepcopy(self.cluster)
        if path == '/cluster/resources':
            return copy.deepcopy(self.resources)
        if path == '/cluster/ha/resources':
            return copy.deepcopy(self.ha)
        if '/tasks/UPID:' in path:
            return {'status': 'running'} if self.task_running else {'status': 'stopped', 'exitstatus': self.task_result}
        if path.endswith('/tasks'):
            return []
        if path.endswith('/storage'):
            return [{'storage': 'shared', 'active': 1}]
        if path == '/nodes/beta/status':
            return {'memory': {'free': self.free}}
        if '/qemu/' in path:
            vmid = int(path.split('/qemu/')[1].split('/')[0])
            if path.endswith('/config'):
                return copy.deepcopy(self.config[vmid])
            if path.endswith('/pending'):
                return copy.deepcopy(self.pending)
            if path.endswith('/migrate'):
                return copy.deepcopy(self.feasible)
            if path.endswith('/status/current'):
                return {'status': 'running', 'qmpstatus': 'paused' if self.paused else 'running', 'maxmem': 1024 ** 3}
        raise AssertionError((path, params))

    def migrate(self, source, target, vmid, *, log_prefix, deadline, on_started):
        path = f'/nodes/{source}/qemu/{vmid}/migrate'
        params = {'target': target, 'online': 1}
        self.created.append((path, params))
        on_started(pid=123, stdout_log=log_prefix + '.stdout.log', stderr_log=log_prefix + '.stderr.log')
        if self.uncertain:
            raise MaintError('Transport timeout; outcome unknown')
        if self.task_result == 'OK' and not self.task_running:
            next(row for row in self.resources if row.get('vmid') == vmid)['node'] = params['target']
        if self.arrival:
            self.resources.append({'type': 'qemu', 'vmid': 999, 'node': 'alpha', 'status': 'running'})
            self.arrival = False
        return {'upid': f'UPID:alpha:1234:1234:1234:qmigrate:{vmid}:root@pam:', 'returncode': 0}


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.journal = os.path.join(self.directory.name, 'journal.jsonl')

    def plan(self, **kwargs):
        return make_plan(self.client, 'alpha', 'beta', **kwargs)

    def test_plan_is_readonly_order_and_skips(self):
        plan = self.plan(last=[100], exclude=[101])
        self.assertTrue(plan['executable'])
        self.assertEqual([100], [row['vmid'] for row in plan['vms']])
        self.assertEqual('excluded', plan['skipped'][0]['reason'])
        self.assertEqual([], self.client.created)

    def test_plan_refuses_local_storage_ha_pending_paused_and_containers(self):
        for change in ('local_disks', 'local_resources', 'ha', 'pending', 'paused', 'container'):
            with self.subTest(change=change):
                self.client = FakeClient()
                if change in ('local_disks', 'local_resources'):
                    self.client.feasible[change] = ['local']
                elif change == 'ha':
                    self.client.ha = [{'sid': 'vm:100'}]
                elif change == 'pending':
                    self.client.pending = [{'key': 'memory', 'pending': 2048}]
                elif change == 'paused':
                    self.client.paused = True
                else:
                    self.client.resources[-1]['type'] = 'lxc'
                self.assertFalse(self.plan()['executable'])
                self.assertEqual([], self.client.created)

    def test_memory_and_separation_are_gates(self):
        self.assertFalse(self.plan(separate=[[100, 101]])['executable'])
        self.client.free = 9 * 1024 ** 3
        self.assertFalse(self.plan()['executable'])

    def test_detects_separation_violation_at_destination(self):
        self.client.resources[-1]['node'] = 'beta'
        plan = self.plan(separate=[[100, 101]])
        self.assertFalse(plan['executable'])
        self.assertTrue(any('Separation' in error for error in plan['blockers']))

    def test_stale_config_identity_and_new_guest_prevent_submission(self):
        for change in ('config', 'identity', 'guest'):
            with self.subTest(change=change):
                self.client = FakeClient()
                plan = self.plan()
                if change == 'config':
                    self.client.config[100]['memory'] = 2048
                elif change == 'identity':
                    self.client.cluster[1]['ip'] = '192.0.2.9'
                else:
                    self.client.resources.append({'type': 'lxc', 'vmid': 777, 'node': 'alpha', 'status': 'running'})
                with self.assertRaises(MaintError):
                    refresh_plan(self.client, plan)
                self.assertEqual([], self.client.created)

    def test_expired_plan_fails(self):
        plan = self.plan()
        plan['created_at'] = '2000-01-01T00:00:00+00:00'
        with self.assertRaisesRegex(MaintError, 'expired'):
            refresh_plan(self.client, plan)

    def test_sequential_success_and_private_journal(self):
        result = execute(self.client, self.plan(last=[100]), self.journal, poll_interval=.001)
        self.assertEqual([101, 100], result['migrated'])
        self.assertTrue(result['drained'])
        self.assertEqual(0o600, os.stat(self.journal).st_mode & 0o777)
        with open(self.journal) as stream:
            records = [json.loads(line) for line in stream]
        self.assertEqual('complete', records[-1]['event'])
        self.assertEqual(2, sum(row['event'] == 'task_identified' for row in records))
        self.assertEqual(2, sum(row['event'] == 'cli_started' for row in records))
        self.assertTrue(all(call[1] == {'target': 'beta', 'online': 1} for call in self.client.created))

    def test_excluded_vm_not_claimed_drained(self):
        result = execute(self.client, self.plan(exclude=[101]), self.journal, poll_interval=.001)
        self.assertFalse(result['drained'])
        self.assertEqual([100], result['migrated'])

    def test_task_failure_halts_before_second_vm(self):
        plan = self.plan()
        self.client.task_result = 'migration failed'
        with self.assertRaisesRegex(MaintError, 'task failed'):
            execute(self.client, plan, self.journal, poll_interval=.001)
        self.assertEqual(1, len(self.client.created))
        with open(self.journal) as stream:
            records = [json.loads(line) for line in stream]
        self.assertEqual('halted', records[-1]['event'])

    def test_uncertain_submission_is_never_retried(self):
        plan = self.plan()
        self.client.uncertain = True
        with self.assertRaisesRegex(MaintError, 'unknown'):
            execute(self.client, plan, self.journal, poll_interval=.001)
        self.assertEqual(1, len(self.client.created))

    def test_timeout_does_not_cancel_or_continue(self):
        plan = self.plan()
        self.client.task_running = True
        with self.assertRaisesRegex(MaintError, 'may still run'):
            execute(self.client, plan, self.journal, task_timeout=.0001, poll_interval=.001)
        self.assertEqual(1, len(self.client.created))

    def test_poll_sleep_is_bounded_by_remaining_deadline(self):
        plan = self.plan()
        self.client.task_running = True
        clock = [100]
        def advance(seconds):
            clock[0] += seconds
        with patch('pve_maint.migration.time.monotonic', side_effect=lambda: clock[0]), \
                patch('pve_maint.migration.time.sleep', side_effect=advance) as sleep:
            with self.assertRaisesRegex(MaintError, 'may still run'):
                execute(self.client, plan, self.journal, task_timeout=1, poll_interval=3600)
        sleep.assert_called_once_with(1)
        self.assertEqual(1, len(self.client.created))

    def test_new_arrival_prevents_drain_success(self):
        plan = self.plan()
        self.client.arrival = True
        with self.assertRaisesRegex(MaintError, 'Running guests remain'):
            execute(self.client, plan, self.journal, poll_interval=.001)

    def test_existing_evidence_prevents_submission(self):
        save_json(self.journal, {})
        with self.assertRaises(FileExistsError):
            execute(self.client, self.plan(), self.journal)
        self.assertEqual([], self.client.created)

    def test_cli_migrate_defaults_to_dryrun(self):
        path = os.path.join(self.directory.name, 'plan.json')
        save_json(path, self.plan())
        with patch('pve_maint.__main__.Client', return_value=self.client), patch('builtins.print'):
            self.assertEqual(0, main(['migrate', '--plan', path]))
        self.assertEqual([], self.client.created)

    def test_missing_or_malformed_feasibility_fields_block_explicitly(self):
        for field in ('running', 'allowed_nodes', 'local_disks', 'local_resources'):
            with self.subTest(field=field):
                self.client = FakeClient()
                del self.client.feasible[field]
                plan = self.plan()
                self.assertFalse(plan['executable'])
                self.assertTrue(any('missing ' + field in error for error in plan['blockers']))
                self.assertEqual([], self.client.created)
        self.client = FakeClient()
        self.client.feasible['allowed_nodes'] = {'beta': {}}
        self.assertIn('field types', self.plan()['blockers'][0])

    def test_not_allowed_nodes_empty_entry_does_not_block_allowed_target(self):
        self.client.feasible['not_allowed_nodes'] = {'beta': {}}
        self.assertTrue(self.plan()['executable'])

    def test_old_plan_schema_rejected(self):
        plan = self.plan()
        plan['schema'] = 1
        with self.assertRaisesRegex(MaintError, 'fresh schema 2'):
            refresh_plan(self.client, plan)

    def test_cli_reserves_output_before_api_work(self):
        path = os.path.join(self.directory.name, 'existing.json')
        save_json(path, {'keep': True})
        with patch('pve_maint.__main__.Client') as client, patch('sys.stderr'):
            self.assertEqual(2, main(['migrate-plan', '--source', 'alpha', '--target', 'beta', '--output', path]))
        client.assert_not_called()
        with open(path) as stream:
            self.assertEqual({'keep': True}, json.load(stream))

    def test_cli_retains_failed_report(self):
        path = os.path.join(self.directory.name, 'failed.json')
        with patch('pve_maint.__main__.Client', side_effect=MaintError('unavailable')), patch('sys.stderr'):
            self.assertEqual(2, main(['inventory', '--output', path]))
        with open(path) as stream:
            self.assertEqual({'complete': False, 'error': 'unavailable'}, json.load(stream))


class TransportTests(unittest.TestCase):
    def test_ssh_quotes_remote_arguments_and_uses_trusted_hosts(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, '{}', '')) as run:
            Client(ssh='pve-admin', sudo=True).run(['printf', '%s', '$(touch /tmp/never); `id`'])
        argv = run.call_args.args[0]
        self.assertIn('StrictHostKeyChecking=yes', argv)
        self.assertEqual("sudo -n -- printf %s '$(touch /tmp/never); `id`'", argv[-1])
        self.assertNotIn('shell', run.call_args.kwargs)

    def test_nonzero_and_timeout_fail_closed(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', 'no access')):
            with self.assertRaises(MaintError):
                Client().get('/cluster/status')
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('pvesh', 1)):
            with self.assertRaisesRegex(MaintError, 'outcome is unknown'):
                Client().get('/cluster/status')

    def test_generic_create_cannot_use_read_timeout_for_mutation(self):
        with patch('subprocess.run') as run:
            with self.assertRaisesRegex(MaintError, 'dedicated synchronous'):
                Client().create('/nodes/alpha/qemu/100/migrate', target='beta', online=1)
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
