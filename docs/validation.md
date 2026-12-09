# Validation and deployment checks

Read-only commands have been verified against a 3-node PVE 9.x cluster with Ceph. State-changing operations have not been verified on a real cluster. Local tests use simulated APIs, fake SSH commands, and local subprocesses; they do not establish real authentication, host-key enforcement, storage behavior, or remote task behavior after a connection failure.

Use an isolated cluster and recoverable test guests to validate changes before relying on them for maintenance. The read-only results below do not validate migration, snapshot creation or deletion, guest shutdown/start, or noout acquisition/release.

## Local verification

Run the test suite from the checkout with Python 3.10 or newer:

```sh
python3 -m unittest discover -s tests -v
```

The suite makes no external connections and runs no PVE commands. Simulated API responses test planning and safety checks. Local Python child processes and fake SSH commands exercise process, logging, quoting, and signal boundaries, including:

- Logs followed by JSON UPIDs, pvesh proxy wrappers, and nested JSON wrapping; rejection of unknown output or a UPID for the wrong guest, node, or task type.
- CLI failure and connection-loss-like exit codes; stopping subsequent changes after failure, timeout, or uncertainty.
- Synchronous operations longer than read deadlines, continued child execution and logging after wait expiry, and SIGINT isolation from the caller's process group.
- Changed or incomplete plans, HA, locks, pending settings, unknown runtime state, local resources, RAM estimates, and separation constraints.
- Classification of running, finished, console, and unknown tasks; explicit noout-only permission while rejecting other warnings, muted checks, maintenance flags, and OSD/PG faults.
- Exact hold allowlists, state/full comparisons, and the distinction between changed observations and collection failures.
- Exclusive output/log creation, saved failure results, and rejection of existing output paths before an API change can be sent.
- API digit-string normalization while rejecting booleans, fractions, signs, and whitespace as integers.
- Backup freshness boundaries, incomplete PBS candidates, verification errors, archive ownership scope, shared-storage deduplication, incomplete collection, and selection.
- Guest snapshot modes, QEMU/LXC differences, vmstate limits, protected names, fixed cleanup cutoffs, configuration changes, and no start or next operation after failure.
- noout acquisition/release, pre-existing flags, incomplete ownership evidence, changed flags/FSID/identity, file permissions, symlinks, locking, and one-use release claims. Health faults remain warnings on an otherwise authorized release.
- Restoration across multiple source/target pairs, known ineligibility versus malformed responses, aggregate RAM, separation order, impossible cycles, fixed moves during refresh, partial results, and baseline-wide `not_restored` reporting.
- Two-hop SSH argument preservation for reads and synchronous create/delete/set, invalid CLI option combinations, inherited boot-check settings, and continued local child logging after timeout or Ctrl-C. OpenSSH configuration parsing has also been checked without connecting.

Fake SSH and local child-process tests cannot reproduce real SSH authentication, host-key failure, network loss, pvesh execution, or remote task lifetimes.

## Read-only cluster verification

| Area | Verified behavior and limits |
| --- | --- |
| Inventory | Guest and node enumeration succeeded. Observed VM IDs, maximum RAM, and template fields were JSON integers. |
| Health and Ceph | Quorum, online nodes, enabled storage, and healthy OSD/PG checks succeeded. Ceph counts were JSON integers. Active-task lists were empty, so busy-state classification was not exercised. |
| Host state | Host snapshots collected version, boot ID, capacity, network, package audit/hold, and failed-unit information. State comparison reported no state changes; changing capacity and Ceph statistics remained observations. |
| Package plans | APT simulation and candidate-policy collection succeeded, including the no-removal result. Index updates, candidate suitability, and installation were not validated. |
| Migration eligibility and planning | Direct-to-source and proxied migrate GET responses supplied `running`, `allowed_nodes`, `local_disks`, and `local_resources`. Insufficient target RAM produced a non-executable plan without relaxing policy. No migration was performed. |
| Ceph flags | The name/value array with integer values was parsed, and a noout acquisition plan was generated with noout absent. No flags were changed and no ownership journal was validated against a real change. |
| Guest snapshot planning | QEMU/LXC snapshot lists and feature queries succeeded, and a QEMU creation plan was generated. `hasFeature` and existing `snaptime` values were JSON integers. Creation, deletion, shutdown, and start remain unverified. |
| Backup enumeration | Storage/content enumeration succeeded, but returned no archives, producing a missing-backup result. Real archive `volid`, `ctime`, `format`, and `size` types remain unverified. This says nothing about backups outside the queried storage. |
| PBS | PBS storage was unavailable for verification. PBS-specific responses, manifest completion behavior, and large enumerations remain unverified. |
| Task history | A small sample of finished tasks exposed `status: OK` and integer start/end times. Running, console, and failed task responses remain unverified. No task was started for this check. |
| Placement restoration | A baseline already matching current placement yielded no moves and no blockers. Multi-route restoration and comparison after actual migrations remain unverified. |
| Two-hop SSH | The tool's `--ssh-via`, `--ssh-via-known-hosts`, `--ssh-no-config`, and `--sudo` path successfully ran health and host-state reads with strict verification on both hops and configuration loading disabled. Configuration-enabled connections, host-key/authentication failures, actual boot-ID verification through `--node-ssh`, and changes or interrupted connections remain unverified. |

