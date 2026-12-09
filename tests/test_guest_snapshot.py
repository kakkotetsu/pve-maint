import copy
from datetime import datetime, timezone, timedelta
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from pve_maint.core import MaintError, now
from pve_maint import guest_snapshot as snapshot


class FakeClient:
    def __init__(self, kind='qemu', status='running'):
        self.resources = [{'type': 'node', 'node': 'node-a', 'status': 'online'},
                          {'type': kind, 'vmid': 100, 'node': 'node-a', 'status': status}]
        self.cluster = [{'type': 'cluster', 'name': 'lab', 'quorate': 1},
                        {'type': 'node', 'name': 'node-a', 'id': 'node/node-a', 'online': 1}]
        self.ha = []
        self.configs = {100: {'memory': 1024, 'digest': 'initial'}}
        self.pending = {100: []}
        self.snapshots = {100: {}}
        self.features = {100: {'hasFeature': 1}}
        self.qmpstatus = 'running'
        self.calls = []
        self.tasks = []
        self.fail_operation = None
        self.failure = 'task'
        self.after_task = None
        self.task_states = {}
        self.snapshot_config_mutation = {}
        self.get_hook = None

    def add_guest(self, vmid, kind='qemu', status='running'):
        self.resources.append({'type': kind, 'vmid': vmid, 'node': 'node-a', 'status': status})
        self.configs[vmid] = {'memory': 1024}
        self.pending[vmid] = []
        self.snapshots[vmid] = {}
        self.features[vmid] = {'hasFeature': 1}

    def add_snapshot(self, name, snaptime, vmid=100, **config):
        self.snapshots[vmid][name] = {'memory': 1024, 'snaptime': snaptime, **config}

    def get(self, path, **params):
        self.calls.append((path, params))
        if self.get_hook:
            self.get_hook(path, params)
        if path == '/cluster/status':
            return copy.deepcopy(self.cluster)
        if path == '/cluster/resources':
            return copy.deepcopy(self.resources)
        if path == '/cluster/ha/resources':
            return copy.deepcopy(self.ha)
        if '/tasks/' in path:
            return copy.deepcopy(self.task_states[path.split('/tasks/')[1].removesuffix('/status')])
        parts = path.split('/')
        vmid = int(parts[4])
        tail = '/'.join(parts[5:])
        row = next(row for row in self.resources if row.get('vmid') == vmid)
        if tail == 'config':
            result = self.configs[vmid]
        elif tail == 'pending':
            result = self.pending[vmid]
        elif tail == 'status/current':
            result = {'status': row['status']}
            if row['type'] == 'qemu' and row['status'] == 'running':
                result['qmpstatus'] = self.qmpstatus
        elif tail == 'feature':
            result = self.features[vmid]
        elif tail == 'snapshot':
            result = [{'name': name, 'snaptime': cfg['snaptime']} for name, cfg in self.snapshots[vmid].items()]
            result.append({'name': 'current', 'parent': self.configs[vmid].get('parent')})
        elif tail.startswith('snapshot/') and tail.endswith('/config'):
            name = tail.split('/')[1]
            result = self.snapshots[vmid][name]
        else:
            raise AssertionError('Unexpected GET: ' + path)
        if isinstance(result, Exception):
            raise result
        return copy.deepcopy(result)

    def task(self, method, path, params, **kwargs):
        parts = path.split('/')
        vmid = int(parts[4])
        tail = '/'.join(parts[5:])
        operation = 'delete' if method == 'delete' else ('snapshot' if tail == 'snapshot' else parts[-1])
        self.tasks.append({'vmid': vmid, 'operation': operation, 'method': method,
                           'params': dict(params), 'task_type': kwargs['task_type'], 'path': path})
        if self.fail_operation == operation and self.failure == 'unknown':
            raise MaintError('Task outcome unknown')
        row = next(row for row in self.resources if row.get('vmid') == vmid)
        if operation == 'shutdown':
            row['status'] = 'stopped'
        elif operation == 'start':
            row['status'] = 'running'
        elif operation == 'snapshot':
            config = {'memory': 1024, 'snaptime': int(datetime.fromisoformat(snapshot.now()).timestamp())}
            if params.get('vmstate'):
                config['vmstate'] = 'archive:vm-100-state-memory'
            config.update(self.snapshot_config_mutation)
            self.snapshots[vmid][params['snapname']] = config
            self.configs[vmid].update(parent=params['snapname'], digest='changed')
        elif operation == 'delete':
            del self.snapshots[vmid][parts[-1]]
            self.configs[vmid].update(parent='changed', digest='changed')
        upid = 'UPID:fake:' + str(len(self.tasks))
        failed = self.fail_operation == operation
        self.task_states[upid] = {'status': 'stopped', 'exitstatus': 'ERROR' if failed and self.failure == 'task' else 'OK'}
        kwargs['on_started'](pid=1)
        if self.after_task:
            self.after_task(self.tasks[-1])
        return {'upid': upid, 'returncode': 1 if failed and self.failure == 'cli' else 0}


class GuestSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.stamp = now()
        self.timestamp = int(datetime.fromisoformat(self.stamp).timestamp())
        self.clock = patch('pve_maint.guest_snapshot.now', return_value=self.stamp)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = os.path.join(self.temp.name, 'journal.jsonl')

    def plan(self, client, **kwargs):
        return snapshot.make_plan(client, kwargs.pop('vmid', [100]), 'maint', **kwargs)

    def run_plan(self, client, plan, **kwargs):
        return snapshot.execute(client, plan, self.journal, task_timeout=2, poll_interval=0.001, **kwargs)

    def test_online_qemu_and_ct_and_already_stopped(self):
        for kind, status in (('qemu', 'running'), ('lxc', 'running'), ('qemu', 'stopped'), ('lxc', 'stopped')):
            with self.subTest(kind=kind, status=status), tempfile.TemporaryDirectory() as directory:
                client = FakeClient(kind, status)
                plan = self.plan(client)
                self.assertTrue(plan['executable'])
                self.assertEqual(plan['kind'], 'pve-guest-snapshot')
                self.assertNotIn('current', plan['guests'][0]['snapshot_names'])
                result = snapshot.execute(client, plan, os.path.join(directory, 'journal'))
                self.assertTrue(result['completed'])
                self.assertEqual([task['operation'] for task in client.tasks], ['snapshot'])
                self.assertEqual(client.tasks[0]['task_type'], 'qmsnapshot' if kind == 'qemu' else 'vzsnapshot')
                self.assertEqual(client.tasks[0]['params'], {'snapname': plan['snapname'], **({'vmstate': 0} if kind == 'qemu' else {})})
                self.assertEqual(client.resources[1]['status'], status)

    def test_stopped_mode_shutdown_snapshot_start_for_both_types(self):
        for kind in ('qemu', 'lxc'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                client = FakeClient(kind)
                plan = self.plan(client, mode='stopped')
                result = snapshot.execute(client, plan, os.path.join(directory, 'journal'), task_timeout=2)
                self.assertTrue(result['completed'])
                self.assertEqual([task['operation'] for task in client.tasks], ['shutdown', 'snapshot', 'start'])
                self.assertEqual(client.tasks[0]['params'], {'forceStop': 0, 'timeout': 2})
                self.assertEqual([task['task_type'] for task in client.tasks],
                                 ['qmshutdown', 'qmsnapshot', 'qmstart'] if kind == 'qemu' else ['vzshutdown', 'vzsnapshot', 'vzstart'])

    def test_stopped_mode_initially_stopped_does_not_start(self):
        client = FakeClient(status='stopped')
        self.run_plan(client, self.plan(client, mode='stopped'))
        self.assertEqual([task['operation'] for task in client.tasks], ['snapshot'])

    def test_vmstate_guards_warning_and_created_config_check(self):
        client = FakeClient()
        plan = self.plan(client, vmstate=True)
        self.assertTrue(plan['executable'])
        self.assertTrue(any('RAM' in warning and 'pauses' in warning for warning in plan['warnings']))
        self.run_plan(client, plan)
        self.assertEqual(client.tasks[0]['params']['vmstate'], 1)
        for other, kwargs in ((FakeClient('lxc'), {}), (FakeClient(status='stopped'), {}), (FakeClient(), {'mode': 'stopped'})):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.plan(other, vmstate=True, **kwargs)['executable'])

    def test_preflight_blockers(self):
        for failure in ('template', 'ha-vm', 'ha-ct', 'ha-malformed', 'lock', 'pending', 'delete', 'feature', 'paused', 'offline', 'quorum', 'duplicate'):
            with self.subTest(failure=failure):
                client = FakeClient()
                if failure == 'template':
                    client.resources[1]['template'] = 1
                elif failure == 'ha-malformed':
                    client.ha = [{}]
                elif failure.startswith('ha-'):
                    client.ha = [{'sid': failure.split('-')[1] + ':100'}]
                elif failure == 'lock':
                    client.configs[100]['lock'] = 'backup'
                elif failure == 'pending':
                    client.pending[100] = [{'key': 'memory', 'pending': None}]
                elif failure == 'delete':
                    client.pending[100] = [{'key': 'memory', 'delete': 1}]
                elif failure == 'feature':
                    client.features[100] = {'hasFeature': 0}
                elif failure == 'paused':
                    client.qmpstatus = 'paused'
                elif failure == 'offline':
                    client.cluster[1]['online'] = 0
                elif failure == 'quorum':
                    client.cluster[0]['quorate'] = 0
                else:
                    name = 'maint-' + datetime.fromisoformat(self.stamp).strftime('%Y%m%dT%H%M%S%fZ')
                    client.add_snapshot(name, self.timestamp)
                plan = self.plan(client)
                self.assertFalse(plan['executable'])
                self.assertTrue(plan['blockers'])
                self.assertEqual(client.tasks, [])

    def test_invalid_prefix_and_cleanup_parameters(self):
        for prefix in ('', '0bad', 'too-long-prefix17', 'bad/name', 'bad.name'):
            with self.subTest(prefix=prefix), self.assertRaises(MaintError):
                snapshot.make_plan(FakeClient(), [100], prefix)
        for age in (None, 0, -1, float('inf'), float('nan'), True):
            with self.subTest(age=age), self.assertRaises(MaintError):
                self.plan(FakeClient(), action='cleanup', older_than_hours=age)
        with self.assertRaises(MaintError):
            self.plan(FakeClient(), older_than_hours=1)

    def test_cleanup_strict_prefix_age_and_no_feature_required(self):
        client = FakeClient()
        old = 'maint-20200101T000000000000Z'
        other = 'other-20200101T000000000000Z'
        near = 'maint2-20200101T000000000000Z'
        malformed = 'maint-20200101T000000Z'
        recent = 'maint-20210101T000000000000Z'
        for name in (old, other, near, malformed):
            client.add_snapshot(name, self.timestamp - 172800)
        client.add_snapshot(recent, self.timestamp)
        client.features[100] = {'hasFeature': 0}
        plan = self.plan(client, action='cleanup', older_than_hours=24)
        self.assertTrue(plan['executable'])
        self.assertEqual([item['name'] for item in plan['guests'][0]['snapshots']], [old])
        self.assertEqual(snapshot.refresh_plan(client, plan)['cutoff'], plan['cutoff'])
        self.run_plan(client, plan)
        self.assertEqual([task['operation'] for task in client.tasks], ['delete'])
        self.assertEqual(client.tasks[0]['params'], {'force': 0})
        self.assertEqual(client.tasks[0]['task_type'], 'qmdelsnapshot')
        self.assertEqual(set(client.snapshots[100]), {other, near, malformed, recent})
        self.assertFalse(any(path.endswith('/feature') for path, _ in client.calls))

    def test_cleanup_ct_multiple_deletions_parent_digest_ignored(self):
        client = FakeClient('lxc')
        for day in ('01', '02'):
            client.add_snapshot('maint-202001{}T000000000000Z'.format(day), self.timestamp - 172800,
                                parent='previous', digest='initial')
        plan = self.plan(client, action='cleanup', older_than_hours=24)
        client.configs[100].update(parent='different', digest='different')
        for config in client.snapshots[100].values():
            config.update(parent='different', digest='different')
        self.run_plan(client, plan)
        self.assertEqual(len(client.tasks), 2)
        self.assertTrue(all(task['task_type'] == 'vzdelsnapshot' for task in client.tasks))

    def test_cleanup_changed_metadata_is_rejected_before_deletion(self):
        client = FakeClient()
        name = 'maint-20200101T000000000000Z'
        client.add_snapshot(name, self.timestamp - 172800)
        plan = self.plan(client, action='cleanup', older_than_hours=24)
        client.snapshots[100][name]['memory'] = 2048
        with self.assertRaises(MaintError):
            self.run_plan(client, plan)
        self.assertEqual(client.tasks, [])

    def test_cleanup_rechecks_each_snapshot_and_stops_on_change(self):
        client = FakeClient()
        names = ['maint-20200101T000000000000Z', 'maint-20200102T000000000000Z']
        for name in names:
            client.add_snapshot(name, self.timestamp - 172800)
        plan = self.plan(client, action='cleanup', older_than_hours=24)
        client.after_task = lambda task: client.snapshots[100][names[1]].update(memory=2048)
        with self.assertRaisesRegex(MaintError, 'metadata changed'):
            self.run_plan(client, plan)
        self.assertEqual(len(client.tasks), 1)
        self.assertIn(names[1], client.snapshots[100])

    def test_failed_or_unknown_task_stops_without_start_or_next_guest(self):
        for operation in ('shutdown', 'snapshot'):
            for failure in ('task', 'cli', 'unknown'):
                with self.subTest(operation=operation, failure=failure), tempfile.TemporaryDirectory() as directory:
                    client = FakeClient()
                    client.add_guest(101)
                    client.fail_operation, client.failure = operation, failure
                    plan = self.plan(client, vmid=[100, 101], mode='stopped')
                    journal = os.path.join(directory, 'journal')
                    with self.assertRaises(MaintError):
                        snapshot.execute(client, plan, journal)
                    self.assertFalse(any(task['operation'] == 'start' or task['vmid'] == 101 for task in client.tasks))
                    with open(journal) as stream:
                        events = [json.loads(line) for line in stream]
                    self.assertEqual(events[-1]['event'], 'halted')
                    self.assertIn('may remain stopped', events[-1]['note'])
                    self.assertEqual(os.stat(journal).st_mode & 0o777, 0o600)

    def test_snapshot_postcheck_failure_does_not_restart(self):
        client = FakeClient()
        client.snapshot_config_mutation = {'snapstate': 'prepare'}
        plan = self.plan(client, mode='stopped')
        with self.assertRaises(MaintError):
            self.run_plan(client, plan)
        self.assertEqual([task['operation'] for task in client.tasks], ['shutdown', 'snapshot'])
        self.assertEqual(client.resources[1]['status'], 'stopped')

    def test_snapshot_postcheck_rejects_missing_future_time_and_unrequested_vmstate(self):
        for mutation in ({'snaptime': None}, {'snaptime': self.timestamp + 60}, {'vmstate': 'archive:memory'}):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                client.snapshot_config_mutation = mutation
                plan = self.plan(client, mode='stopped')
                with self.assertRaises(MaintError):
                    snapshot.execute(client, plan, os.path.join(directory, 'journal'))
                self.assertEqual([task['operation'] for task in client.tasks], ['shutdown', 'snapshot'])

    def test_waits_for_cached_resource_status_after_shutdown(self):
        client = FakeClient()
        original_get = client.get
        delayed = []

        def get(path, **params):
            value = original_get(path, **params)
            if path == '/cluster/resources' and client.tasks and client.tasks[-1]['operation'] == 'shutdown' and not delayed:
                value[1]['status'] = 'running'
                delayed.append(True)
            return value

        client.get = get
        with patch('pve_maint.guest_snapshot.time.sleep') as sleep:
            self.run_plan(client, self.plan(client, mode='stopped'))
        sleep.assert_called_once()
        self.assertEqual([task['operation'] for task in client.tasks], ['shutdown', 'snapshot', 'start'])

    def test_late_successful_shutdown_observations_do_not_allow_snapshot_or_start(self):
        for late_read in ('task-ok', 'resources', 'stopped-runtime', 'live-runtime'):
            with self.subTest(late_read=late_read), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                plan = self.plan(client, mode='stopped')
                elapsed = [0]
                runtime_reads = [0]

                def delay_success(path, params):
                    if not client.tasks or client.tasks[-1]['operation'] != 'shutdown':
                        return
                    if path.endswith('/status/current'):
                        runtime_reads[0] += 1
                    delayed = ((late_read == 'task-ok' and '/tasks/' in path)
                               or (late_read == 'resources' and path == '/cluster/resources')
                               or (late_read == 'stopped-runtime' and path.endswith('/status/current'))
                               or (late_read == 'live-runtime' and path.endswith('/status/current') and runtime_reads[0] == 2))
                    if delayed:
                        elapsed[0] = 3

                client.get_hook = delay_success
                journal = os.path.join(directory, 'journal')
                with patch('pve_maint.guest_snapshot.time.monotonic', side_effect=lambda: elapsed[0]):
                    with self.assertRaisesRegex(MaintError, 'deadline expired'):
                        snapshot.execute(client, plan, journal, task_timeout=2)
                self.assertEqual([task['operation'] for task in client.tasks], ['shutdown'])
                self.assertEqual(client.resources[1]['status'], 'stopped')
                with open(journal) as stream:
                    self.assertEqual(json.loads(stream.readlines()[-1])['event'], 'halted')

    def test_expired_stale_placement_and_config_drift(self):
        for drift in ('expired', 'placement', 'config', 'ha', 'cluster', 'snapshots'):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                plan = self.plan(client)
                if drift == 'expired':
                    plan['created_at'] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
                elif drift == 'placement':
                    client.resources[1]['node'] = 'node-b'
                elif drift == 'config':
                    client.configs[100]['memory'] = 2048
                elif drift == 'ha':
                    client.ha = [{'sid': 'vm:100'}]
                elif drift == 'cluster':
                    client.cluster[0]['name'] = 'different'
                else:
                    client.add_snapshot('manual', self.timestamp)
                with self.assertRaises(MaintError):
                    snapshot.execute(client, plan, os.path.join(directory, 'journal'))
                self.assertEqual(client.tasks, [])

    def test_second_guest_is_revalidated_after_first(self):
        client = FakeClient()
        client.add_guest(101)
        plan = self.plan(client, vmid=[100, 101])
        client.after_task = lambda task: client.configs[101].update(lock='backup')
        with self.assertRaises(MaintError):
            self.run_plan(client, plan)
        self.assertEqual([task['vmid'] for task in client.tasks], [100])

    def test_list_is_readonly_and_reports_errors(self):
        client = FakeClient()
        client.add_snapshot('manual', self.timestamp)
        report = snapshot.list_snapshots(client, [100])
        self.assertTrue(report['healthy'])
        self.assertEqual(report['guests'][0]['snapshots'][0]['name'], 'manual')
        self.assertEqual(client.tasks, [])
        client.get_hook = lambda path, params: (_ for _ in ()).throw(MaintError('unavailable')) if path.endswith('/snapshot') else None
        self.assertFalse(snapshot.list_snapshots(client, [100])['healthy'])

    def test_existing_journal_is_not_overwritten(self):
        with open(self.journal, 'w') as stream:
            stream.write('keep')
        client = FakeClient()
        with self.assertRaises(FileExistsError):
            self.run_plan(client, self.plan(client))
        self.assertEqual(client.tasks, [])


if __name__ == '__main__':
    unittest.main()
