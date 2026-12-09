# Design and scope

Connection destinations, guest selections, and maintenance policy come from CLI arguments and existing SSH configuration. The tool reads current state from PVE APIs and revalidates saved plans immediately before execution. See [apis.md](apis.md) for endpoint contracts and [validation.md](validation.md) for verification limits.

## Planning and execution

| Operation | Checks and behavior |
| --- | --- |
| Guest migration checks | Runtime state, HA, locks, pending changes, migration eligibility, and RAM before migration; placement and runtime checks afterward |
| Sequential migration | One online migration at a time, saved results, and no subsequent submission after failure or uncertainty |
| Evacuation planning | Checks for every selected guest, conservative RAM estimates, and separation constraints for redundant guests |
| Host state capture | Quorum, tasks, storage, optional Ceph health, and OS, boot, and package state |
| Package planning | APT simulation, candidate policy, holds, and audit results; no package installation |

Migration plans use schema 2 and include policy; older migration plans must be regenerated. Guest snapshots and noout operations also use read-only planning, one-hour plan expiry, pre-execution revalidation, mode-0600 journals, and verification after each guest or operation. Commands require `--execute` to perform a planned change. Failed or uncertain operations are never automatically retried.

## Synchronous CLI and task verification

`pvesh create .../migrate --online 1` runs as a synchronous CLI. Output goes to regular log files. After it exits, the tool validates the trailing JSON UPID and checks the PVE task result. It also accepts pvesh proxy output that wraps the log and UPID in a JSON string. It does not infer a UPID from arbitrary log lines: the final JSON string must match the expected source, VM ID, and task type. Migration success requires CLI exit code zero, a successful PVE task, target QMP state, and cluster placement.

Change commands use `Popen(start_new_session=True, stdin=DEVNULL)` with regular files for stdout and stderr. Ctrl-C in the caller does not directly reach the child. A wait deadline does not kill the child, which may continue writing logs. A daemon thread waits to reap a live child while the caller remains alive; the child may outlive the caller. SSH disconnection can still affect remote execution, so remote continuation is not guaranteed. An uncertain result stops subsequent changes and requires reconciliation before any resubmission.

Dirty-page rate, automatic downtime extension, block I/O errors, guest boot IDs, and service continuity are not acceptance checks. Use service-specific monitoring and procedures when these are required.

## Health and conservative decisions

No fixed node, guest, OSD, or PG count is assumed. Ceph checking is optional; when enabled, it requires `HEALTH_OK` by default. Explicitly permitting noout alone does not permit other warnings, muted checks, or abnormal OSD/PG states. Missing migration-eligibility fields are treated as an unknown format rather than accepted for compatibility with unverified versions.

API values are normalized using shared integer, boolean, and resource-row validation. Ambiguous values are rejected. Command failure and unhealthy state remain visible in reports or errors. An unavailable check cannot silently become permission to change state.

Backup freshness uses existing complete archives rather than successful task history. Error scope follows proven archive ownership, and incomplete collection remains visible even when a fresh backup is known. The detailed rules and upstream evidence are in [apis.md](apis.md#backup-freshness).

## SSH transport

The tool uses existing OpenSSH configuration and PVE CLI privileges rather than distributing keys or introducing REST tokens. Both the local SSH client and, for two-hop connections, the client on the intermediate host require OpenSSH 8.7 or later.

With `--ssh-via`, the final PVE command and inner SSH command are each quoted with `shlex.join`. Both hops require strict host-key verification and public-key authentication. Sudo applies only to the final command. The intermediate host's authentication key stays there. `--ssh-via-known-hosts` overrides only the outer hop's known-hosts file; `--ssh-no-config` disables configuration loading for both hops. Read-only commands, synchronous changes, and optional boot-ID checks share these connection settings.

Independent sessions and the policy of leaving children alive on wait expiry also apply to two-hop SSH. The journal records that stopping a wait cannot establish whether a remote task continues or stops.

## noout release authority

An existing noout flag is never acquired as this tool's property. Release requires proof that this tool successfully added it, matching cluster/FSID/flags, and an unused ownership journal. Acquisition requires healthy state; release preserves health failures as warnings to allow recovery. Journal integrity, before/after flag transitions, successful submission evidence, and the one-use release claim are part of the authority to release and must all hold.

The PVE API cannot reveal whether another operator cleared and reset the same flag. Local ownership evidence therefore requires operational exclusion of concurrent flag changes; it does not create a cluster-wide lock. See [apis.md](apis.md#ceph-noout-ownership) for the file and endpoint checks.

## Placement restoration

Schema-4 restoration plans record source and target per move. Known ineligible guests are skipped with reasons; malformed or unknown responses and identity failures block planning. Refresh keeps the move set fixed, revalidates those guests and separation subjects, and checks current free RAM. Unrelated runtime changes do not automatically invalidate a plan or add a previously skipped guest.

Execution shares the migration machinery. Results distinguish completion of planned moves, partial restoration of the entire baseline, and evacuation of a source. Stopped guests are neither moved nor started, LXC migration is unsupported, and automatic rearrangement through temporary nodes is outside scope.

## Scope boundaries

Ceph upgrades, daemon restarts, OSD resharding, MDS failover, CephX key migration or revocation, kernel removal, GRUB editing, and VM machine-type changes require version- and environment-specific recovery procedures and are outside scope.

HTTP, DNS, TCP, and database probes require service-specific success criteria. Combine this tool with external monitoring. Host state capture is also distinct from a configuration backup with a defined storage location and restoration procedure.

There is no cluster-wide maintenance lock, HA scheduler control, automatic load balancing, task cancel/resume, or rollback. Coordinate maintenance windows to avoid competing operators and automation.

## Modules

| Module | Responsibility |
| --- | --- |
| `core.py` | Argument-array execution, direct and two-hop SSH, read-only pvesh JSON, synchronous changes, and exclusive mode-0600 output creation |
| `readonly.py` | Inventory, health, host state, APT simulation, and comparisons |
| `migration.py` | Planning, revalidation, sequential migration, task verification, and journals |
| `backup.py` | Freshness of existing complete backup archives |
| `guest_snapshot.py` | Guest snapshot plans, creation, and prefix-limited cleanup |
| `operations.py` | Bounded reads, target validation, shared synchronous tasks, and result checks |
| `wait_node.py`, `noout.py` | Node recovery observation and noout ownership evidence |
| `restore.py` | Online migration plans restoring saved placement across multiple routes |
| `__main__.py`, `bin/pve-maint` | CLI entry points |

Shared helpers cover plan headers, API normalization, wait settings, task-result polling, journal failure handling, and CLI plan execution. Operation-specific safety checks remain explicit, especially where a journal authorizes a change.