These observations establish compatibility only for the responses encountered. They are not certification of every supported command, PVE release, storage backend, or connection mode.

## Required checks in an isolated environment

| Area | Checks before operational use |
| --- | --- |
| Versions and migration output | Record PVE/qemu-server versions. Confirm required migrate GET fields and actual synchronous output, UPID, and exit codes both directly on the source and through pvesh proxying. |
| Successful migration | Use a small test VM to confirm task success, placement, target QMP/running state, and correspondence between journal and logs. Check CPU, network, and storage compatibility. |
| Long operations | Exercise a migration exceeding the default read timeout and confirm it can complete. Use a short task wait timeout and Ctrl-C to verify that later changes stop; reconcile actual CLI and task state. |
| Connection failures | Disconnect a test-only SSH connection and examine whether the remote operation continues or stops. Verify no resubmission, and establish a recovery procedure for both outcomes, including caller termination and either hop failing. |
| Task competition | Confirm console sessions do not block planning, while backup or other conflicting change tasks do. |
| Ceph | Confirm reads from the selected Ceph node, noout-only permission, and rejection of other warnings, muted checks, or OSD/PG faults using real responses. Change maintenance flags only in an isolated cluster. |
| Host/package reports | Confirm intended hold policy, state/full comparisons, APT `Inst`/`Remv` parsing, output permissions, and saved results. |
| Backup storage | Verify real vzdump/PBS archive fields across relevant versions; in-progress and completed archives; older complete backups mixed with incomplete PBS candidates; moved guests' backups on former nodes; namespace/permission limits; partial collection failures; and large listings with appropriate read timeouts. Restore tests remain a separate requirement. |
| Guest snapshots | Verify backend feature support, name limits, memory-snapshot capacity and pause behavior, actual UPIDs, delayed state propagation, shutdown refusal/failure, and recovery. Use recoverable QEMU/LXC guests for creation and cleanup tests. |
| Node recovery | Verify that the management path survives recovery, actual hostname and boot UUID checks, deadlines, and Ceph recovery with the intended noout policy. A production reboot is not needed merely to test the feature. |
| noout | Verify GET and single-flag PUT formats, global flag propagation, disconnection during a change, successful ownership evidence, release during a health fault, and manual recovery. Confirm operational exclusion of concurrent flag changes. |
| Placement restoration | Exercise multiple routes, mixed running/stopped QEMU and LXC guests, unrelated guest starts/stops, RAM reduction and separation changes, and partial completion. Compare actual placement with the entire baseline, including unselected guests, and distinguish restoration from evacuation. |
| SSH | Confirm OpenSSH 8.7+ on both clients, configuration enabled/disabled, the outer override and inner normal known-hosts files, rejection of unknown/changed keys and failed authentication, and reachability of both management and optional node SSH destinations through the same intermediate host. Do not disable key verification to bypass a failure. |

After a timeout or interruption, reconcile timestamps, guest ID, source, UPID, logs, and current placement. A PID alone is insufficient evidence to terminate or resend work. Include remaining local processes and guest recovery/cleanup in the test procedure.

Record the original Ceph flags before noout tests. Do not copy or edit an ownership journal to retry release; independently verify current state when the result is uncertain. Snapshot cleanup tests must use disposable or recoverable test snapshots.
