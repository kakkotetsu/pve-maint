import copy
import subprocess
import unittest

from pve_maint.core import MaintError
from pve_maint.readonly import compare, health, inventory, package_plan, snapshot


class FakeClient:
    def __init__(self):
        self.data = {
            "/cluster/status": [{"type": "cluster", "name": "lab", "quorate": 1}, {"type": "node", "name": "pve1", "online": 1}],
            "/cluster/resources": [{"type": "node", "node": "pve1", "status": "online"}, {"type": "qemu", "id": "qemu/100", "vmid": 100, "node": "pve1", "status": "running", "maxmem": 1024}],
            "/cluster/ha/resources": [],
            "/nodes/pve1/tasks": [],
            "/nodes/pve1/storage": [{"storage": "local", "active": 1}],
            "/nodes/pve1/ceph/status": {
                "health": {"status": "HEALTH_OK"},
                "osdmap": {"osdmap": {"num_osds": 3, "num_up_osds": 3, "num_in_osds": 3}},
                "pgmap": {"num_pgs": 32, "pgs_by_state": [{"state_name": "active+clean", "count": 32}]},
            },
        }
        self.responses = {}
        self.get_calls = []
        self.run_calls = []

    def get(self, path, **params):
        self.get_calls.append((path, params))
        value = self.data[path]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)

    def run(self, argv):
        self.run_calls.append(argv)
        value = self.responses.get(tuple(argv), subprocess.CompletedProcess(argv, 0, "", ""))
        if isinstance(value, Exception):
            raise value
        return value


