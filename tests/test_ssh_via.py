"""Nested SSH tests use only local fake executables, never an SSH server."""
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from pve_maint.core import Client, MaintError


SSH = r'''
import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ['FAKE_SSH_ROOT'])
args = sys.argv[1:]
i = args.index('--')
record = {'kind': 'ssh', 'args': args, 'destination': args[i+1],
          'pid': os.getpid(), 'pgid': os.getpgrp()}
fd = os.open(root / 'calls', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
os.write(fd, (json.dumps(record) + '\n').encode()); os.close(fd)
# A real ssh executes its command through the remote user's login shell.
result = subprocess.run(['/bin/sh', '-c', args[i+2]])
sys.exit(result.returncode)
'''

PVESH = r'''
import json, os, sys, time
from pathlib import Path
root = Path(os.environ['FAKE_SSH_ROOT'])
record = {'kind': 'pvesh', 'args': sys.argv[1:], 'pid': os.getpid(), 'pgid': os.getpgrp()}
fd = os.open(root / 'calls', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
os.write(fd, (json.dumps(record) + '\n').encode()); os.close(fd)
if (root / 'block').exists():
    (root / 'ready').write_text('ready')
    deadline = time.monotonic() + 10
    while not (root / 'release').exists() and time.monotonic() < deadline:
        time.sleep(.01)
print(json.dumps(sys.argv[1:]), flush=True)
(root / 'done').write_text('done')
'''

SUDO = r'''
import os, sys
os.execvp(sys.argv[3], sys.argv[3:])
'''


class SSHViaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, body in (('ssh', SSH), ('pvesh', PVESH), ('sudo', SUDO)):
            script = self.root / name
            script.write_text('#!' + sys.executable + '\n' + body)
            script.chmod(0o700)
        self.environment = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                                FAKE_SSH_ROOT=str(self.root))
        self.env = patch.dict(os.environ, self.environment)
        self.env.start()
        self.addCleanup(self.env.stop)

    def calls(self):
        path = self.root / 'calls'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def wait_for(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.01)
        self.fail('Local SSH fixture did not finish its expected transition')

    def test_both_stages_enforce_security_options_and_only_outer_known_hosts(self):
        known_hosts = self.root / 'hosts with \'quotes" \\ %h $()`;'
        client = Client('root@pve.example.net', sudo=True, ssh_via='jump.example.net',
                        ssh_via_known_hosts=known_hosts, ssh_no_config=True)
        outer = client.command(['pvesh', 'get', '/nodes'])
        inner = shlex.split(outer[-1])
        for command, destination in ((outer, 'jump.example.net'), (inner, 'root@pve.example.net')):
            self.assertEqual(['ssh', '-T', '-F', '/dev/null'], command[:4])
            self.assertEqual(destination, command[command.index('--') + 1])
            for option in ('BatchMode=yes', 'StrictHostKeyChecking=yes', 'ConnectTimeout=10',
                           'PreferredAuthentications=publickey', 'ForwardAgent=no',
                           'ClearAllForwardings=yes', 'ForwardX11=no', 'Tunnel=no',
                           'UpdateHostKeys=no', 'ControlPath=none', 'ControlMaster=no',
                           'ControlPersist=no', 'ForkAfterAuthentication=no'):
                self.assertIn(option, command)
        self.assertEqual(['sudo', '-n', '--', 'pvesh', 'get', '/nodes'], shlex.split(inner[-1]))
        self.assertEqual(1, sum(arg.startswith('UserKnownHostsFile=') for arg in outer))
        self.assertFalse(any(arg.startswith('UserKnownHostsFile=') for arg in inner))
        self.assertNotIn('-F', Client('target', ssh_via='via').command(['true']))

    @unittest.skipUnless(shutil.which('ssh'), 'OpenSSH parser needed (ssh -G never connects)')
    def test_known_hosts_survives_actual_openssh_option_parser(self):
        # Resolve outside the fake PATH, and use -G: no network connection occurs.
        real_ssh = shutil.which('ssh', path=os.defpath)
        if not real_ssh:
            self.skipTest('System OpenSSH unavailable')
        path = self.root / 'hosts with \'quotes" \\ %h $()`;'
        command = Client('target.example.net', ssh_via='via.example.net',
                         ssh_via_known_hosts=path, ssh_no_config=True).command(['true'])
        i = command.index('--')
        result = subprocess.run([real_ssh, '-G'] + command[1:i] + ['via.example.net'],
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('userknownhostsfile ' + str(path), result.stdout.splitlines())

    def test_nested_shells_preserve_all_arguments_for_run_get_and_sudo(self):
        args = ['', 'two words', "single'quote", 'double"quote', 'line\nbreak',
                '$()`; & | > < * ? \\ ${HOME}']
        client = Client('pve;$(false)', sudo=True, ssh_via="jump'`false`", ssh_no_config=True)
        result = client.run(['pvesh'] + args)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(args, json.loads(result.stdout))
        self.assertEqual(['get', '/path', '--output-format', 'json', '--value'] + [args[-1]],
                         client.get('/path', value=args[-1]))
        ssh_calls = [row for row in self.calls() if row['kind'] == 'ssh']
        self.assertEqual(["jump'`false`", 'pve;$(false)'] * 2,
                         [row['destination'] for row in ssh_calls])

    def test_known_hosts_expands_local_home_and_relative_paths(self):
        with patch('pve_maint.core.os.path.expanduser',
                   return_value=str(self.root / '.ssh' / 'known_hosts')) as expanduser:
            client = Client('pve', ssh_via='via', ssh_via_known_hosts='~/.ssh/known_hosts')
        expanduser.assert_called_once_with('~/.ssh/known_hosts')
        self.assertEqual(str(self.root / '.ssh' / 'known_hosts'), client.ssh_via_known_hosts)
        client = Client('pve', ssh_via='via', ssh_via_known_hosts='relative hosts')
        self.assertEqual(os.path.abspath('relative hosts'), client.ssh_via_known_hosts)

    def test_logged_api_all_methods_use_nested_shells_and_preserve_values(self):
        client = Client('pve.example.net', ssh_via='via.example.net', sudo=True)
        for method in ('create', 'delete', 'set'):
            with self.subTest(method=method):
                started = []
                value = 'a\n\'" $()`; & |'
                result = client.logged_api(method, '/test/path', {'test_value': value},
                                           log_prefix=self.root / method,
                                           deadline=time.monotonic() + 5,
                                           on_started=lambda **fields: started.append(fields))
                self.assertEqual(0, result['returncode'])
                self.assertEqual([method, '/test/path', '--test-value', value, '--output-format', 'json'],
                                 json.loads(result['output']))
                self.assertEqual(1, len(started))
        self.assertEqual(6, len([row for row in self.calls() if row['kind'] == 'ssh']))

    def test_local_and_direct_ssh_regressions(self):
        self.assertEqual(['printf', '%s', 'a b'], Client().command(['printf', '%s', 'a b']))
        self.assertEqual(['sudo', '-n', '--', 'true'], Client(sudo=True).command(['true']))
        direct = Client('pve.example.net')
        self.assertEqual(['get', '/nodes', '--output-format', 'json'], direct.get('/nodes'))
        self.assertEqual(1, len([row for row in self.calls() if row['kind'] == 'ssh']))
        self.assertNotIn('-F', direct.command(['true']))

    def test_invalid_combinations_and_destinations_fail_before_spawn(self):
        options = [{'ssh_via': 'via'}, {'ssh_via_known_hosts': '/tmp/hosts'}, {'ssh_no_config': True},
                   {'ssh': 'pve', 'ssh_via_known_hosts': '/tmp/hosts'}]
        for invalid in ('', '-option', 'has space', 'has\nline', 'has\x00nul',
                        'has\x01control', 'has\x7fdel', 'has\x80control'):
            options.extend(({'ssh': invalid}, {'ssh': 'pve', 'ssh_via': invalid}))
        for invalid in ('', '/tmp/\x00hosts', '/tmp/line\nbreak', '/tmp/${HOME}'):
            options.append({'ssh': 'pve', 'ssh_via': 'via', 'ssh_via_known_hosts': invalid})
        for kwargs in options:
            with self.subTest(kwargs=kwargs), self.assertRaises(MaintError):
                Client(**kwargs)
        self.assertEqual([], self.calls())

    def test_timeout_keeps_nested_descendants_running_without_second_submission(self):
        (self.root / 'block').touch()
        started = []
        client = Client('pve.example.net', ssh_via='via.example.net')
        def ready(**fields):
            started.append(fields)
            self.wait_for(lambda: (self.root / 'ready').exists())
        try:
            with self.assertRaisesRegex(MaintError, 'may still run'):
                for number in range(2):
                    client.logged_api('create', '/test/path', {}, log_prefix=self.root / str(number),
                                      deadline=time.monotonic() + 1, on_started=ready)
            self.assertEqual(1, len(started))
            self.assertEqual(started[0]['pid'], os.getpgid(started[0]['pid']))
            calls = self.calls()
            self.assertEqual(['ssh', 'ssh', 'pvesh'], [row['kind'] for row in calls])
            for row in calls:
                os.kill(row['pid'], 0)
                self.assertEqual(started[0]['pid'], row['pgid'])
        finally:
            (self.root / 'release').touch()
            self.wait_for(lambda: (self.root / 'done').exists())
            if started:
                self.wait_for(lambda: not Path('/proc', str(started[0]['pid'])).exists())
        self.assertIn('create', Path(str(self.root / '0') + '.stdout.log').read_text())

    @unittest.skipUnless(os.name == 'posix', 'Signal/process group isolation requires POSIX')
    def test_real_sigint_stops_waiter_but_not_nested_submission(self):
        (self.root / 'block').touch()
        driver = self.root / 'driver.py'
        driver.write_text('''
import json, os, pathlib, time
from pve_maint.core import Client
root = pathlib.Path(os.environ['FAKE_SSH_ROOT'])
started = []
def ready(**fields):
    started.append(fields)
    (root / 'started').write_text(json.dumps(fields))
try:
    for number in range(2):
        Client('pve.example.net', ssh_via='via.example.net').logged_api(
            'set', '/test/path', {}, log_prefix=root / str(number),
            deadline=time.monotonic() + 10, on_started=ready)
except KeyboardInterrupt:
    (root / 'interrupted').touch()
finally:
    # Keep the reaper alive until the detached submission has finished.
    deadline = time.monotonic() + 10
    while started and pathlib.Path('/proc', str(started[0]['pid'])).exists() and time.monotonic() < deadline:
        time.sleep(.01)
''')
        environment = dict(self.environment, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        process = subprocess.Popen([sys.executable, str(driver)], env=environment,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        try:
            self.wait_for(lambda: (self.root / 'ready').exists())
            started = json.loads((self.root / 'started').read_text())
            self.assertEqual(started['pid'], os.getpgid(started['pid']))
            self.assertNotEqual(process.pid, os.getpgid(started['pid']))
            os.killpg(process.pid, signal.SIGINT)
            self.wait_for(lambda: (self.root / 'interrupted').exists())
            self.assertEqual(['ssh', 'ssh', 'pvesh'], [row['kind'] for row in self.calls()])
            for row in self.calls():
                os.kill(row['pid'], 0)
            self.assertFalse((self.root / 'done').exists())
        finally:
            (self.root / 'release').touch()
            try:
                _, errors = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
        self.assertEqual(0, process.returncode, errors.decode())
        self.assertTrue((self.root / 'done').exists())
        self.assertEqual(1, len([row for row in self.calls() if row['kind'] == 'pvesh']))
        self.assertIn('set', Path(str(self.root / '0') + '.stdout.log').read_text())


if __name__ == '__main__':
    unittest.main()
