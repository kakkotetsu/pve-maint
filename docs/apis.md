# API assumptions and safety checks

The tool invokes PVE APIs through `pvesh` over SSH. Unexpected or malformed responses stop the operation; there is no automatic fallback to a command with weaker checks. See [design.md](design.md) for execution behavior and [validation.md](validation.md) for verification limits.

## API value types

API integers such as VM IDs, archive timestamps and sizes, Ceph counts, and snapshot timestamps accept JSON integers or ASCII digit strings. Booleans, floating-point values, signs, whitespace, and decimal notation are rejected as integers. API boolean fields are normalized separately. IDs inside saved plans and local process exit codes retain strict integer validation.

## Backup freshness

| API | Purpose |
| --- | --- |
| `GET /cluster/resources` | Enumerate QEMU/LXC guests, templates, and placement |
| `GET /nodes/{node}/storage?content=backup&enabled=1` | Enumerate enabled backup storage and its active state |
| `GET /nodes/{node}/storage/{storage}/content?content=backup` | Read existing archives: owner, format, `ctime`, volume ID, and size |

Task history cannot establish that an archive still exists. Freshness uses the content API's UNIX timestamp, rather than interpreting a local-time archive name as UTC. Missing or future timestamps are errors.

PBS lists snapshots even when reading their manifest fails. PVE represents a missing manifest size with the sentinel `1` (the Perl `// 1` fallback), so the tool requires `size > 1` as evidence of a completed archive. A size of 1 produces a warning and excludes that candidate, allowing an older complete backup to be evaluated. Zero or invalid sizes and failed verification states are errors. Vzdump renames its temporary output to the final archive name after success; normal content enumeration excludes temporary `.dat` files. These checks do not establish full data integrity or successful restoration.

Errors include `affected_vmids` and `scope_reason`. An archive error is limited to one guest only when its reported owner agrees with the ID in its volume ID. Unknown ownership or an owner mismatch affects every potentially covered guest. An inaccessible storage location may contain historical backups of migrated guests, so current placement cannot safely narrow that scope.

A known complete, fresh backup can establish freshness even when collection is incomplete. In that case, `latest_complete=false` distinguishes the newest observed archive from the actual newest archive. Any unresolved error still makes the overall result `healthy=false`.

Upstream references for these assumptions:

