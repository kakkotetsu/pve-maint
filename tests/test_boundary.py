"""Real local child processes model pvesh; these tests never invoke SSH or PVE."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from pve_maint.core import Client, MaintError, migration_upid
from pve_maint.migration import execute, make_plan
from tests.test_migration import FakeClient


WORKER = r'''
import json, pathlib, sys, time
mode, vmid, marker = sys.argv[1:]
upid = 'UPID:alpha:1234:1234:1234:qmigrate:' + vmid + ':root@pam:'
if mode in ('snapshot', 'snapshot-proxy'):
    upid = upid.replace(':qmigrate:', ':qmsnapshot:')
if mode == 'delete':
    upid = upid.replace(':qmigrate:', ':qmdelsnapshot:')
print('worker started', flush=True, file=sys.stderr)
if mode == 'noout':
    sys.exit(0)
if mode == 'delayed':
    print('migration running', flush=True)
    time.sleep(0.35)
if mode == 'disconnect':
    print('connection closed', file=sys.stderr)
    sys.exit(255)
if mode == 'invalid':
    print('migration completed but UPID unavailable')
    sys.exit(0)
if mode == 'wrong-vm':
    upid = upid.replace('qmigrate:' + vmid + ':', 'qmigrate:999:')
if mode == 'wrong-node':
    upid = upid.replace('UPID:alpha:', 'UPID:other:')
text = 'migration log: 100%\n' + json.dumps(upid) + '\n'
if mode in ('proxy', 'snapshot-proxy'):
    text = json.dumps(text) + '\n'
if mode == 'double-proxy':
    text = json.dumps(json.dumps(text)) + '\n'
sys.stdout.write(text)
sys.stdout.flush()
if mode == 'delayed':
    pathlib.Path(marker).write_text('completed')
if mode == 'nonzero':
    sys.exit(1)
'''


class LocalClient(Client):
    def __init__(self, script, mode, marker, timeout=.01):
        super().__init__(timeout=timeout)
        self.script, self.mode, self.marker = script, mode, marker
        self.commands = []

    def command(self, argv):
        self.commands.append(argv)
        vmid = argv[2].split('/qemu/')[1].split('/')[0]
        return [sys.executable, '-u', str(self.script), self.mode, vmid, str(self.marker)]


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.script = self.root / 'worker.py'
        self.script.write_text(WORKER)
        self.marker = self.root / 'done'
        self.prefix = self.root / 'migration'
        self.started = []

    def run_worker(self, mode='direct', seconds=3):
        self.client = LocalClient(self.script, mode, self.marker)
        return self.client.migrate('alpha', 'beta', 100, log_prefix=self.prefix,
                                   deadline=time.monotonic() + seconds,
                                   on_started=lambda **item: self.started.append(item))

    def wait_for(self, path, seconds=3):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(.01)
        self.fail(f'Fixture did not create {path.name}')

    def test_direct_and_proxy_outputs_are_parsed_after_synchronous_completion(self):
        for mode in ('direct', 'proxy', 'double-proxy'):
            with self.subTest(mode=mode):
                self.prefix = self.root / mode
                result = self.run_worker(mode)
                self.assertEqual('UPID:alpha:1234:1234:1234:qmigrate:100:root@pam:', result['upid'])
                self.assertEqual(0, result['returncode'])
                self.assertEqual(0o600, os.stat(result['stdout_log']).st_mode & 0o777)
                self.assertEqual(0o600, os.stat(result['stderr_log']).st_mode & 0o777)
                self.assertIn('worker started', Path(result['stderr_log']).read_text())
                self.assertEqual(['pvesh', 'create', '/nodes/alpha/qemu/100/migrate',
                                  '--target', 'beta', '--online', '1', '--output-format', 'json'], self.client.commands[0])

    def test_migration_uses_own_deadline_and_logs_before_completion(self):
        def started(**item):
            self.started.append(item)
            self.assertTrue(Path(item['stdout_log']).exists())
            self.assertTrue(Path(item['stderr_log']).exists())
            self.assertFalse(self.marker.exists())
            self.assertEqual(item['pid'], os.getpgid(item['pid']))
        self.client = LocalClient(self.script, 'delayed', self.marker, timeout=.001)
        result = self.client.migrate('alpha', 'beta', 100, log_prefix=self.prefix,
                                     deadline=time.monotonic() + 3, on_started=started)
        self.assertEqual(0, result['returncode'])
        self.assertTrue(self.marker.exists())
        self.assertEqual(1, len(self.started))

    def test_wait_timeout_leaves_child_running_and_log_descriptors_open(self):
        with self.assertRaisesRegex(MaintError, 'may still run'):
            self.run_worker('delayed', seconds=.03)
        self.assertEqual(1, len(self.client.commands))
        self.wait_for(self.marker)
        output = Path(str(self.prefix) + '.stdout.log').read_text()
        self.assertIn('migration log: 100%', output)
        self.assertIn('qmigrate:100:', output)

    def test_invalid_missing_or_wrong_identity_upid_is_never_accepted(self):
        for mode in ('invalid', 'disconnect', 'wrong-vm', 'wrong-node'):
            with self.subTest(mode=mode):
                self.prefix = self.root / mode
                with self.assertRaisesRegex(MaintError, 'unknown'):
                    self.run_worker(mode)
                self.assertEqual(1, len(self.client.commands))

    def test_nonzero_with_upid_is_preserved_for_task_verification(self):
        result = self.run_worker('nonzero')
        self.assertEqual(1, result['returncode'])
        self.assertIn('qmigrate:100:', result['upid'])

    def test_existing_or_unwritable_log_prevents_process_submission(self):
        Path(str(self.prefix) + '.stdout.log').write_text('keep')
        with self.assertRaises(FileExistsError):
            self.run_worker()
        self.assertEqual([], self.client.commands)
        self.assertEqual('keep', Path(str(self.prefix) + '.stdout.log').read_text())
        self.prefix = self.root / 'missing-directory' / 'log'
        with self.assertRaises(FileNotFoundError):
            self.run_worker()
        self.assertEqual([], self.client.commands)

    def test_stale_deadline_does_not_spawn(self):
        with self.assertRaisesRegex(MaintError, 'before submission'):
            self.run_worker(seconds=-1)
        self.assertEqual([], self.client.commands)

    def test_shared_task_runner_handles_snapshot_and_delete_cli_outputs(self):
        for mode, method, path, params, task_type in (
            ('snapshot', 'create', '/nodes/alpha/qemu/100/snapshot', {'snapname': 'maint-test', 'vmstate': 0}, 'qmsnapshot'),
            ('snapshot-proxy', 'create', '/nodes/alpha/qemu/100/snapshot', {'snapname': 'maint-test'}, 'qmsnapshot'),
            ('delete', 'delete', '/nodes/alpha/qemu/100/snapshot/maint-test', {}, 'qmdelsnapshot'),
        ):
            with self.subTest(mode=mode):
                client = LocalClient(self.script, mode, self.marker)
                result = client.task(method, path, params, node='alpha', vmid=100, task_type=task_type,
                                     log_prefix=self.root / mode, deadline=time.monotonic() + 3,
                                     on_started=lambda **fields: None)
                self.assertIn(':' + task_type + ':100:', result['upid'])
                self.assertEqual(0, result['returncode'])

    def test_wrong_task_path_rejected_before_mutation(self):
        client = LocalClient(self.script, 'snapshot', self.marker)
        with self.assertRaisesRegex(MaintError, 'planned guest'):
            client.task('create', '/nodes/alpha/qemu/999/snapshot', {}, node='alpha', vmid=100,
                        task_type='qmsnapshot', log_prefix=self.prefix, deadline=time.monotonic() + 3,
                        on_started=lambda **fields: None)
        self.assertEqual([], client.commands)

    def test_synchronous_noout_set_can_complete_without_upid_or_stdout(self):
        client = LocalClient(self.script, 'noout', self.marker)
        client.command = lambda argv: [sys.executable, '-u', str(self.script), 'noout', '0', str(self.marker)]
        result = client.logged_api('set', '/cluster/ceph/flags/noout', {'value': 1},
                                   log_prefix=self.prefix, deadline=time.monotonic() + 3,
                                   on_started=lambda **fields: self.started.append(fields))
        self.assertEqual('', result['output'])
        self.assertEqual(0, result['returncode'])
        self.assertNotIn('upid', result)

    def test_log_text_cannot_supply_a_bare_or_nonfinal_upid(self):
        upid = 'UPID:alpha:1:2:3:qmigrate:100:root@pam:'
        for output in (upid, json.dumps(upid) + '\ntrailing junk', json.dumps({'upid': upid}),
                       json.dumps(upid.replace('qmigrate', 'qmdestroy'))):
            with self.subTest(output=output), self.assertRaises(MaintError):
                migration_upid(output, 'alpha', 100)

    def test_real_process_failure_does_not_submit_second_vm(self):
        for mode in ('invalid', 'disconnect', 'nonzero'):
            with self.subTest(mode=mode):
                runner = LocalClient(self.script, mode, self.marker)
                fake = FakeClient()
                fake.migrate = runner.migrate
                plan = make_plan(fake, 'alpha', 'beta')
                with self.assertRaises(MaintError):
                    execute(fake, plan, self.root / f'{mode}.jsonl', poll_interval=.001)
                self.assertEqual(1, len(runner.commands))
                records = [json.loads(line) for line in (self.root / f'{mode}.jsonl').read_text().splitlines()]
                self.assertEqual('halted', records[-1]['event'])
                self.assertFalse(any(row['event'] == 'vm_verified' for row in records))

    def test_sequential_execution_through_real_child_processes(self):
        runner = LocalClient(self.script, 'proxy', self.marker)
        fake = FakeClient()
        def migrate(source, target, vmid, **options):
            result = runner.migrate(source, target, vmid, **options)
            next(row for row in fake.resources if row.get('vmid') == vmid)['node'] = target
            return result
        fake.migrate = migrate
        result = execute(fake, make_plan(fake, 'alpha', 'beta'), self.root / 'complete.jsonl')
        self.assertEqual([100, 101], result['migrated'])
        self.assertTrue(result['drained'])
        self.assertEqual(2, len(runner.commands))

    @unittest.skipUnless(os.name == 'posix', 'PVE and process-group isolation require POSIX')
    def test_terminal_sigint_interrupts_waiter_without_interrupting_child(self):
        started = self.root / 'started.json'
        interrupted = self.root / 'interrupted'
        driver = self.root / 'driver.py'
        driver.write_text('''
import json, pathlib, sys, time
from pve_maint.core import Client
script, prefix, marker, started, interrupted = sys.argv[1:]
class Local(Client):
    def command(self, argv):
        return [sys.executable, '-u', script, 'delayed', '100', marker]
def ready(**fields):
    pathlib.Path(started).write_text(json.dumps(fields))
try:
    Local().migrate('alpha', 'beta', 100, log_prefix=prefix,
                    deadline=time.monotonic()+5, on_started=ready)
except KeyboardInterrupt:
    pathlib.Path(interrupted).write_text('interrupted')
''')
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        process = subprocess.Popen([sys.executable, str(driver), str(self.script), str(self.prefix),
                                    str(self.marker), str(started), str(interrupted)],
                                   env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
        try:
            self.wait_for(started)
            child = json.loads(started.read_text())['pid']
            self.assertNotEqual(os.getpgid(child), process.pid)
            os.killpg(process.pid, signal.SIGINT)
            _, errors = process.communicate(timeout=3)
            self.assertEqual(0, process.returncode, errors.decode())
            self.assertTrue(interrupted.exists())
            self.wait_for(self.marker)
            self.assertIn('qmigrate:100:', Path(str(self.prefix) + '.stdout.log').read_text())
        finally:
            if process.poll() is None:
                process.kill()  # Clean up only this test-owned driver, never a PVE process.
                process.communicate()


if __name__ == '__main__':
    unittest.main()
