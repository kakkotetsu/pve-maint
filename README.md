# pve-maint

Explicit, sequential maintenance tools for Proxmox VE clusters. Collect reports,
check backup freshness, plan guest snapshots, evacuate running VMs, wait for node
recovery, manage a maintenance-owned Ceph `noout` flag, and plan placement restoration.
Hosts, guest IDs, routes, and target versions are supplied by the operator.

Read-only commands have been verified against a three-node PVE 9.x cluster with
Ceph. **State-changing operations have not been validated on a real cluster.**
Validate them with disposable guests in an isolated test environment before use.
See [validation coverage](docs/validation.md).

## Safety model

- Generate and inspect a read-only plan first. Mutating commands revalidate by
  default; submission requires both `--execute` and a new `--journal` file.
- Plans expire after one hour and bind cluster identity, selected guests,
  configuration fingerprints, and relevant policies. Generate a fresh plan after
  relevant changes. Use a new output filename each time.
- Process guests sequentially. Check CLI completion, task outcome, placement,
  runtime state, and applicable health gates before continuing.
- Stop on failure, unknown responses, or deadlines. Never automatically retry a
  submission, cancel a task, resume a plan, restart a failed guest, or roll back.
- Reports, plans, journals, and CLI logs are created exclusively with mode `0600`;
  existing files are not overwritten. Protect their parent directories too.
- There is no cluster-wide maintenance lock. Arrange exclusive maintenance and
  keep the management connection independent of the guests being moved.

**Stopping the local wait does not cancel a remote operation.** Mutation runners
use a separate process session and do not kill their CLI/SSH child on timeout or
forward terminal Ctrl-C to it. The child and PVE task may still be running.
SSH loss, pipe failure, or controller shutdown can also stop remote work; the
outcome is uncertain. With nested SSH, whether the downstream SSH/pvesh continues
or stops is even less certain. Journals record this in `halted` entries.

Inspect journal timestamps, guest/source, logs, UPID when available, PVE task
history, and current placement before taking further action. A `submit_intent`
without `task_identified` means submission and UPID are not confirmed. PIDs can be
reused: do not kill or retry solely on the basis of a recorded PID. After resolving
the outcome, use a new plan and journal for any remaining work.

## Requirements

- Python 3.10 or newer on the machine running this tool; no runtime Python dependencies.
- Linux/POSIX execution environment. Process and ownership safeguards use POSIX
  sessions, file permissions, `O_NOFOLLOW`, and `flock`; host probes use Linux paths.
- OpenSSH client 8.7 or newer for SSH operation, including direct SSH. Nested SSH
  also requires this client version on the gateway. This is a client requirement,
  not a minimum version for the PVE SSH server.
- `pvesh` and suitable PVE administration privileges on the final PVE host.
  Use `--sudo` for noninteractive `sudo -n`; configure authorization separately.
- Established SSH authentication and verified host keys. Both remote login shells
  must support POSIX quoting when using a gateway.

Unknown or incompatible API fields stop the affected operation. Compatibility
with every PVE, storage backend, and Ceph release is not implied. Check the
[API assumptions](docs/apis.md) and the upgrade procedure for your target version.

## Install and run

Clone or download the repository, then run directly from its root:

```sh
./bin/pve-maint --help
mkdir -p -m 700 reports plans
./bin/pve-maint --ssh pve-control --sudo inventory --output reports/inventory.json
./bin/pve-maint --ssh pve-control --sudo health --ceph
```

