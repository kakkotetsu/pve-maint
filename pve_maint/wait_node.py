"""Bounded, read-only cluster readiness observation after a node reboot."""
import math
import time
import uuid

from .core import Client, MaintError, node_name, now, require
from .migration import Journal, cluster_identity
from .operations import DeadlineReader
from .readonly import health


def wait(client, node, journal_path, timeout=600, poll_interval=5, ceph=False,
         ceph_node=None, allow_ceph_noout=False, previous_boot_id=None, node_ssh=None):
    node_name(node)
    require(math.isfinite(timeout) and timeout > 0 and math.isfinite(poll_interval)
            and poll_interval > 0, 'Wait timeout and poll interval must be finite and positive')
    require(ceph or not (ceph_node or allow_ceph_noout), 'Ceph options require --ceph')
    require(bool(previous_boot_id) == bool(node_ssh), '--previous-boot-id and --node-ssh must be used together')
    if previous_boot_id:
        try:
            previous_boot_id = str(uuid.UUID(previous_boot_id))
        except (ValueError, TypeError, AttributeError) as error:
            raise MaintError('Invalid previous boot ID') from error
    deadline = time.monotonic() + timeout
    reader = DeadlineReader(client, deadline)
    probe = Client(ssh=node_ssh, sudo=getattr(client, 'sudo', False),
                   timeout=getattr(client, 'timeout', 120),
                   ssh_via=getattr(client, 'ssh_via', None),
                   ssh_via_known_hosts=getattr(client, 'ssh_via_known_hosts', None),
                   ssh_no_config=getattr(client, 'ssh_no_config', False)) if node_ssh else None
    if probe:
        probe.read_deadline = deadline
    with Journal(journal_path) as journal:
        journal.write('start', node=node, previous_boot_id=previous_boot_id, ceph=ceph,
                      ceph_node=ceph_node, allow_ceph_noout=allow_ceph_noout, timeout=timeout)
        identity = None
        samples, last = 0, None
        while time.monotonic() < deadline:
            sample = {'at': now(), 'node': node, 'ready': False}
            try:
                status = reader.get('/cluster/status')
                require(isinstance(status, list), 'Unsupported cluster status')
                require(any(row.get('type') == 'node' and row.get('name') == node for row in status),
                        'Requested node is not a cluster member')
                observed = cluster_identity(status)
                if identity is None:
                    identity = observed
                require(observed == identity, 'Cluster identity changed while waiting')
                selected = next(row for row in status if row.get('type') == 'node' and row.get('name') == node)
                sample['online'] = selected.get('online') in (1, True, '1')
                sample['health'] = health(reader, ceph=ceph, ceph_node=ceph_node, allow_ceph_noout=allow_ceph_noout)
                boot_ok = not previous_boot_id
                if probe and sample['online']:
                    hostname = probe.run(['hostname', '-s'])
                    require(hostname.returncode == 0 and hostname.stdout.strip() == node,
                            'Boot-ID SSH host identity does not match requested PVE node')
                    boot = probe.run(['cat', '/proc/sys/kernel/random/boot_id'])
                    require(boot.returncode == 0, 'Cannot read node boot ID')
                    sample['boot_id'] = str(uuid.UUID(boot.stdout.strip()))
                    boot_ok = sample['boot_id'] != previous_boot_id
                    sample['boot_changed'] = boot_ok
                sample['ready'] = bool(sample['online'] and sample['health']['healthy'] and boot_ok
                                       and time.monotonic() <= deadline)
            except (MaintError, OSError, ValueError, TypeError, KeyError) as error:
                sample['error'] = str(error)
            samples += 1
            last = sample
            journal.write('observation', **sample)
            if sample['ready']:
                result = {'schema': 1, 'healthy': True, 'ready': True, 'node': node,
                          'sample_count': samples, 'last': last}
                journal.write('complete', result=result)
                return result
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_interval, remaining))
        result = {'schema': 1, 'healthy': False, 'ready': False, 'timed_out': True,
                  'node': node, 'sample_count': samples, 'last': last}
        journal.write('complete', result=result)
        return result
