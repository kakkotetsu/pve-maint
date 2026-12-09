import argparse
import json
import math
import sys

from .core import Client, JsonOutput, MaintError
from . import backup, migration, readonly


def ids(value):
    try:
        result = [int(item) for item in value.split(',')]
        if not result or any(item <= 0 for item in result) or len(result) != len(set(result)):
            raise ValueError()
        return result
    except ValueError as error:
        raise argparse.ArgumentTypeError('Use distinct positive VM IDs separated by commas') from error


def parser():
    root = argparse.ArgumentParser(description='PVE maintenance via local pvesh or an SSH configuration alias.')
    root.add_argument('--ssh', help='SSH destination/alias; routing uses ~/.ssh/config')
    root.add_argument('--ssh-via', help='Run the second SSH client on this gateway, using its authentication')
    root.add_argument('--ssh-via-known-hosts', help='Local known_hosts file for the gateway only; requires --ssh-via')
    root.add_argument('--ssh-no-config', action='store_true', help='Ignore SSH config files on both hops (-F /dev/null)')
    root.add_argument('--sudo', action='store_true', help='Run PVE commands through sudo -n')
    root.add_argument('--timeout', type=float, default=120, help='Read command timeout seconds; migration uses --task-timeout')
    commands = root.add_subparsers(dest='command', required=True)
    sub = commands.add_parser('backup-check', help='Check completed vzdump/PBS backup freshness')
    sub.add_argument('--max-age-hours', type=float, required=True)
    sub.add_argument('--vmid', type=ids, default=[], help='Select VM/CT IDs, comma separated')
    sub.add_argument('--exclude', type=ids, default=[])
    sub.add_argument('--output')
    sub = commands.add_parser('wait-node', help='Record bounded, read-only node recovery observations')
    sub.add_argument('--node', required=True)
    sub.add_argument('--timeout', dest='wait_timeout', type=float, default=600)
    sub.add_argument('--poll-interval', type=float, default=5)
    sub.add_argument('--previous-boot-id')
    sub.add_argument('--node-ssh', help='Boot-ID SSH destination; inherits gateway options; hostname must match --node')
    sub.add_argument('--journal', required=True)
    sub.add_argument('--output')
    ceph_options(sub)
    group = commands.add_parser('noout', help='Plan explicit noout ownership acquisition or release')
    actions = group.add_subparsers(dest='noout_action', required=True)
    sub = actions.add_parser('plan')
    sub.add_argument('--action', choices=('acquire', 'release'), required=True)
    sub.add_argument('--ceph-node', required=True)
    sub.add_argument('--owner-journal')
    sub.add_argument('--output', required=True)
    sub = actions.add_parser('apply')
    sub.add_argument('--plan', required=True)
    execution_options(sub)
    group = commands.add_parser('guest-snapshot', help='Plan, create, list or clean up guest disk snapshots')
    actions = group.add_subparsers(dest='guest_action', required=True)
    sub = actions.add_parser('plan')
    sub.add_argument('--action', choices=('create', 'cleanup'), default='create')
    sub.add_argument('--vmid', type=ids, required=True)
    sub.add_argument('--prefix', required=True)
    sub.add_argument('--mode', choices=('online', 'stopped'), default='online')
    sub.add_argument('--vmstate', action='store_true', help='Explicitly save QEMU RAM; consumes capacity and may pause guests')
    sub.add_argument('--older-than-hours', type=float)
    sub.add_argument('--output', required=True)
    sub = actions.add_parser('list')
    sub.add_argument('--vmid', type=ids, required=True)
    sub.add_argument('--output')
    for action in ('create', 'cleanup'):
        sub = actions.add_parser(action)
        sub.add_argument('--plan', required=True)
        execution_options(sub)
    for name, description in [('inventory', 'Cluster membership, guest placement, HA inventory'),
                              ('health', 'Cluster quorum, nodes, tasks, storage, optional Ceph'),
                              ('snapshot', 'Cluster inventory and connection host pre/post state'),
                              ('package-plan', 'Connection host package upgrade simulation')]:
        sub = commands.add_parser(name, help=description)
        sub.add_argument('--output', help='Create a JSON report; refuses to overwrite')
        if name in ('health', 'snapshot'):
            ceph_options(sub)
        if name in ('snapshot', 'package-plan'):
            sub.add_argument('--allow-hold', action='append', default=[], metavar='PACKAGE',
                             help='Accept this exact held package name; repeatable')
    sub = commands.add_parser('compare', help='Compare two inventory/snapshot JSON files locally')
    sub.add_argument('before')
    sub.add_argument('after')
    sub.add_argument('--output')
    sub.add_argument('--mode', choices=('state', 'full'), default='state',
                     help='state separates volatile observations; full includes all differences')
    sub = commands.add_parser('migrate-plan', help='Plan running QEMU evacuation to one explicit target (read only)')
    sub.add_argument('--source', required=True, help='PVE node name, not an SSH alias')
    sub.add_argument('--target', required=True, help='PVE node name')
    sub.add_argument('--exclude', type=ids, default=[], help='VM IDs to leave on source, comma separated')
    sub.add_argument('--last', type=ids, default=[], help='VM IDs to migrate last, in specified order')
    sub.add_argument('--separate', action='append', type=ids, default=[], help='VM IDs that must occupy distinct nodes; repeatable')
    sub.add_argument('--reserve-gib', type=float, default=8, help='Target free RAM reserve after maximum VM RAM (default 8)')
    ceph_options(sub)
    sub.add_argument('--output', required=True, help='New JSON plan file')
    sub = commands.add_parser('restore-plan', help='Plan online migrations back to saved inventory placement')
    sub.add_argument('--baseline', required=True, help='Saved inventory/snapshot JSON')
    sub.add_argument('--vmid', type=ids, default=[])
    sub.add_argument('--exclude', type=ids, default=[])
    sub.add_argument('--reserve-gib', type=float, default=8)
    sub.add_argument('--separate', action='append', type=ids, default=[])
    ceph_options(sub)
    sub.add_argument('--output', required=True)
    sub = commands.add_parser('migrate', help='Revalidate a saved plan; only --execute submits migrations')
    sub.add_argument('--plan', required=True)
    execution_options(sub)
    return root