- [PVE content schema and integer conversion](https://github.com/proxmox/pve-storage/blob/3ac027fd9fcd8fdfe6bb3acb1e4b58e8cd1cfde8/src/PVE/API2/Storage/Content.pm#L117)
- [PBS timestamp and size conversion](https://github.com/proxmox/pve-storage/blob/3ac027fd9fcd8fdfe6bb3acb1e4b58e8cd1cfde8/src/PVE/Storage/PBSPlugin.pm#L769)
- [PBS snapshot and manifest handling](https://github.com/proxmox/proxmox-backup/blob/4940514b0f05d6cd6a5f711edfdd47c1fa41b537/src/api2/admin/datastore.rs#L510)
- [Vzdump archive finalization](https://github.com/proxmox/pve-manager/blob/e14bdc9a7d367b9e73dbec9456b4cd46f4f90753/PVE/VZDump.pm#L1191)
- [Enumeration of final backup names](https://github.com/proxmox/pve-storage/blob/3ac027fd9fcd8fdfe6bb3acb1e4b58e8cd1cfde8/src/PVE/Storage/Plugin.pm#L1932)

## Guest snapshots

`{base}` is `/nodes/{node}/qemu/{vmid}` for QEMU or `/nodes/{node}/lxc/{vmid}` for LXC.

| API | Purpose |
| --- | --- |
| `GET /cluster/status`, `/cluster/resources`, `/cluster/ha/resources` | Check quorum, placement, guest type and state, and HA management |
| `GET {base}/config`, `{base}/pending`, `{base}/status/current` | Check locks, snapshot state, pending changes, and runtime state |
| `GET {base}/feature?feature=snapshot` | Check creation support; deletion does not require this creation feature |
| `GET {base}/snapshot` | Check name collisions, cleanup candidates, and the result of changes |
| `GET {base}/snapshot/{name}/config` | Read `snaptime`, `vmstate`, locks, snapshot state, and the configuration hash before deletion |
| `POST {base}/status/shutdown` | Shut down only in stopped mode, with `forceStop=0` and a wait duration |
| `POST {base}/snapshot` | Supply `snapname` and, for QEMU only, `vmstate=0/1` |
| `POST {base}/status/start` | Restart only a previously running guest successfully shut down by this operation, after snapshot verification |
| `DELETE {base}/snapshot/{name}` | Delete only planned prefix/time candidates, with `force=0` |

POST and DELETE operations validate the synchronous CLI log and trailing UPID. Expected QEMU task types are `qmshutdown`, `qmsnapshot`, `qmstart`, and `qmdelsnapshot`; LXC equivalents are `vzshutdown`, `vzsnapshot`, `vzstart`, and `vzdelsnapshot`. Success from `GET /nodes/{node}/tasks/{upid}/status` is also required.

Configuration hashes exclude only `parent` and `digest`, which can change when snapshot chains change. All other configuration must match. Cleanup checks the timestamp format in the name, agreement between listed and saved `snaptime`, a fixed cutoff, and the saved configuration hash.

## Waiting for node recovery

The tool polls `GET /cluster/status` and the health APIs for resources, active tasks, enabled storage, and optional Ceph status within a deadline. Ceph requires every OSD up/in and every PG active+clean.

No exact boot ID is assumed to exist in the PVE API. Optional boot verification uses the explicitly supplied SSH destination to read `hostname -s` and `/proc/sys/kernel/random/boot_id`. The hostname must match the target node, and the UUID must differ from the previous boot ID.

## Ceph noout ownership

| API | Purpose |
| --- | --- |
| `GET /cluster/ceph/flags` | Enumerate toggleable flags as name/value rows; an explicit noout row is required |
| `GET /nodes/{ceph_node}/ceph/status` | Read Ceph FSID and health, checked alongside PVE cluster identity |
| `PUT /cluster/ceph/flags/noout` | Set `value=1` or clear `value=0`; this is synchronous and returns no UPID |

The tool never uses a bulk flags PUT. In addition to CLI exit code zero, it requires the resulting flags to match exactly the original flags plus noout on acquisition, or the recorded original flags on release. Task operations and this synchronous API share log handling and signal isolation, while UPID requirements follow the endpoint contract.

Only a successfully completed acquisition journal can authorize release. The journal must be a mode-0600 regular file, opened with `O_NOFOLLOW`. Under a file lock, the tool rereads it, checks its hash, and writes and fsyncs a `release_claim` before sending the change. A claimed journal cannot be reused. This consumes local evidence once; it does not provide distributed ownership or compare-and-swap semantics absent from the API.

Health failures block acquisition. Release records health failures as warnings so recovery can proceed, but still requires matching cluster identity, FSID, and flags, complete ownership evidence, and an unused claim. See the [README](../README.md) for manual recovery guidance.

The [upstream Ceph flags API](https://github.com/proxmox/pve-manager/blob/e14bdc9a7d367b9e73dbec9456b4cd46f4f90753/PVE/API2/Cluster/Ceph.pm) defines the endpoint. Missing endpoints or incompatible formats cause a stop, with no automatic fallback to another CLI.

## Placement restoration

Restoration compares a saved schema-1 inventory or host snapshot with current `GET /cluster/status` and `GET /cluster/resources` results. Only running QEMU guests needing a placement change use the migration config, pending, migrate, and current-status APIs. `GET /nodes/{target}/status` supplies free RAM for conservative per-target estimates.

Restoration plans use schema 4 with `kind=pve-placement-restore`. Each entry in `moves` has its own source and target; `skipped` records known ineligible guests and reasons. Schema-3 restoration plans must be regenerated. Execution uses the shared migration path for synchronous CLI output, task results, and RAM, separation, and configuration revalidation. Schema-2 evacuation plans remain supported.

Only known ineligibility becomes a skip. Unknown or malformed responses, communication failures, and identity mismatches block planning. Refresh preserves the planned moves and rechecks configuration, source/target, separation-subject identity and placement, and current free RAM. Unrelated guest starts, stops, and additions are observations; refresh never adds moves. Results compare the entire baseline, including unselected guests, with current placement in `not_restored`, distinguishing completed planned work from complete placement restoration.
