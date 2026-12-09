import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pve_maint.core import Client, MaintError
from pve_maint.migration import Journal
from pve_maint.operations import task


class TaskDeadlineTests(unittest.TestCase):
    def test_native_status_read_uses_remaining_task_budget_and_rejects_late_ok(self):
        for late in (False, True):
            with self.subTest(late=late), tempfile.TemporaryDirectory() as directory:
                clock = [10]
                client = Client(timeout=120)
                def status_read(*args, **kwargs):
                    self.assertEqual(2, kwargs['timeout'])
                    if late:
                        clock[0] = 13
                    return subprocess.CompletedProcess([], 0, json.dumps({'status': 'stopped', 'exitstatus': 'OK'}), '')
                with patch('time.monotonic', side_effect=lambda: clock[0]), \
                        patch.object(client, 'task', return_value={'upid': 'UPID:alpha:1:2:3:qmsnapshot:100:root@pam:', 'returncode': 0}) as submit, \
                        patch('subprocess.run', side_effect=status_read) as read:
                    with Journal(Path(directory) / 'journal.jsonl') as journal:
                        if late:
                            with self.assertRaisesRegex(MaintError, 'deadline expired'):
                                task(client, journal, {'node': 'alpha', 'vmid': 100}, 'snapshot',
                                     '/nodes/alpha/qemu/100/snapshot', {}, 'qmsnapshot', task_timeout=2)
                        else:
                            result = task(client, journal, {'node': 'alpha', 'vmid': 100}, 'snapshot',
                                          '/nodes/alpha/qemu/100/snapshot', {}, 'qmsnapshot', task_timeout=2)
                            self.assertEqual(0, result['returncode'])
                self.assertEqual(1, submit.call_count)
                self.assertEqual(1, read.call_count)
                self.assertIsNone(client.read_deadline)


if __name__ == '__main__':
    unittest.main()
