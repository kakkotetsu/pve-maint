import copy
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from pve_maint import noout
from pve_maint.core import MaintError


class FakeClient:
    def __init__(self, active=()):
        self.active = set(active)
        self.flags = None
        self.cluster = [{'type': 'cluster', 'name': 'lab', 'quorate': 1},
                        {'type': 'node', 'name': 'node-a', 'online': 1, 'id': 'node/node-a'}]
        self.fsid = 'example-ceph-fsid'
        self.mutations = []
        self.failure = None
        self.after_set = None
        self.health = 'HEALTH_OK'
        self.osds = 1
        self.storage = 1

    def get(self, path, **params):
        if path == '/cluster/status':
            return copy.deepcopy(self.cluster)
        if path == '/cluster/resources':
            return [{'type': 'node', 'node': 'node-a', 'status': 'online'}]
        if path == '/nodes/node-a/tasks':
            return []
        if path == '/nodes/node-a/storage':
            return [{'active': self.storage}]
        if path == '/cluster/ceph/flags':
            return copy.deepcopy(self.flags) if self.flags is not None else [
                {'name': name, 'value': int(name in self.active)}
                for name in sorted(self.active | {'noout', 'norebalance'})]
        if path == '/nodes/node-a/ceph/status':
            health = {'status': self.health}
            if 'noout' in self.active and self.health == 'HEALTH_OK':
                health = {'status': 'HEALTH_WARN', 'checks': {'OSDMAP_FLAGS': {
                    'summary': {'message': 'noout flag(s) set'}}}}
            return {'fsid': self.fsid, 'health': health,
                    'osdmap': {'num_osds': 1, 'num_up_osds': self.osds, 'num_in_osds': 1,
                               'flags': ','.join(sorted(self.active))},
                    'pgmap': {'num_pgs': 1, 'pgs_by_state': [{'state_name': 'active+clean', 'count': 1}]}}
        raise AssertionError('Unexpected GET: ' + path)

    def logged_api(self, method, path, params, **kwargs):
        self.mutations.append((method, path, params))
        kwargs['on_started'](pid=123)
        if self.failure in ('unknown', 'timeout'):
            raise MaintError('CLI outcome unknown: ' + self.failure)
        if params['value']:
            self.active.add('noout')
        else:
            self.active.remove('noout')
        if self.after_set:
            self.after_set()
        return {'returncode': 1 if self.failure == 'cli' else 0, 'output': None,
                'stdout_log': kwargs['log_prefix'] + '.stdout.log',
                'stderr_log': kwargs['log_prefix'] + '.stderr.log'}


class NooutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.owner = os.path.join(self.temp.name, 'acquire.jsonl')
        self.release = os.path.join(self.temp.name, 'release.jsonl')

    def events(self, path):
        with open(path) as stream:
            return [json.loads(line) for line in stream]

    def acquire(self, client):
        plan = noout.make_plan(client, 'acquire', 'node-a')
        result = noout.execute(client, plan, self.owner)
        return plan, result

    def release_plan(self, client):
        return noout.make_plan(client, 'release', 'node-a', self.owner)

    def test_acquire_release_preserves_all_flags_and_consumes_owner(self):
        client = FakeClient({'sortbitwise', 'purged_snapdirs'})
        before = set(client.active)
        plan, result = self.acquire(client)
        self.assertTrue(result['owned'])
        self.assertEqual(plan['ownership_id'], result['ownership_id'])
        self.assertEqual(result['before_flags'], sorted(before))
        self.assertEqual(client.active, before | {'noout'})
        release = self.release_plan(client)
        original = self.events(self.owner)
        self.assertEqual(noout.refresh_plan(client, release)['ownership_id'], plan['ownership_id'])
        self.assertEqual(self.events(self.owner), original)
        result = noout.execute(client, release, self.release)
        self.assertEqual(result['after_flags'], sorted(before))
        self.assertEqual(client.active, before)
        self.assertEqual(client.mutations, [('set', '/cluster/ceph/flags/noout', {'value': 1}),
                                            ('set', '/cluster/ceph/flags/noout', {'value': 0})])
        self.assertEqual(self.events(self.owner)[-1]['event'], 'release_claim')
        with self.assertRaises(MaintError):
            self.release_plan(client)
        for path in (self.owner, self.release):
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_preexisting_noout_is_never_owned_or_unset(self):
        client = FakeClient({'noout'})
        _, result = self.acquire(client)
        self.assertFalse(result['owned'])
        plan = self.release_plan(client)
        self.assertFalse(plan['owned'])
        self.assertFalse(noout.execute(client, plan, self.release)['owned'])
        self.assertEqual(client.active, {'noout'})
        self.assertEqual(client.mutations, [])

    def test_invalid_api_flags_and_fsid_rejected(self):
        for value in ({'noout': 0}, [], [{}], [{'name': 'noout', 'value': 'false'}],
                      [{'name': 'noout', 'value': 2}], [{'name': 'noout', 'value': None}],
                      [{'name': 'noout', 'value': 0}, {'name': 'noout', 'value': 1}],
                      [{'name': 'noout', 'value': 0}, {'name': [], 'value': 0}]):
            with self.subTest(value=value):
                client = FakeClient()
                client.flags = value
                with self.assertRaises(MaintError):
                    noout.make_plan(client, 'acquire', 'node-a')
        for fsid in (None, '', ' ', 1, {}):
            client = FakeClient()
            client.fsid = fsid
            with self.subTest(fsid=fsid), self.assertRaises(MaintError):
                noout.make_plan(client, 'acquire', 'node-a')

    def test_health_quorum_online_storage_osd_gate(self):
        for failure in ('health', 'quorum', 'online', 'storage', 'osd'):
            client = FakeClient()
            if failure == 'health':
                client.health = 'HEALTH_ERR'
            elif failure == 'quorum':
                client.cluster[0]['quorate'] = 0
            elif failure == 'online':
                client.cluster[1]['online'] = 0
            elif failure == 'storage':
                client.storage = 0
            else:
                client.osds = 0
            with self.subTest(failure=failure):
                plan = noout.make_plan(client, 'acquire', 'node-a')
                self.assertFalse(plan['executable'])
                self.assertEqual(client.mutations, [])

    def test_numeric_string_flags_are_normalized(self):
        client = FakeClient()
        client.flags = [{'name': 'noout', 'value': '0'}]
        plan = noout.make_plan(client, 'acquire', 'node-a')
        self.assertTrue(plan['executable'])
        self.assertTrue(plan['owned'])

    def test_owned_release_health_failure_is_warning_not_blocker(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            owner = os.path.join(directory, 'owner')
            noout.execute(client, noout.make_plan(client, 'acquire', 'node-a'), owner)
            client.osds = 0
            plan = noout.make_plan(client, 'release', 'node-a', owner)
            self.assertTrue(plan['executable'])
            self.assertTrue(plan['warnings'])
            result = noout.execute(client, plan, os.path.join(directory, 'release'))
            self.assertNotIn('noout', client.active)
            self.assertTrue(result['warnings'])

    def test_preexisting_noout_never_cleared_even_during_health_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient(active=['noout'])
            owner = os.path.join(directory, 'owner')
            noout.execute(client, noout.make_plan(client, 'acquire', 'node-a'), owner)
            client.osds = 0
            result = noout.execute(client, noout.make_plan(client, 'release', 'node-a', owner),
                                   os.path.join(directory, 'release'))
            self.assertFalse(result['owned'])
            self.assertIn('noout', client.active)
            self.assertEqual([], client.mutations)

    def test_expired_cluster_fsid_flags_and_tampered_plan_stop_before_set(self):
        for failure in ('expired', 'cluster', 'fsid', 'flags', 'owned', 'ownership', 'malformed'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                plan = noout.make_plan(client, 'acquire', 'node-a')
                if failure == 'expired':
                    plan['created_at'] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
                elif failure == 'cluster':
                    client.cluster[0]['name'] = 'other'
                elif failure == 'fsid':
                    client.fsid = 'other-fsid'
                elif failure == 'flags':
                    client.active.add('sortbitwise')
                elif failure == 'owned':
                    plan['owned'] = False
                elif failure == 'ownership':
                    plan['ownership_id'] = ''
                else:
                    del plan['action']
                with self.assertRaises(MaintError):
                    noout.execute(client, plan, os.path.join(directory, 'journal'))
                self.assertEqual(client.mutations, [])

    def test_failed_unknown_timeout_or_failed_verification_has_no_complete_owner(self):
        for failure in ('cli', 'unknown', 'timeout', 'flags', 'fsid', 'identity'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                client.failure = failure
                if failure == 'flags':
                    client.after_set = lambda: client.active.add('sortbitwise')
                elif failure == 'fsid':
                    client.after_set = lambda: setattr(client, 'fsid', 'other-fsid')
                elif failure == 'identity':
                    client.after_set = lambda: client.cluster[0].update(name='other')
                path = os.path.join(directory, 'journal')
                with self.assertRaises(MaintError):
                    noout.execute(client, noout.make_plan(client, 'acquire', 'node-a'), path)
                events = self.events(path)
                self.assertEqual(events[-1]['event'], 'halted')
                self.assertFalse(any(row['event'] in ('result', 'complete') for row in events))
                with self.assertRaises(MaintError):
                    noout.make_plan(client, 'release', 'node-a', path)
                self.assertEqual(len(client.mutations), 1)

    def test_release_rejects_external_flags_identity_and_fsid_change(self):
        for failure in ('flags', 'identity', 'fsid'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                owner = os.path.join(directory, 'owner')
                noout.execute(client, noout.make_plan(client, 'acquire', 'node-a'), owner)
                if failure == 'flags':
                    client.active.add('sortbitwise')
                elif failure == 'identity':
                    client.cluster[0]['name'] = 'other'
                else:
                    client.fsid = 'other-fsid'
                with self.assertRaises(MaintError):
                    noout.make_plan(client, 'release', 'node-a', owner)
                self.assertEqual(len(client.mutations), 1)

    def test_malformed_or_halted_owner_cannot_release(self):
        client = FakeClient()
        self.acquire(client)
        valid = self.events(self.owner)
        for failure in ('empty', 'json', 'partial', 'halted', 'claimed', 'before', 'owned', 'result', 'api', 'api-type', 'uuid-type'):
            rows = copy.deepcopy(valid)
            if failure == 'empty':
                rows = []
            elif failure == 'partial':
                rows.pop()
            elif failure in ('halted', 'claimed'):
                rows.append({'event': 'halted' if failure == 'halted' else 'release_claim'})
            elif failure == 'before':
                rows[-1]['result']['before_flags'] = ['noout']
            elif failure == 'owned':
                rows[-1]['result']['owned'] = False
            elif failure == 'result':
                rows[-2]['result']['fsid'] = 'other'
            elif failure == 'api':
                for row in rows[-2:]:
                    row['result']['api_result']['returncode'] = 1
            elif failure == 'api-type':
                for row in rows[-2:]:
                    row['result']['api_result'] = None
            elif failure == 'uuid-type':
                rows[0]['plan']['ownership_id'] = 1
                for row in rows[-2:]:
                    row['result']['ownership_id'] = 1
            with open(self.owner, 'w') as stream:
                stream.write('bad json\n' if failure == 'json' else ''.join(json.dumps(row) + '\n' for row in rows))
            with self.subTest(failure=failure), self.assertRaises(MaintError):
                self.release_plan(client)
        self.assertEqual(len(client.mutations), 1)

    def test_owner_permissions_symlink_and_nonregular_rejected(self):
        client = FakeClient()
        self.acquire(client)
        os.chmod(self.owner, 0o644)
        with self.assertRaisesRegex(MaintError, '0600'):
            self.release_plan(client)
        os.chmod(self.owner, 0o600)
        link = os.path.join(self.temp.name, 'link')
        os.symlink(self.owner, link)
        fifo = os.path.join(self.temp.name, 'fifo')
        os.mkfifo(fifo, 0o600)
        for path in (link, fifo, self.temp.name):
            with self.subTest(path=path), self.assertRaises(MaintError):
                noout.make_plan(client, 'release', 'node-a', path)

    def test_existing_output_and_same_owner_path_stop_before_claim(self):
        client = FakeClient()
        self.acquire(client)
        plan = self.release_plan(client)
        before = self.events(self.owner)
        with self.assertRaises(FileExistsError):
            noout.execute(client, plan, self.owner)
        self.assertEqual(self.events(self.owner), before)
        self.assertEqual(len(client.mutations), 1)

    def test_concurrent_release_lock_stops_without_claim_or_unset(self):
        client = FakeClient()
        self.acquire(client)
        plan = self.release_plan(client)
        with open(self.owner, 'r+') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(MaintError, 'locked'):
                noout.execute(client, plan, self.release)
        self.assertEqual(self.events(self.owner)[-1]['event'], 'complete')
        self.assertEqual(len(client.mutations), 1)

    def test_owner_append_between_plan_and_apply_stops_without_unset(self):
        client = FakeClient()
        self.acquire(client)
        plan = self.release_plan(client)
        with open(self.owner, 'a') as stream:
            stream.write(json.dumps({'event': 'release_claim'}) + '\n')
        with self.assertRaises(MaintError):
            noout.execute(client, plan, self.release)
        self.assertEqual(len(client.mutations), 1)

    def test_owner_is_rechecked_under_release_lock(self):
        client = FakeClient()
        self.acquire(client)
        plan = self.release_plan(client)
        original_open = noout._open_owner

        def open_owner(path, writable=False):
            if writable:
                with open(path, 'a') as stream:
                    stream.write(json.dumps({'event': 'release_claim'}) + '\n')
            return original_open(path, writable)

        with patch('pve_maint.noout._open_owner', side_effect=open_owner):
            with self.assertRaises(MaintError):
                noout.execute(client, plan, self.release)
        self.assertEqual(len(client.mutations), 1)

    def test_failed_release_claim_cannot_be_reused(self):
        for failure in ('cli', 'unknown', 'timeout', 'flags'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                owner = os.path.join(directory, 'owner')
                noout.execute(client, noout.make_plan(client, 'acquire', 'node-a'), owner)
                plan = noout.make_plan(client, 'release', 'node-a', owner)
                client.failure = failure
                if failure == 'flags':
                    client.after_set = lambda: client.active.add('sortbitwise')
                path = os.path.join(directory, 'release')
                with self.assertRaises(MaintError):
                    noout.execute(client, plan, path)
                self.assertEqual(self.events(owner)[-1]['event'], 'release_claim')
                self.assertEqual(self.events(path)[-1]['event'], 'halted')
                self.assertFalse(any(row['event'] == 'complete' for row in self.events(path)))
                with self.assertRaises(MaintError):
                    noout.make_plan(client, 'release', 'node-a', owner)
                self.assertEqual(len(client.mutations), 2)

    def test_claim_is_synced_before_unset_and_output_is_reserved(self):
        client = FakeClient()
        self.acquire(client)
        plan = self.release_plan(client)
        original = client.logged_api

        def logged(*args, **kwargs):
            self.assertEqual(self.events(self.owner)[-1]['event'], 'release_claim')
            self.assertEqual(self.events(self.release)[0]['event'], 'start')
            return original(*args, **kwargs)

        client.logged_api = logged
        noout.execute(client, plan, self.release)

    def test_invalid_action_node_and_owner_combinations(self):
        for action, node, owner in (('invalid', 'node-a', None), ('release', 'node-a', None),
                                    ('acquire', 'node-a', self.owner), ('acquire', '../bad', None)):
            with self.subTest(action=action, node=node), self.assertRaises(MaintError):
                noout.make_plan(FakeClient(), action, node, owner)


if __name__ == '__main__':
    unittest.main()
