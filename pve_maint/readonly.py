"""Read-only maintenance reports; host commands describe the connection host only."""

from datetime import datetime, timezone
import re

from .core import MaintError, api_int


def inventory(client):
    """Capture cluster API data without collecting configuration or secrets."""
    return {
        "schema": 1,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "cluster_status": client.get("/cluster/status"),
        "resources": client.get("/cluster/resources"),
        "ha_resources": client.get("/cluster/ha/resources"),
    }


def _check(checks, name, operation):
    try:
        ok, detail = operation()
        checks[name] = {"ok": bool(ok), "detail": detail}
    except (MaintError, ValueError, TypeError, KeyError) as exc:
        checks[name] = {"ok": False, "detail": {"error": str(exc)}}


def _rows(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("expected a list of objects")
    return value


def _object(value):
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def _node_name(row):
    return row.get("node") or row.get("name") or str(row.get("id", "")).removeprefix("node/")


def _online(row):
    return row.get("online") in (1, True, "1") if "online" in row else row.get("status") == "online"


def _ceph_check(status, allow_ceph_noout=False):
    status = _object(status)
    ceph_health = _object(status.get("health", {}))
    health_status = ceph_health.get("status")
    osds = _object(status.get("osdmap", {}))
    osds = _object(osds.get("osdmap", osds))
    total, up, included = (api_int(osds.get(key), key) for key in ('num_osds', 'num_up_osds', 'num_in_osds'))
    osds_ok = total > 0 and total == up == included
    pgmap = _object(status.get("pgmap", {}))
    states = _rows(pgmap.get("pgs_by_state", []))
    pg_count = api_int(pgmap.get('num_pgs'), 'num_pgs')
    pgs_ok = pg_count > 0 and bool(states)
    observed = 0
    for state in states:
        state_name = state.get("state_name", "")
        if not isinstance(state_name, str):
            raise ValueError("expected a Ceph PG state name")
        tokens = set(state_name.split("+"))
        count = api_int(state.get('count', state.get('num')), 'PG count', 1)
        pgs_ok = pgs_ok and {"active", "clean"}.issubset(tokens)
        observed += count
    pgs_ok = pgs_ok and observed == pg_count
    checks = ceph_health.get("checks", {})
    noout_only = (
        health_status == "HEALTH_WARN" and isinstance(checks, dict)
        and set(checks) == {"OSDMAP_FLAGS"}
        and isinstance(checks["OSDMAP_FLAGS"], dict)
        and isinstance(checks["OSDMAP_FLAGS"].get("summary"), dict)
        and checks["OSDMAP_FLAGS"]["summary"].get("message") == "noout flag(s) set"
    )
    # These are permanent OSD feature flags, rather than maintenance overrides.
    feature_flags = {"sortbitwise", "recovery_deletes", "purged_snapdirs", "pglog_hardlimit"}
    observed_flags = {}
    flags_ok = True
    for source_name, source in (("osdmap", _object(status.get("osdmap", {}))), ("osdmap.osdmap", osds)):
        for key in ("flags", "flags_set"):
            if key not in source:
                continue
            raw = source[key]
            if isinstance(raw, str):
                flags = set(filter(None, re.split(r"[,\s]+", raw)))
            elif isinstance(raw, list) and all(isinstance(flag, str) for flag in raw):
                flags = set(raw)
            else:
                flags_ok = False
                observed_flags[source_name + "." + key] = raw
                continue
            observed_flags[source_name + "." + key] = sorted(flags)
            flags_ok = flags_ok and flags <= feature_flags | {"noout"}
    accepted_noout = bool(allow_ceph_noout and noout_only and flags_ok)
    detail = dict(status)
    detail["noout_policy"] = {
        "allowed": bool(allow_ceph_noout), "exact_noout_warning": noout_only,
        "observed_flags": observed_flags, "flags_ok": flags_ok,
        "accepted": accepted_noout, "mutes_present": bool(ceph_health.get("mutes")),
    }
    return ((health_status == "HEALTH_OK" or accepted_noout)
            and (not allow_ceph_noout or flags_ok)
            and not ceph_health.get("mutes") and osds_ok and pgs_ok), detail


def health(client, ceph=False, ceph_node=None, allow_ceph_noout=False):
    """Return individual fail-closed checks, retaining API failures as evidence."""
    if not ceph and (ceph_node is not None or allow_ceph_noout):
        raise MaintError("ceph_node and allow_ceph_noout require ceph=True")
    checks = {}
    cluster = []
    resources = []

    def cluster_check():
        nonlocal cluster
        cluster = _rows(client.get("/cluster/status"))
        entries = [row for row in cluster if row.get("type") == "cluster"]
        return all(row.get("quorate") in (1, True, "1") for row in entries), entries

    def resource_check():
        nonlocal resources
        resources = _rows(client.get("/cluster/resources"))
        return True, {"count": len(resources)}

    _check(checks, "cluster_quorum", cluster_check)
    _check(checks, "resources", resource_check)
    nodes = {}
    for row in cluster + resources:
        if row.get("type") == "node":
            name = _node_name(row)
            if name:
                # Either source reporting offline must keep the node offline.
                nodes[name] = nodes.get(name, True) and _online(row)
    checks["nodes_online"] = {"ok": bool(nodes) and all(nodes.values()), "detail": nodes}
    online = sorted(name for name, is_online in nodes.items() if is_online)
    for node in online:
        def tasks_check(node=node):
            tasks = _rows(client.get("/nodes/{}/tasks".format(node), source="active", limit=1000))
            blocking, ignored = [], []
            for task in tasks:
                endtime = task.get("endtime")
                try:
                    endtime = api_int(endtime, 'task endtime', 1)
                except MaintError:
                    endtime = 0
                completed = (endtime > 0 and isinstance(task.get("status"), str)
                             and bool(task["status"]) and task["status"] != "RUNNING")
                console = (task.get("status") == "RUNNING"
                           and task.get("type") in {"vncproxy", "vncshell", "termproxy", "vncterm"})
                (ignored if completed or console else blocking).append(task)
            if len(tasks) >= 1000:
                return False, {"tasks": tasks, "blocking": blocking, "ignored": ignored,
                               "limit_reached": True, "error": "Task list may be truncated; cannot exclude conflicting tasks"}
            return not blocking, {"tasks": tasks, "blocking": blocking, "ignored": ignored}

        def storage_check(node=node):
            storage = _rows(client.get("/nodes/{}/storage".format(node), enabled=1))
            return all(row.get("active") in (1, True, "1") for row in storage), storage

        _check(checks, "tasks/" + node, tasks_check)
        _check(checks, "storage/" + node, storage_check)
    if ceph:
        if ceph_node is not None and ceph_node not in online:
            raise MaintError("Ceph node must be an online cluster member: {}".format(ceph_node))
        if online:
            selected_node = ceph_node if ceph_node is not None else online[0]
            _check(checks, "ceph", lambda: _ceph_check(
                client.get("/nodes/{}/ceph/status".format(selected_node)), allow_ceph_noout))
            checks["ceph"]["node"] = selected_node
        else:
            checks["ceph"] = {"ok": False, "detail": {"error": "no online node available"}}
    return {"healthy": all(check["ok"] for check in checks.values()), "checks": checks}


HOST_COMMANDS = {
    "hostname": ["hostname"],
    "boot_id": ["cat", "/proc/sys/kernel/random/boot_id"],
    "kernel": ["uname", "-r"],
    "pveversion": ["pveversion", "-v"],
    "dpkg_audit": ["dpkg", "--audit"],
    "package_holds": ["apt-mark", "showhold"],
    "failed_units": ["systemctl", "--failed", "--no-legend", "--no-pager"],
    "disk_bytes": ["df", "-B1", "/", "/boot"],
    "disk_inodes": ["df", "-i", "/", "/boot"],
    "ip_address": ["ip", "-j", "address"],
    "ip_route": ["ip", "-j", "route"],
}


def _run(client, argv):
    try:
        result = client.run(list(argv))
        return {"rc": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
    except (MaintError, OSError) as exc:
        return {"rc": None, "stdout": "", "stderr": "", "error": str(exc)}


def _package_holds(result, allow_hold):
    allowlist = list(allow_hold)
    if any(not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?", name)
           for name in allowlist):
        raise MaintError("allow_hold entries must be exact package names")
    allowlist = sorted(set(allowlist))
    observed = sorted(set(result["stdout"].split()))
    return {"allowlist": allowlist, "observed": observed,
            "allowed": sorted(set(observed) & set(allowlist)),
            "unexpected": sorted(set(observed) - set(allowlist))}


def snapshot(client, ceph=False, ceph_node=None, allow_ceph_noout=False, allow_hold=()):
    report = {"schema": 1, "captured_at": datetime.now(timezone.utc).isoformat()}
    try:
        report.update(inventory(client))
    except MaintError as exc:
        report["inventory_error"] = str(exc)
    report["health"] = health(client, ceph=ceph, ceph_node=ceph_node, allow_ceph_noout=allow_ceph_noout)
    report["host_scope"] = "Host commands describe the connection host only (local or SSH target)."
    report["host_commands"] = {name: _run(client, argv) for name, argv in HOST_COMMANDS.items()}
    commands = report["host_commands"]
    report["package_holds"] = _package_holds(commands["package_holds"], allow_hold)
    report["healthy"] = (
        "inventory_error" not in report and report["health"]["healthy"]
        and all(result["rc"] == 0 for result in commands.values())
        and all(not commands[name]["stdout"].strip() for name in ("dpkg_audit", "failed_units"))
        and not report["package_holds"]["unexpected"]
    )
    return report


def package_plan(client, allow_hold=()):
    commands = {
        "dpkg_audit": ["dpkg", "--audit"],
        "package_holds": ["apt-mark", "showhold"],
        "simulation": ["apt-get", "--simulate", "-o", "Debug::NoLocking=1", "dist-upgrade"],
        "policy": ["apt-cache", "policy"],
    }
    results = {name: _run(client, argv) for name, argv in commands.items()}
    removals = [line for line in results["simulation"]["stdout"].splitlines() if re.match(r"^Remv\s", line)]
    holds = _package_holds(results["package_holds"], allow_hold)
    return {
        "schema": 1,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "host_scope": "Package commands describe the connection host only (local or SSH target).",
        "commands": results,
        "removals": removals,
        "package_holds": holds,
        "operator_review_required": True,
        "review_note": "Review the simulation and repository policy before any package changes; package indexes were not refreshed.",
        "healthy": all(result["rc"] == 0 for result in results.values())
        and not results["dpkg_audit"]["stdout"].strip()
        and not holds["unexpected"] and not removals,
    }


def compare(before, after, mode="state"):
    """Describe meaningful differences without accepting them as safe."""
    if mode not in ("state", "full"):
        raise MaintError("Compare mode must be state or full")
    for report in (before, after):
        if not isinstance(report, dict) or report.get('schema') != 1:
            raise MaintError('Compare requires inventory/snapshot JSON reports with schema 1')
        if 'inventory_error' not in report:
            if 'resources' not in report or 'cluster_status' not in report:
                raise MaintError('Compare requires resources and cluster_status in both reports')
            _rows(report['resources'])
            _rows(report['cluster_status'])
    changes = []
    observations = []

    def difference(kind, key, old, new):
        if old != new:
            changes.append({"kind": kind, "key": key, "before": old, "after": new})

    def observation(kind, key, old, new):
        if old != new:
            observations.append({"kind": kind, "key": key, "before": old, "after": new})

    def failures(value, path=""):
        """Keep collection failures significant even within volatile evidence."""
        result = {}
        if isinstance(value, dict):
            for key, item in value.items():
                child = path + "/" + str(key)
                if key in ("rc", "error"):
                    result[child] = item
                else:
                    result.update(failures(item, child))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                result.update(failures(item, path + "/" + str(index)))
        return result

    def guests(report):
        return {str(row.get("id") or "{}/{}".format(row.get("type"), row.get("vmid"))):
                {key: row.get(key) for key in ("node", "status", "maxmem")}
                for row in report.get("resources", []) if row.get("type") in ("qemu", "lxc")}

    old_guests, new_guests = guests(before), guests(after)
    for key in sorted(set(old_guests) | set(new_guests)):
        difference("guest", key, old_guests.get(key), new_guests.get(key))

    def nodes(report):
        result = {}
        for row in report.get("cluster_status", []) + report.get("resources", []):
            if row.get("type") == "node":
                key = _node_name(row)
                result[key] = result.get(key, True) and _online(row)
        return result

    old_nodes, new_nodes = nodes(before), nodes(after)
    for key in sorted(set(old_nodes) | set(new_nodes)):
        difference("node", key, old_nodes.get(key), new_nodes.get(key))

    def cluster_names(report):
        return sorted(str(row.get("name")) for row in report.get("cluster_status", []) if row.get("type") == "cluster")

    difference("cluster", "name", cluster_names(before), cluster_names(after))
    if mode == "full":
        difference("health", "health", before.get("health"), after.get("health"))
    else:
        old_health, new_health = before.get("health", {}), after.get("health", {})
        difference("health", "healthy", old_health.get("healthy"), new_health.get("healthy"))
        old_checks, new_checks = old_health.get("checks", {}), new_health.get("checks", {})
        for key in sorted(set(old_checks) | set(new_checks)):
            difference("health", key, old_checks.get(key, {}).get("ok"), new_checks.get(key, {}).get("ok"))
        difference("health", "collection_errors", failures(old_health), failures(new_health))
        observation("health", "detail", old_health, new_health)
    difference("health", "healthy", before.get("healthy"), after.get("healthy"))
    difference("package_holds", "policy", before.get("package_holds"), after.get("package_holds"))
    old_commands, new_commands = before.get("host_commands", {}), after.get("host_commands", {})
    for key in sorted(set(old_commands) | set(new_commands)):
        old, new = old_commands.get(key), new_commands.get(key)
        if mode == "state" and key in {"disk_bytes", "disk_inodes", "ip_address", "ip_route"}:
            # Missing command evidence and command failures require review too.
            difference("host_command", key + "/collection", failures(old), failures(new))
            if (old is None) != (new is None):
                difference("host_command", key, old, new)
            observation("host_command", key, old, new)
        else:
            difference("host_command", key, old, new)
    difference("inventory", "error", before.get("inventory_error"), after.get("inventory_error"))
    incomplete = any('inventory_error' in report for report in (before, after))
    if incomplete:
        changes.append({'kind': 'incomplete', 'key': 'inventory', 'before': before.get('inventory_error'),
                        'after': after.get('inventory_error')})
    unhealthy = any(
        report.get("healthy") is False or report.get("health", {}).get("healthy") is False
        or any(result.get("rc") != 0 or result.get("error")
               for result in report.get("host_commands", {}).values())
        for report in (before, after)
    )
    return {"mode": mode, "changed": bool(changes), "changes": changes, "observations": observations,
            "operator_review_required": bool(changes) or unhealthy}