Alternatively, install the console command in a virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
pve-maint --help
```

Installation uses setuptools as a build dependency. The installed application
uses only the Python standard library. All examples below use the checkout entry
point; the installed `pve-maint` command accepts the same arguments. Local root
execution on a PVE host is also supported by omitting `--ssh` and `--sudo`.

Global options, including `--ssh`, `--ssh-via`, `--ssh-via-known-hosts`,
`--ssh-no-config`, `--sudo`, and the read `--timeout`, precede the subcommand.
SSH destinations are distinct from PVE node names: `--source`, `--target`, and
`--node` use cluster node names from the API.

## Commands

| Command | Purpose | Changes PVE state? |
| --- | --- | --- |
| `inventory` | Cluster members, guest placement/state, HA resources | No |
| `health` | Quorum, nodes, active tasks, enabled storage, optional Ceph | No |
| `snapshot` | Inventory, health, and connection-host OS observations | No |
| `compare` | Compare saved inventory/snapshot reports locally | No connection |
| `package-plan` | Connection-host APT simulation, audit, holds, repository policy | No |
| `backup-check` | Freshness of existing completed backup archives | No |
| `guest-snapshot plan/list` | Plan guest disk snapshots or cleanup; list snapshots | No |
| `guest-snapshot create/cleanup` | Revalidate a plan; create/delete only with explicit execution | With `--execute` |
| `wait-node` | Observe readiness and optionally a changed boot ID | No |
| `noout plan` | Plan acquisition/release of a maintenance-owned flag | No |
| `noout apply` | Revalidate a plan; change `noout` only with explicit execution | With `--execute` |
| `migrate-plan` | Plan evacuation to one explicit destination | No |
| `restore-plan` | Plan online moves back to a saved baseline | No |
| `migrate` | Revalidate an evacuation/restore plan; move only with explicit execution | With `--execute` |

Use `./bin/pve-maint COMMAND --help` for argument details. Names and guest IDs in
examples and tests are synthetic. IPv4 examples use documentation address space.

## SSH connections

Direct SSH uses the execution machine's SSH configuration and authentication:

```sshconfig
Host pve-control
    HostName pve-c.example.net
    User operator
    IdentityFile ~/.ssh/pve_ed25519
```

```sh
./bin/pve-maint --ssh pve-control --sudo health --ceph
```

Existing SSH-config routes, including `ProxyJump`, can be used when the local
client can authenticate to the final host. If the PVE authentication key is on the
gateway, use nested SSH instead:

```sh
./bin/pve-maint --ssh operator@pve-a.example.net \
  --ssh-via operator@gateway.example.net \
  --ssh-via-known-hosts "$HOME/.ssh/gateway_known_hosts" \
  --ssh-no-config --sudo health --ceph
