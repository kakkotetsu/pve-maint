"""Small pvesh transport with local, direct SSH and nested SSH execution."""
import datetime
import json
import math
import os
import re
import shlex
import subprocess
import threading
import time


class MaintError(RuntimeError):
    pass


class IneligibleGuest(MaintError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def require(condition, message):
    if not condition:
        raise MaintError(message)


def api_int(value, label='integer', minimum=0):
    """Normalize JSON integers or ASCII digit strings without lossy coercion."""
    require(type(value) is int or (isinstance(value, str) and re.fullmatch(r'[0-9]+', value)),
            f'{label} must be an integer or ASCII digit string')
    result = int(value)
    require(result >= minimum, f'{label} must be at least {minimum}')
    return result


def api_bool(value, label='boolean'):
    if type(value) is bool:
        return value
    result = api_int(value, label)
    require(result in (0, 1), f'{label} must be 0 or 1')
    return bool(result)


def resource_rows(value):
    require(isinstance(value, list) and all(isinstance(row, dict) for row in value), 'Expected resource objects')
    result = []
    for original in value:
        row = dict(original)
        if row.get('type') in ('qemu', 'lxc'):
            row['vmid'] = api_int(row.get('vmid'), 'guest VM ID', 1)
            if row.get('maxmem') is not None:
                row['maxmem'] = api_int(row['maxmem'], 'guest maxmem')
            row['template'] = api_bool(row.get('template', False), 'template')
        result.append(row)
    return result


def node_name(value):
    require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value),
            'Invalid PVE node name')
    return value


