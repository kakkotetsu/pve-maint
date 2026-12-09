import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pve_maint.core import Client, MaintError
from pve_maint.wait_node import DeadlineReader, wait
from tests.test_readonly import FakeClient


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = Path(self.temp.name) / 'wait.jsonl'
        self.client = FakeClient()

    def test_ready_node_records_readonly_observations(self):
        result = wait(self.client, 'pve1', self.journal, timeout=1)
        self.assertTrue(result['ready'])
        self.assertEqual(0o600, self.journal.stat().st_mode & 0o777)
        self.assertEqual([], self.client.run_calls)
        events = [json.loads(line) for line in self.journal.read_text().splitlines()]
        self.assertEqual(['start', 'observation', 'complete'], [row['event'] for row in events])

    def test_offline_then_online_waits_without_mutations(self):
        base_get = self.client.get
        count = 0
        def get(path, **params):
            nonlocal count
            if path == '/cluster/status':
                count += 1
                if count == 1:
                    rows = copy.deepcopy(self.client.data[path])
                    rows[1]['online'] = 0
                    return rows
            return base_get(path, **params)
        self.client.get = get
        result = wait(self.client, 'pve1', self.journal, timeout=1, poll_interval=.001)
        self.assertTrue(result['ready'])
        self.assertGreater(result['sample_count'], 1)

    def test_failed_storage_ceph_or_quorum_times_out(self):
        for field in ('storage', 'ceph', 'quorum'):
            with self.subTest(field=field):
                client = FakeClient()
                if field == 'storage':
                    client.data['/nodes/pve1/storage'][0]['active'] = 0
                elif field == 'ceph':
                    client.data['/nodes/pve1/ceph/status']['osdmap']['osdmap']['num_up_osds'] = 2
                else:
                    client.data['/cluster/status'][0]['quorate'] = 0
                report = wait(client, 'pve1', str(self.journal) + field, timeout=.01, poll_interval=3600, ceph=True)
                self.assertFalse(report['ready'])
                self.assertTrue(report['timed_out'])

    def test_boot_id_change_and_alias_identity(self):
        old = '11111111-1111-4111-8111-111111111111'
        new = '22222222-2222-4222-8222-222222222222'
        for boot_id, hostname, expected in ((new, 'pve1', True), (old, 'pve1', False), (new, 'other', False)):
            with self.subTest(boot_id=boot_id, hostname=hostname):
                probe = FakeClient()
                probe.run = lambda argv: subprocess.CompletedProcess(argv, 0, hostname if argv[0] == 'hostname' else boot_id, '')
                with patch('pve_maint.wait_node.Client', return_value=probe):
                    report = wait(self.client, 'pve1', str(self.journal) + hostname + boot_id,
                                  timeout=.01, poll_interval=.001, previous_boot_id=old, node_ssh='example-node')
                self.assertEqual(expected, report['ready'])

    def test_bad_options_and_existing_journal_fail_before_reads(self):
        for options in ({'timeout': 0}, {'previous_boot_id': 'bad'}, {'allow_ceph_noout': True}):
            with self.assertRaises(MaintError):
                wait(self.client, 'pve1', self.journal, **options)
        self.assertEqual([], self.client.get_calls)
        self.journal.write_text('keep')
        with self.assertRaises(FileExistsError):
            wait(self.client, 'pve1', self.journal)
        self.assertEqual([], self.client.get_calls)

    def test_boot_id_probe_inherits_both_hop_settings(self):
        old = '11111111-1111-4111-8111-111111111111'
        new = '22222222-2222-4222-8222-222222222222'
        self.client.sudo = True
        self.client.timeout = 7
        self.client.ssh_via = 'operator@gateway.example.net'
        self.client.ssh_via_known_hosts = '/tmp/gateway hosts'
        self.client.ssh_no_config = True
        probe = FakeClient()
        probe.run = lambda argv: subprocess.CompletedProcess(
            argv, 0, 'pve1' if argv[0] == 'hostname' else new, '')
        with patch('pve_maint.wait_node.Client', return_value=probe) as factory:
            report = wait(self.client, 'pve1', self.journal, timeout=1,
                          previous_boot_id=old, node_ssh='operator@pve.example.net')
        self.assertTrue(report['ready'])
        factory.assert_called_once_with(ssh='operator@pve.example.net', sudo=True, timeout=7,
                                        ssh_via='operator@gateway.example.net',
                                        ssh_via_known_hosts='/tmp/gateway hosts', ssh_no_config=True)
        self.assertGreater(probe.read_deadline, 0)

    def test_read_deadline_bounds_native_command_timeout(self):
        client = Client(timeout=120)
        with patch('pve_maint.core.time.monotonic', return_value=10), \
                patch('pve_maint.wait_node.time.monotonic', return_value=10), \
                patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, '[]', '')) as run:
            DeadlineReader(client, 12).get('/cluster/status')
        self.assertEqual(2, run.call_args.kwargs['timeout'])
        self.assertIsNone(client.read_deadline)


if __name__ == '__main__':
    unittest.main()