class ReadonlyTests(unittest.TestCase):
    def test_inventory(self):
        result = inventory(FakeClient())
        self.assertEqual(result["schema"], 1)
        self.assertIn("+00:00", result["captured_at"])
        self.assertEqual(result["ha_resources"], [])

    def test_health_success_and_query_parameters(self):
        client = FakeClient()
        self.assertTrue(health(client)["healthy"])
        self.assertIn(("/nodes/pve1/tasks", {"source": "active", "limit": 1000}), client.get_calls)
        self.assertIn(("/nodes/pve1/storage", {"enabled": 1}), client.get_calls)
        self.assertNotIn(("/nodes/pve1/ceph/status", {}), client.get_calls)

    def test_quorum_offline_task_storage_and_api_failure(self):
        cases = [
            ("/cluster/status", [{"type": "cluster", "quorate": 0}], "cluster_quorum"),
            ("/cluster/resources", [{"type": "node", "node": "pve1", "status": "offline"}], "nodes_online"),
            ("/nodes/pve1/tasks", [{"upid": "active"}], "tasks/pve1"),
            ("/nodes/pve1/storage", [{"active": 0}], "storage/pve1"),
            ("/nodes/pve1/tasks", MaintError("API unavailable"), "tasks/pve1"),
        ]
        for path, value, check in cases:
            with self.subTest(check=check):
                client = FakeClient()
                client.data[path] = value
                result = health(client)
                self.assertFalse(result["healthy"])
                self.assertFalse(result["checks"][check]["ok"])

    def test_no_nodes_fails(self):
        client = FakeClient()
        client.data["/cluster/status"] = []
        client.data["/cluster/resources"] = []
        result = health(client, ceph=True)
        self.assertFalse(result["healthy"])
        self.assertFalse(result["checks"]["ceph"]["ok"])

    def test_active_tasks_are_classified_fail_closed(self):
        for task_type in ("vncproxy", "vncshell", "termproxy", "vncterm"):
            with self.subTest(console=task_type):
                client = FakeClient()
                task = {"type": task_type, "status": "RUNNING"}
                client.data["/nodes/pve1/tasks"] = [task]
                result = health(client)
                self.assertTrue(result["healthy"])
                self.assertEqual(result["checks"]["tasks/pve1"]["detail"],
                                 {"tasks": [task], "blocking": [], "ignored": [task]})
        for task in ({"type": "unknown", "status": "RUNNING"},
                     {"type": "qmigrate", "status": "RUNNING", "endtime": 123},
                     {"type": "vncproxy"}, {"status": "OK"},
                     {"type": "vncproxy", "endtime": 123}):
            with self.subTest(blocking=task):
                client = FakeClient()
                client.data["/nodes/pve1/tasks"] = [task]
                self.assertFalse(health(client)["healthy"])
        client = FakeClient()
        terminal = {"type": "unknown", "status": "OK", "endtime": 123}
        client.data["/nodes/pve1/tasks"] = [terminal]
        self.assertTrue(health(client)["healthy"])

    def test_task_list_at_limit_cannot_be_assumed_complete(self):
        client = FakeClient()
        client.data['/nodes/pve1/tasks'] = [{'type': 'vncproxy', 'status': 'RUNNING'}] * 1000
        report = health(client)
        self.assertFalse(report['healthy'])
        self.assertTrue(report['checks']['tasks/pve1']['detail']['limit_reached'])

    def test_ceph_node_requires_online_membership_and_ceph(self):
        for kwargs in ({"ceph_node": "pve1"}, {"allow_ceph_noout": True}):
            with self.assertRaises(MaintError):
                health(FakeClient(), **kwargs)
        for node in ("unknown", "pve2"):
            client = FakeClient()
            client.data["/cluster/status"].append({"type": "node", "name": "pve2", "online": 0})
            with self.assertRaises(MaintError):
                health(client, ceph=True, ceph_node=node)
        client = FakeClient()
        client.data["/cluster/status"].append({"type": "node", "name": "pve2", "online": 1})
        client.data["/nodes/pve2/tasks"] = []
        client.data["/nodes/pve2/storage"] = []
        client.data["/nodes/pve2/ceph/status"] = client.data["/nodes/pve1/ceph/status"]
        self.assertTrue(health(client, ceph=True, ceph_node="pve2")["healthy"])
        self.assertIn(("/nodes/pve2/ceph/status", {}), client.get_calls)
        self.assertNotIn(("/nodes/pve1/ceph/status", {}), client.get_calls)

    def test_ceph_noout_exception_is_exact_and_retains_evidence(self):
        client = FakeClient()
        status = client.data["/nodes/pve1/ceph/status"]
        status["health"] = {"status": "HEALTH_WARN", "checks": {
            "OSDMAP_FLAGS": {"summary": {"message": "noout flag(s) set"}}}}
        status["osdmap"]["osdmap"]["flags"] = "sortbitwise,noout,recovery_deletes,purged_snapdirs,pglog_hardlimit"
        status["osdmap"]["osdmap"]["flags_set"] = ["noout", "sortbitwise"]
        self.assertFalse(health(client, ceph=True)["healthy"])
        report = health(client, ceph=True, allow_ceph_noout=True)
        self.assertTrue(report["healthy"])
        self.assertTrue(report["checks"]["ceph"]["detail"]["noout_policy"]["accepted"])
        baseline = copy.deepcopy(status)
        for mutation in ("other_warning", "summary", "mutes", "osds", "pgs", "flags", "flags_set"):
            with self.subTest(mutation=mutation):
                status = copy.deepcopy(baseline)
                client.data["/nodes/pve1/ceph/status"] = status
                if mutation == "other_warning":
                    status["health"]["checks"]["PG_DEGRADED"] = {}
                elif mutation == "summary":
                    status["health"]["checks"]["OSDMAP_FLAGS"]["summary"]["message"] += " "
                elif mutation == "mutes":
                    status["health"]["mutes"] = [{"code": "PG_DEGRADED"}]
                elif mutation == "osds":
                    status["osdmap"]["osdmap"]["num_up_osds"] = 2
                elif mutation == "pgs":
                    status["pgmap"]["pgs_by_state"][0]["state_name"] = "active+degraded"
                elif mutation == "flags":
                    status["osdmap"]["osdmap"]["flags"] += ",norebalance"
                else:
                    status["osdmap"]["osdmap"]["flags_set"].append("norecover")
                self.assertFalse(health(client, ceph=True, allow_ceph_noout=True)["healthy"])

    def test_ceph_checks_health_osds_and_pgs(self):
        self.assertTrue(health(FakeClient(), ceph=True)["healthy"])
        for field in ("health", "osds", "pgs", "zero_pgs", "malformed"):
            with self.subTest(field=field):
                client = FakeClient()
                status = client.data["/nodes/pve1/ceph/status"]
                if field == "health":
                    status["health"]["status"] = "HEALTH_WARN"
                elif field == "osds":
                    status["osdmap"]["osdmap"]["num_in_osds"] = 2
                elif field == "pgs":
                    status["pgmap"]["pgs_by_state"][0]["state_name"] = "active+degraded"
                elif field == "zero_pgs":
                    status["pgmap"]["num_pgs"] = 0
                else:
                    status["pgmap"] = None
                self.assertFalse(health(client, ceph=True)["healthy"])

    def test_snapshot_records_command_failure_and_timeout(self):
        client = FakeClient()
        client.responses[("uname", "-r")] = subprocess.CompletedProcess([], 1, "", "failure")
        client.responses[("hostname",)] = MaintError("timeout")
        result = snapshot(client)
        self.assertFalse(result["healthy"])
        self.assertEqual(result["host_commands"]["kernel"]["rc"], 1)
        self.assertEqual(result["host_commands"]["hostname"]["error"], "timeout")
        self.assertIn("connection host only", result["host_scope"])
        self.assertEqual(len(client.run_calls), 11)

    def test_snapshot_retains_health_after_inventory_failure(self):
        client = FakeClient()
        client.data["/cluster/ha/resources"] = MaintError("HA unavailable")
        result = snapshot(client)
        self.assertFalse(result["healthy"])
        self.assertEqual(result["inventory_error"], "HA unavailable")
        self.assertTrue(result["health"]["healthy"])

    def test_package_plan_flags_removals_audit_holds_and_failures(self):
        self.assertTrue(package_plan(FakeClient())["operator_review_required"])
        cases = [
            (("dpkg", "--audit"), 0, "incomplete package"),
            (("apt-mark", "showhold"), 0, "pve-manager"),
            (("apt-get", "--simulate", "-o", "Debug::NoLocking=1", "dist-upgrade"), 0, "Remv pve-manager [1.0]\n"),
            (("apt-cache", "policy"), 1, ""),
        ]
        for argv, rc, stdout in cases:
            with self.subTest(argv=argv):
                client = FakeClient()
                client.responses[argv] = subprocess.CompletedProcess(argv, rc, stdout, "")
                self.assertFalse(package_plan(client)["healthy"])
                self.assertEqual(len(client.run_calls), 4)

    def test_explicit_hold_allowlist_does_not_relax_audit_or_failed_units(self):
        for report_function in (snapshot, package_plan):
            client = FakeClient()
            client.responses[("apt-mark", "showhold")] = subprocess.CompletedProcess([], 0, "pve-manager\n", "")
            self.assertFalse(report_function(client)["healthy"])
            report = report_function(client, allow_hold=("pve-manager", "pve-manager"))
            self.assertTrue(report["healthy"])
            self.assertEqual(report["package_holds"], {"allowlist": ["pve-manager"],
                "observed": ["pve-manager"], "allowed": ["pve-manager"], "unexpected": []})
            self.assertFalse(report_function(client, allow_hold=("pve",))["healthy"])
            client.responses[("dpkg", "--audit")] = subprocess.CompletedProcess([], 0, "broken", "")
            self.assertFalse(report_function(client, allow_hold=("pve-manager",))["healthy"])
            with self.assertRaises(MaintError):
                report_function(client, allow_hold=("pve-*",))
        client = FakeClient()
        client.responses[("systemctl", "--failed", "--no-legend", "--no-pager")] = subprocess.CompletedProcess([], 0, "failed.service", "")
        self.assertFalse(snapshot(client, allow_hold=("pve-manager",))["healthy"])

    def test_compare_ignores_timestamp_and_reports_meaningful_changes(self):
        before = snapshot(FakeClient())
        after = copy.deepcopy(before)
        after["captured_at"] = "later"
        self.assertFalse(compare(before, after)["changed"])
        after["resources"][1].update(node="pve2", status="stopped", maxmem=2048)
        after["resources"].append({"type": "lxc", "id": "lxc/101", "node": "pve2", "status": "running"})
        after["cluster_status"][0]["name"] = "other"
        after["cluster_status"][1]["online"] = 0
        after["health"]["healthy"] = False
        after["host_commands"]["boot_id"]["stdout"] = "new boot"
        result = compare(before, after)
        self.assertTrue(result["changed"])
        self.assertTrue(result["operator_review_required"])
        self.assertEqual({item["kind"] for item in result["changes"]}, {"guest", "node", "cluster", "health", "host_command"})
        removed = compare(after, before)
        guest = next(item for item in removed["changes"] if item["key"] == "lxc/101")
        self.assertIsNone(guest["after"])

    def test_compare_rejects_non_reports_and_flags_incomplete_inventory(self):
        with self.assertRaises(MaintError):
            compare({}, {})
        incomplete = {'schema': 1, 'inventory_error': 'unavailable'}
        self.assertTrue(compare(incomplete, incomplete)['operator_review_required'])

    def test_compare_state_separates_volatile_observations(self):
        before = snapshot(FakeClient(), ceph=True)
        for command in ("disk_bytes", "disk_inodes", "ip_address", "ip_route"):
            after = copy.deepcopy(before)
            after["host_commands"][command]["stdout"] = "new observation"
            report = compare(before, after)
            self.assertFalse(report["changed"])
            self.assertFalse(report["operator_review_required"])
            self.assertTrue(report["observations"])
            self.assertTrue(compare(before, after, mode="full")["changed"])
        after = copy.deepcopy(before)
        after["health"]["checks"]["ceph"]["detail"]["pgmap"]["num_pgs"] = 64
        after["health"]["checks"]["tasks/pve1"]["detail"]["tasks"] = [{"type": "vncproxy", "status": "RUNNING"}]
        self.assertFalse(compare(before, after)["changed"])
        self.assertTrue(compare(before, after, mode="full")["changed"])

    def test_compare_collection_failures_remain_significant(self):
        before = snapshot(FakeClient())
        after = copy.deepcopy(before)
        after["host_commands"]["disk_bytes"]["rc"] = 1
        self.assertTrue(compare(before, after)["changed"])
        self.assertTrue(compare(after, after)["operator_review_required"])
        after = copy.deepcopy(before)
        after["health"]["checks"]["tasks/pve1"]["detail"] = {"error": "unavailable"}
        self.assertTrue(compare(before, after)["changed"])
        after = copy.deepcopy(before)
        after["package_holds"]["allowlist"] = ["pve-manager"]
        self.assertTrue(compare(before, after)["changed"])
        with self.assertRaises(MaintError):
            compare(before, after, mode="invalid")


if __name__ == "__main__":
    unittest.main()