def save_json(path, data):
    """Never overwrite an earlier plan or observation; reserve with private mode."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write('\n')


class JsonOutput:
    """Reserve a report before doing any remote work; retain failure evidence."""
    def __init__(self, path=None):
        self.path = path
        self.stream = None

    def __enter__(self):
        if self.path:
            self.stream = os.fdopen(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w')
        return self

    def write(self, data):
        if self.stream:
            json.dump(data, self.stream, ensure_ascii=False, indent=2)
            self.stream.write('\n')

    def __exit__(self, kind, error, traceback):
        if self.stream:
            try:
                if kind is not None and self.stream.tell() == 0:
                    self.write({'complete': False, 'error': str(error) or kind.__name__})
            finally:
                self.stream.close()


def migration_upid(output, source, vmid):
    return task_upid(output, source, vmid, 'qmigrate')


def task_upid(output, source, vmid, task_type):
    """Accept only a final JSON UPID, including pvesh proxy JSON wrappers."""
    pattern = (r'UPID:([^:/\s]+):[0-9A-Fa-f]+:[0-9A-Fa-f]+:[0-9A-Fa-f]+:'
               + re.escape(task_type) + r':([0-9]+):[^:\s/]+:')
    text = output.strip()
    for _ in range(4):
        try:
            value = json.loads(text)
        except ValueError:
            # Direct CLI output consists of worker logs and a final JSON string.
            lines = text.splitlines()
            require(bool(lines), 'Empty migration output; submission outcome unknown')
            try:
                value = json.loads(lines[-1])
            except ValueError as error:
                raise MaintError('Missing final JSON UPID; submission outcome unknown') from error
        require(isinstance(value, str), 'Unsupported migration output; submission outcome unknown')
        match = re.fullmatch(pattern, value)
        if match:
            require(match[1] == source and match[2] == str(vmid),
                    'Migration UPID does not match source/VM; submission outcome unknown')
            return value
        require(value != text, 'Invalid migration UPID; submission outcome unknown')
        text = value.strip()
    raise MaintError('Invalid migration output nesting; submission outcome unknown')


class Client:
    def __init__(self, ssh=None, sudo=False, timeout=120, *, ssh_via=None,
                 ssh_via_known_hosts=None, ssh_no_config=False):
        require(math.isfinite(timeout) and timeout > 0, 'Command timeout must be finite and positive')
        for value, label in ((ssh, 'SSH destination'), (ssh_via, 'SSH via destination')):
            if value is not None:
                require(isinstance(value, str) and bool(value) and not value.startswith('-')
                        and not any(c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 for c in value),
                        f'Invalid {label}')
        require(ssh_via is None or ssh is not None, 'SSH via requires an SSH destination')
        require(ssh_via_known_hosts is None or ssh_via is not None, 'SSH via known_hosts requires SSH via')
        require(not ssh_no_config or ssh is not None, 'SSH no-config requires an SSH destination')
        if ssh_via_known_hosts is not None:
            ssh_via_known_hosts = os.fspath(ssh_via_known_hosts)
            require(isinstance(ssh_via_known_hosts, str) and bool(ssh_via_known_hosts)
                    and not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in ssh_via_known_hosts)
                    and '${' not in ssh_via_known_hosts,
                    'Invalid SSH via known_hosts path (control characters and ${...} are unsupported)')
            ssh_via_known_hosts = os.path.abspath(os.path.expanduser(ssh_via_known_hosts))
        self.ssh, self.sudo, self.timeout = ssh, sudo, timeout
        self.ssh_via = ssh_via
        self.ssh_via_known_hosts = ssh_via_known_hosts
        self.ssh_no_config = ssh_no_config

    def _ssh_command(self, destination, argv, *, known_hosts=None):
        command = ['ssh', '-T']
        if self.ssh_no_config:
            command += ['-F', '/dev/null']
        for option in ('BatchMode=yes', 'StrictHostKeyChecking=yes', 'ConnectTimeout=10',
                       'VerifyHostKeyDNS=no', 'NoHostAuthenticationForLocalhost=no',
                       'PreferredAuthentications=publickey', 'PubkeyAuthentication=yes',
                       'PasswordAuthentication=no', 'KbdInteractiveAuthentication=no',
                       'HostbasedAuthentication=no', 'GSSAPIAuthentication=no',
                       'ForwardAgent=no', 'ClearAllForwardings=yes', 'ForwardX11=no',
                       'Tunnel=no', 'UpdateHostKeys=no', 'ControlPath=none',
                       'ControlMaster=no', 'ControlPersist=no', 'ForkAfterAuthentication=no',
                       'PermitLocalCommand=no', 'RemoteCommand=none', 'SessionType=default'):
            command += ['-o', option]
        if known_hosts is not None:
            # OpenSSH parses -o values again, including a whitespace-separated
            # filename list and % tokens. Shell quoting alone does not protect it.
            value = known_hosts.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
            command += ['-o', 'UserKnownHostsFile="' + value + '"']
        return command + ['--', destination, shlex.join(argv)]

    def command(self, argv):
        """Remote login shell must support POSIX command quoting."""
        command = (['sudo', '-n', '--'] if self.sudo else []) + list(argv)
        if self.ssh:
            command = self._ssh_command(self.ssh, command)
            if self.ssh_via:
                command = self._ssh_command(self.ssh_via, command, known_hosts=self.ssh_via_known_hosts)
        return command

    def run(self, argv):
        timeout = self.timeout
        if getattr(self, 'read_deadline', None) is not None:
            remaining = self.read_deadline - time.monotonic()
            require(remaining > 0, 'Read deadline expired')
            timeout = min(timeout, remaining)
        try:
            return subprocess.run(self.command(argv), text=True, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise MaintError('Command timed out; if a mutation was submitted, its outcome is unknown. '
                             'Inspect PVE tasks before retrying.') from error
        except OSError as error:
            raise MaintError(str(error)) from error

    def _api(self, method, path, params):
        argv = ['pvesh', method, path, '--output-format', 'json']
        for key, value in params.items():
            argv += ['--' + key.replace('_', '-'), str(value)]
        result = self.run(argv)
        require(result.returncode == 0, f'pvesh {method} {path}: {result.stderr.strip()}')
        try:
            return json.loads(result.stdout)
        except ValueError as error:
            raise MaintError(f'Invalid JSON from pvesh {method} {path}') from error

    def get(self, path, **params):
        return self._api('get', path, params)

    def create(self, path, **params):
        raise MaintError('Generic create is disabled; use the dedicated synchronous migration runner')

    def migrate(self, source, target, vmid, *, log_prefix, deadline, on_started):
        node_name(target)
        return self.task('create', f'/nodes/{source}/qemu/{vmid}/migrate', {'target': target, 'online': 1},
                         node=source, vmid=vmid, task_type='qmigrate', log_prefix=log_prefix,
                         deadline=deadline, on_started=on_started)

    def task(self, method, path, params, *, node, vmid, task_type, log_prefix, deadline, on_started):
        node_name(node)
        require(type(vmid) is int and vmid > 0, 'Invalid VM ID')
        require(isinstance(task_type, str) and re.fullmatch(r'[a-z][a-z0-9_-]*', task_type), 'Invalid task type')
        require(method in ('create', 'delete') and isinstance(path, str)
                and re.fullmatch(r'/nodes/' + re.escape(node) + r'/(qemu|lxc)/' + str(vmid)
                                 + r'/(migrate|snapshot(?:/[A-Za-z][A-Za-z0-9_-]*)?|status/(start|shutdown))', path),
                'Task API path does not match the planned guest')
        result = self.logged_api(method, path, params, log_prefix=log_prefix,
                                 deadline=deadline, on_started=on_started)
        try:
            result['upid'] = task_upid(result.pop('output'), node_name(node), vmid, task_type)
        except MaintError as error:
            raise MaintError(f'{error}; CLI rc={result["returncode"]}; inspect {result["stdout_log"]} '
                             f'and {result["stderr_log"]}') from error
        return result

    def logged_api(self, method, path, params, *, log_prefix, deadline, on_started):
        """Run synchronous pvesh without forwarding terminal signals or killing on timeout.

        A detached child retains its regular log file descriptors if our wait ends.
        SSH or machine failure can still leave the remote outcome unknown.
        """
        require(method in ('create', 'delete', 'set'), 'Unsupported mutation method')
        require(isinstance(path, str) and path.startswith('/') and not any(c.isspace() for c in path), 'Invalid API path')
        require(math.isfinite(deadline) and time.monotonic() < deadline, 'Migration deadline expired before submission')
        stdout_path = os.path.abspath(str(log_prefix) + '.stdout.log')
        stderr_path = os.path.abspath(str(log_prefix) + '.stderr.log')
        argv = ['pvesh', method, path]
        for key, value in params.items():
            argv += ['--' + key.replace('_', '-'), str(value)]
        argv += ['--output-format', 'json']
        process = None
        try:
            with open_private(stdout_path) as stdout, open_private(stderr_path) as stderr:
                process = subprocess.Popen(self.command(argv), stdin=subprocess.DEVNULL,
                                           stdout=stdout, stderr=stderr, start_new_session=True)
                on_started(pid=process.pid, stdout_log=stdout_path, stderr_log=stderr_path)
                try:
                    returncode = process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired as error:
                    raise MaintError(f'Migration wait timed out; process {process.pid} and task may still run. '
                                     f'Outcome unknown; inspect {stdout_path} and PVE tasks before retrying') from error
            with open(stdout_path, encoding='utf-8', errors='replace') as stream:
                output = stream.read()
            return {'output': output, 'returncode': returncode,
                    'stdout_log': stdout_path, 'stderr_log': stderr_path}
        finally:
            # Retain/reap the Popen object without killing a still-running submission.
            if process is not None and process.returncode is None:
                threading.Thread(target=process.wait, daemon=True).start()


def open_private(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')