```

| Option | Behavior |
| --- | --- |
| `--ssh-via DESTINATION` | Run the second SSH client on the gateway; requires `--ssh` |
| `--ssh-via-known-hosts PATH` | Local gateway known_hosts file; requires `--ssh-via`; otherwise use normal host-key files |
| `--ssh-no-config` | Use `-F /dev/null` on both hops; also available for direct SSH; requires `--ssh` |

The execution machine resolves and authenticates to `--ssh-via`. The gateway
resolves and authenticates to `--ssh` and uses its own normal known_hosts for PVE.
`--sudo` applies only to the final PVE command. No tool installation or key copying
is required on the gateway or PVE host; reports stay on the execution machine.

Both hops require public-key authentication, strict host-key verification,
noninteractive operation, and a 10-second connection timeout. Agent, port, X11,
and tunnel forwarding, host-key updates, and connection multiplexing are disabled.
Unknown host keys are never automatically accepted. Commands are quoted separately
for each remote shell. Non-POSIX login shells are unverified.

Without `--ssh-no-config`, each hop uses its own SSH configuration. With it,
configured aliases, identity files, ports, and proxy routes are not loaded; supply
reachable destinations and authentication available to each client. The gateway
known_hosts path is expanded locally to an absolute path; spaces, quotes, and `%`
are supported, but control characters and `${` are rejected to avoid OpenSSH
configuration interpolation.

## Maintenance reports and package checks

```sh
./bin/pve-maint --ssh pve-control --sudo snapshot --ceph --output reports/before.json
# Perform separately planned and authorized maintenance, then use the same host:
./bin/pve-maint --ssh pve-control --sudo snapshot --ceph --output reports/after.json
./bin/pve-maint compare reports/before.json reports/after.json --output reports/diff.json
./bin/pve-maint --ssh pve-control --sudo package-plan --output reports/packages.json
```

`snapshot` records versions, boot ID, package audit/holds, failed units, filesystem
bytes/inodes, addresses, and routes. It is an observation report, **not a backup**.
Host commands in `snapshot` and `package-plan` cover the connection host only;
repeat with another `--ssh` destination for each host. Cluster API data is obtained
through that host.

The default `compare --mode state` separates changes in placement/state, maximum
RAM, membership, health, versions, boot ID, audit/holds, and failed units from
volatile `observations` such as capacity, network output, tasks, and Ceph details.
Collection errors remain significant. Use `--mode full` to treat raw observation
changes as differences. An unchanged unhealthy report can still set
`operator_review_required: true`; do not accept maintenance using only the exit code.

`package-plan` runs `apt-get --simulate dist-upgrade`, package audit, holds, and
`apt-cache policy`. It does not refresh indexes, change repositories, or install
packages. Removals, unexpected holds, audit findings, or command failures make
`healthy` false. Review `Inst`/`Remv` lines, repository policy, index freshness,
and kernel retention separately. Bare `apt-cache policy` is not a per-package
candidate-version list. Intentional holds can be acknowledged with repeatable
`--allow-hold PACKAGE` on `snapshot` or `package-plan`; matching is exact, with no
wildcards. This never sets or clears holds.

## Evacuate running VMs

```sh
./bin/pve-maint --ssh pve-control --sudo migrate-plan \
  --source pve-a --target pve-b --reserve-gib 16 --ceph \
  --output plans/evacuate.json
./bin/pve-maint --ssh pve-control --sudo migrate --plan plans/evacuate.json
# After reviewing the plan and validation result:
./bin/pve-maint --ssh pve-control --sudo migrate --plan plans/evacuate.json \
  --execute --journal reports/evacuate.jsonl
```

Only plans with no `blockers` and `executable: true` can run. Current evacuation
plans use schema 2. Use fresh plans instead of legacy schema 1 plans.

| Selection option | Meaning |
| --- | --- |
| `--exclude 102` | Explicitly leave this source guest behind |
| `--last 101` | Process this selected running VM last; accepts an ordered CSV list |
| `--separate 100,101` | Keep these guests on distinct nodes throughout; repeatable |
| `--reserve-gib 16` | Destination free-RAM reserve beyond incoming maximum RAM; default 8 GiB |
| `--ceph-node pve-c` | Read Ceph through a particular online node; requires `--ceph` |
| `--allow-ceph-noout` | Accept only the exact noout-only warning; requires `--ceph` |

Exclusions must exist on the source. `--last` must select running, nonexcluded
source guests. Separation also applies to stopped guests and intermediate moves.
The default order is ascending VM ID. For multiple evacuation destinations,
plan and execute separate selections, generating a fresh plan each time.

Online evacuation supports running QEMU guests on shared storage within one
cluster. Running CTs, HA-managed guests, locks, pending changes, local resources,
disallowed destinations, and paused guests block it. Stopped guests/templates
are not moved. Missing or unsupported migration fields (`running`, `allowed_nodes`,
`local_disks`, `local_resources`) stop planning; permission is never inferred from
`not_allowed_nodes` keys.

Preflight requires quorum, all nodes online, enabled storage active, and no
conflicting active tasks. Completed tasks and known `RUNNING` console tasks are
recorded but ignored. Unknown tasks, insufficient task data, or a full 1,000-row
list block planning. With `--ceph`, require `HEALTH_OK`, all OSDs up/in, and all PGs
active+clean; ordinary scrub/deep-scrub is allowed. The optional noout exception
accepts only `OSDMAP_FLAGS` with the exact noout-only summary, no mutes, and no other
maintenance flags or health faults. Acquisition errors are not silently skipped.

RAM checks use destination `memory.free` and incoming maximum guest RAM, without
crediting memory released on another node. Review QEMU overhead, hugepages, CPU
compatibility, networks, and storage/network mappings separately. Each guest is
revalidated immediately before submission. Inspect `skipped` and exclusions:
`drained: true` means no running guests remain on the source; it does not establish
that a host is safe to reboot or that HA/Ceph services have been evacuated.

CLI logs are stored beside the journal with `.vm-<ID>.stdout.log` and
`.vm-<ID>.stderr.log` suffixes. The global read `--timeout` defaults to 120 seconds;
mutation `--task-timeout` defaults to 3,600 seconds per operation and includes CLI
startup/wait time. A migration expected to take ten minutes fits the default task
timeout. `--poll-interval` defaults to 3 seconds for mutation task polling.

## Backup freshness

```sh
./bin/pve-maint --ssh pve-control --sudo --timeout 600 backup-check \
  --max-age-hours 24 --output reports/backups.json
```

Use `--vmid 100,101` to select guests or `--exclude 102` to exclude them. Templates
are included. The tool inspects existing completed vzdump/PBS archives, not task
history for backups that may have been deleted. Shared archives are deduplicated.
PBS snapshots with manifest size 1 are skipped with a warning; a previous complete
backup may still prove freshness. Explicit verification failures and malformed,
inconsistent, or future-dated archives are errors.

Archive errors with established ownership affect that guest; unknown/mismatched
ownership or inaccessible storage keeps a broader uncertainty scope. A local
store may retain backups of guests that have since migrated elsewhere. A known
fresh backup can be reported while `latest_complete: false`; unresolved collection
errors still make overall `healthy` false. Missing, stale, or unprovable freshness
fails the check. Empty selections can be successful no-ops. This does not verify
checksums, run PBS verification, or prove restorability. See [API evidence](docs/apis.md).

## Guest snapshots

The host observation command `snapshot` is separate from guest disk snapshots:

```sh
./bin/pve-maint --ssh pve-control --sudo guest-snapshot list --vmid 100,101
./bin/pve-maint --ssh pve-control --sudo guest-snapshot plan \
  --vmid 100,101 --prefix maint --mode online --output plans/guest-snapshots.json
./bin/pve-maint --ssh pve-control --sudo guest-snapshot create \
  --plan plans/guest-snapshots.json --execute --journal reports/guest-snapshots.jsonl
```

Plans check feature support, HA ownership, locks/pending configuration, placement,
runtime, and snapshot names. Templates and HA-managed guests are unsupported and
block these plans. Names combine a 1–16 character letter-led alphanumeric/underscore/hyphen
prefix and a UTC timestamp with microseconds (up to 39 characters total).

`--mode online` does not shut guests down; stopped guests stay stopped.
`--mode stopped` gracefully shuts down originally running guests with
`forceStop=0`, confirms stopped state, snapshots, rechecks configuration/locks,
starts them, and confirms running state. **A failure may leave a guest stopped.**
There is no automatic recovery start, forced stop, or rollback. Initially stopped
guests are never started. Optional `--vmstate` saves RAM only for running QEMU in
online mode; review extra capacity and the temporary pause it can cause.

```sh
./bin/pve-maint --ssh pve-control --sudo guest-snapshot plan \
  --action cleanup --vmid 100,101 --prefix maint --older-than-hours 168 \
  --output plans/guest-cleanup.json
./bin/pve-maint --ssh pve-control --sudo guest-snapshot cleanup \
  --plan plans/guest-cleanup.json --execute --journal reports/guest-cleanup.jsonl
```

Cleanup only selects the exact tool-generated naming format for that prefix,
checks the fixed cutoff and saved configuration, and protects `current` and other
names/prefixes. Omitting `--execute` on create/cleanup only revalidates the plan.
Snapshots are not backups; retention consumes space/I/O and can prevent local
disk migration.

## Wait for node readiness

```sh
./bin/pve-maint --ssh pve-control --sudo wait-node --node pve-a \
  --timeout 600 --ceph --journal reports/recovery.jsonl --output reports/recovery.json
```

This only observes online status and cluster/storage/optional Ceph readiness;
it never reboots. The subcommand `--timeout` is the overall wait deadline, separate
from the global per-read timeout. Reads and sleeps are bounded by remaining time.

To verify a changed boot, add both `--previous-boot-id` and `--node-ssh`:

```sh
./bin/pve-maint --ssh operator@pve-control.example.net \
  --ssh-via operator@gateway.example.net --ssh-no-config --sudo \
  wait-node --node pve-a --node-ssh operator@pve-a.example.net \
  --previous-boot-id 11111111-1111-4111-8111-111111111111 \
  --journal reports/recovery-boot.jsonl --ceph
```

The boot probe inherits all gateway options, verifies `hostname -s` equals the
requested PVE node, and checks the boot UUID changed. It does not connect to guests
or infer a boot ID from the PVE status API.

## Ceph noout ownership

```sh
./bin/pve-maint --ssh pve-control --sudo noout plan --action acquire \
  --ceph-node pve-c --output plans/noout-acquire.json
./bin/pve-maint --ssh pve-control --sudo noout apply \
  --plan plans/noout-acquire.json --execute --journal reports/noout-acquire.jsonl
# When ending maintenance or releasing noout to permit recovery:
./bin/pve-maint --ssh pve-control --sudo noout plan --action release \
  --ceph-node pve-c --owner-journal reports/noout-acquire.jsonl \
  --output plans/noout-release.json
./bin/pve-maint --ssh pve-control --sudo noout apply \
  --plan plans/noout-release.json --execute --journal reports/noout-release.jsonl
```

An existing `noout` produces an `owned: false` no-op and is never cleared by this
tool. Only a successfully completed acquisition journal proves ownership. Release
requires matching cluster identity, Ceph fsid, and all recorded public flags.
The original journal must be a regular `0600` file, securely opened without
following symlinks. A local lock and fsynced `release_claim` consume it once before
submission. Failure or uncertainty does not permit automatic reuse; do not copy,
edit, or move the evidence to bypass this protection.

Acquisition blocks on unhealthy preflight. Release records health problems as
warnings so recovery is not prevented, but identity, flags, ownership, and claim
checks remain mandatory. Only the `noout` flag is changed. Ceph's global flag API
has no ownership/CAS operation: an external unset/re-set cannot be detected, and
local evidence does not replace exclusive cluster maintenance.

If the tool cannot release the flag, compare fsid, current flags, original
ownership records, and other operators' maintenance. Only after independently
deciding to release your own flag, use the manual Ceph administration command
`ceph osd unset noout`, then inspect flags and recovery. Releasing can trigger
recovery/rebalancing I/O. Retire the original ownership journal afterward.

## Restore placement

```sh
./bin/pve-maint --ssh pve-control --sudo restore-plan \
  --baseline reports/before.json --reserve-gib 16 --ceph --output plans/restore.json
./bin/pve-maint --ssh pve-control --sudo migrate --plan plans/restore.json
# After review:
./bin/pve-maint --ssh pve-control --sudo migrate --plan plans/restore.json \
  --execute --journal reports/restore.jsonl
```

Schema 4 restoration plans compare a complete inventory/snapshot baseline with
current placement and record per-move source/target routes. Regenerate legacy
schema 3 plans. Already placed guests stay in place. `--vmid`, `--exclude`, and
`--separate` restrict the scope.

Known ineligible guests (stopped, CT, HA, template, known locks/pending/local
resources) are recorded in `skipped`. Missing guests, identity/type/name mismatch,
malformed or unknown API responses, capacity, or separation failures block the
plan. Refresh freezes the original moves, rechecks their configuration/routes,
separation identities/locations, and target free RAM. Unrelated starts/stops/new
guests do not invalidate it; formerly skipped guests are never added automatically.
Incoming maximum RAM is summed without credit for outgoing RAM. No temporary-node
routes, stopped-guest moves, guest startup, or snapshot rollback are added.

A completed move list does not prove full restoration. Inspect `partial`,
`skipped`, `excluded`, and `not_restored`, which covers the entire baseline,
including unselected guests. Restoration results do not use evacuation's
`drained` semantics.

## Exit codes and output

| Code | Meaning |
| --- | --- |
| `0` | Successful collection/check/execution, or no differences in compare |
| `1` | Unhealthy result, plan blockers, readiness timeout, or comparison differences |
| `2` | Arguments, connection, I/O, validation, or execution error |
| `130` | Interrupted by Ctrl-C |

JSON reports are also printed to stdout. Output paths are reserved before remote
work; collection failures retain failure evidence, and reports may be incomplete.
Protect logs/reports: they can contain hostnames, networks, guest information, and
command output. `reports/`, `plans/`, journals, logs, caches, local configuration,
and build artifacts are ignored by Git. Files saved elsewhere may need additional
ignore rules. Inspect the staged diff before publishing.

## Scope and limitations

The tool does not perform package installation, repository editing, host reboots,
Ceph upgrades/daemon maintenance, kernel/bootloader work, configuration/data backups,
or application health probes. Plan those using current official procedures and
site-specific runbooks. Verify guest service continuity externally. Successful
backup/snapshot checks do not replace a restore test. See [design](docs/design.md)
and [validation](docs/validation.md) for guarantees and gaps.

## Development

```sh
python3 -m unittest discover -s tests -q
python3 -m compileall -q pve_maint tests bin/pve-maint
```

Tests use synthetic API fixtures and local child processes. Fake SSH exercises
nested shells and interruption; an OpenSSH `-G` test parses configuration without
connecting. No test connects to PVE, an SSH server, or an external service.
See [contributing](CONTRIBUTING.md).

## License

[MIT](LICENSE).