def ceph_options(sub):
    sub.add_argument('--ceph', action='store_true', help='Require Ceph health, OSDs up/in, PGs active+clean')
    sub.add_argument('--ceph-node', help='Online PVE node with Ceph tools/configuration; requires --ceph')
    sub.add_argument('--allow-ceph-noout', action='store_true', help='Accept only the noout health warning; requires --ceph')


def execution_options(sub):
    sub.add_argument('--execute', action='store_true')
    sub.add_argument('--journal', help='New private JSONL evidence file (required with --execute)')
    sub.add_argument('--task-timeout', type=float, default=3600, help='Wait limit per task; expiry does not cancel task')
    sub.add_argument('--poll-interval', type=float, default=3)


def read_json(path):
    with open(path) as stream:
        return json.load(stream)


def apply_plan(module, client, args, action=None):
    plan = read_json(args.plan)
    if action is not None and plan.get('action') != action:
        raise MaintError('Snapshot command does not match plan action')
    if args.execute:
        return module.execute(client, plan, args.journal, args.task_timeout, args.poll_interval)
    return {'dry_run': True, 'plan': module.refresh_plan(client, plan)}


def main(argv=None):
    argparser = parser()
    args = argparser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        argparser.error('--timeout must be finite and positive')
    if (args.ssh_via is not None or args.ssh_no_config) and not args.ssh:
        argparser.error('--ssh-via and --ssh-no-config require --ssh')
    if args.ssh_via_known_hosts is not None and not args.ssh_via:
        argparser.error('--ssh-via-known-hosts requires --ssh-via')
    if args.command != 'noout' and (getattr(args, 'ceph_node', None) or getattr(args, 'allow_ceph_noout', False)) and not args.ceph:
        argparser.error('--ceph-node and --allow-ceph-noout require --ceph')
    if getattr(args, 'execute', False) and not args.journal:
        argparser.error('--journal is required with --execute')
    code = 0
    try:
        with JsonOutput(getattr(args, 'output', None)) as output:
            client = Client(ssh=args.ssh, sudo=args.sudo, timeout=args.timeout,
                            ssh_via=args.ssh_via, ssh_via_known_hosts=args.ssh_via_known_hosts,
                            ssh_no_config=args.ssh_no_config)
            if args.command == 'restore-plan':
                from . import restore
                report = restore.make_plan(client, read_json(args.baseline), args.vmid, args.exclude,
                                           args.reserve_gib, args.separate, args.ceph, args.ceph_node, args.allow_ceph_noout)
                code = 0 if report['executable'] else 1
            elif args.command == 'noout':
                from . import noout
                if args.noout_action == 'plan':
                    report = noout.make_plan(client, args.action, args.ceph_node, args.owner_journal)
                    code = 0 if report['executable'] else 1
                else:
                    report = apply_plan(noout, client, args)
            elif args.command == 'wait-node':
                from . import wait_node
                report = wait_node.wait(client, args.node, args.journal, args.wait_timeout, args.poll_interval,
                                        args.ceph, args.ceph_node, args.allow_ceph_noout,
                                        args.previous_boot_id, args.node_ssh)
                code = 0 if report['healthy'] else 1
            elif args.command == 'guest-snapshot':
                from . import guest_snapshot
                if args.guest_action == 'plan':
                    report = guest_snapshot.make_plan(client, args.vmid, args.prefix, args.mode,
                                                      args.vmstate, args.action, args.older_than_hours)
                    code = 0 if report['executable'] else 1
                elif args.guest_action == 'list':
                    report = guest_snapshot.list_snapshots(client, args.vmid)
                    code = 0 if report['healthy'] else 1
                else:
                    report = apply_plan(guest_snapshot, client, args, args.guest_action)
            elif args.command == 'backup-check':
                report = backup.backup_freshness(client, args.max_age_hours, args.vmid, args.exclude)
                code = 0 if report['healthy'] else 1
            elif args.command == 'compare':
                report = readonly.compare(read_json(args.before), read_json(args.after), mode=args.mode)
                code = 1 if report['changed'] else 0
            elif args.command == 'migrate-plan':
                report = migration.make_plan(client, **{key: getattr(args, key) for key in
                                            ('source', 'target', 'exclude', 'last', 'separate', 'reserve_gib',
                                             'ceph', 'ceph_node', 'allow_ceph_noout')})
                code = 0 if report['executable'] else 1
            elif args.command == 'migrate':
                report = apply_plan(migration, client, args)
            else:
                function = getattr(readonly, args.command.replace('-', '_'))
                options = {}
                if hasattr(args, 'ceph'):
                    options.update(ceph=args.ceph, ceph_node=args.ceph_node, allow_ceph_noout=args.allow_ceph_noout)
                if hasattr(args, 'allow_hold'):
                    options['allow_hold'] = args.allow_hold
                report = function(client, **options)
                code = 0 if report.get('healthy', True) else 1
            output.write(report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return code
    except (MaintError, OSError, ValueError, KeyError, TypeError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print('Interrupted. A submitted PVE task may still run; inspect the journal and PVE tasks before retrying.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    sys.exit(main())
