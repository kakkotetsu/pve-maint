import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pve_maint.__main__ import main
from pve_maint.core import MaintError
from pve_maint.migration import Journal
from tests.test_backup import FakeClient as BackupClient


class FeatureCliTests(unittest.TestCase):
    def test_nested_ssh_global_options_reach_client(self):
        with patch('pve_maint.__main__.Client') as client, \
                patch('pve_maint.readonly.inventory', return_value={}), patch('builtins.print'):
            self.assertEqual(0, main(['--ssh', 'operator@pve.example.net',
                                      '--ssh-via', 'operator@gateway.example.net',
                                      '--ssh-via-known-hosts', '/tmp/gateway hosts',
                                      '--ssh-no-config', '--sudo', 'inventory']))
        client.assert_called_once_with(ssh='operator@pve.example.net', sudo=True, timeout=120,
                                       ssh_via='operator@gateway.example.net',
                                       ssh_via_known_hosts='/tmp/gateway hosts', ssh_no_config=True)

    def test_incomplete_ssh_options_fail_before_client_or_output(self):
        for options in (['--ssh-via', 'gateway'], ['--ssh-no-config'],
                        ['--ssh-via-known-hosts', '/tmp/known hosts'],
                        ['--ssh', 'pve', '--ssh-via-known-hosts', '/tmp/known hosts']):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / 'unused.json'
                with patch('pve_maint.__main__.Client') as client, patch('sys.stderr'):
                    with self.assertRaises(SystemExit) as error:
                        main(options + ['inventory', '--output', str(output)])
                self.assertEqual(2, error.exception.code)
                client.assert_not_called()
                self.assertFalse(output.exists())

    def test_halted_journal_explains_nested_ssh_uncertainty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'halted.jsonl'
            with self.assertRaises(MaintError):
                with Journal(path):
                    raise MaintError('unknown result')
            halted = json.loads(path.read_text())
        self.assertEqual('halted', halted['event'])
        self.assertIn('downstream SSH/pvesh may continue or stop', halted['note'])
        self.assertIn('Stopping local waiting cannot stop remote processes', halted['note'])
        self.assertIn('No automatic retry', halted['note'])

    def test_new_mutation_commands_default_to_readonly_validation(self):
        for module, argv, plan in (
            ('noout', ['noout', 'apply'], {'action': 'acquire'}),
            ('guest_snapshot', ['guest-snapshot', 'create'], {'action': 'create'}),
            ('guest_snapshot', ['guest-snapshot', 'cleanup'], {'action': 'cleanup'}),
        ):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'plan.json'
                path.write_text(json.dumps(plan))
                with patch('pve_maint.__main__.Client'), patch('builtins.print'), \
                        patch('pve_maint.' + module + '.refresh_plan', return_value=plan) as validate, \
                        patch('pve_maint.' + module + '.execute') as execute:
                    self.assertEqual(0, main(argv + ['--plan', str(path)]))
                self.assertEqual(1, validate.call_count)
                execute.assert_not_called()

    def test_snapshot_action_mismatch_cannot_delete_via_create_command(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'plan.json'
            path.write_text(json.dumps({'action': 'cleanup'}))
            with patch('pve_maint.__main__.Client'), patch('sys.stderr'), \
                    patch('pve_maint.guest_snapshot.execute') as execute:
                self.assertEqual(2, main(['guest-snapshot', 'create', '--plan', str(path),
                                          '--execute', '--journal', str(Path(directory) / 'new.jsonl')]))
            execute.assert_not_called()

    def test_missing_journal_stops_before_client_creation(self):
        for argv in (['noout', 'apply'], ['guest-snapshot', 'create'], ['guest-snapshot', 'cleanup']):
            with self.subTest(argv=argv), patch('pve_maint.__main__.Client') as client, patch('sys.stderr'):
                with self.assertRaises(SystemExit) as error:
                    main(argv + ['--plan', 'unused.json', '--execute'])
                self.assertEqual(2, error.exception.code)
                client.assert_not_called()

    def test_backup_cli_reports_stale_as_exit_one_and_honors_selection(self):
        with patch('pve_maint.__main__.Client', return_value=BackupClient()), \
                patch('pve_maint.backup.now', return_value='2027-01-15T08:00:00+00:00'), \
                patch('builtins.print') as output:
            self.assertEqual(1, main(['backup-check', '--max-age-hours', '.5', '--vmid', '100']))
        report = json.loads(output.call_args.args[0])
        self.assertEqual([100], [row['vmid'] for row in report['guests']])
        self.assertEqual('stale', report['guests'][0]['freshness'])

    def test_wait_cli_separates_wait_and_read_timeouts(self):
        with patch('pve_maint.__main__.Client') as client, \
                patch('pve_maint.wait_node.wait', return_value={'healthy': False, 'timed_out': True}) as wait, \
                patch('builtins.print'):
            self.assertEqual(1, main(['--timeout', '7', 'wait-node', '--node', 'alpha',
                                      '--timeout', '60', '--journal', 'unused.jsonl']))
        self.assertEqual(7, client.call_args.kwargs['timeout'])
        self.assertEqual(60, wait.call_args.args[3])


if __name__ == '__main__':
    unittest.main()
