"""Small shared guards for planned, sequential maintenance actions."""
import datetime
import math
import time

from .core import Client, node_name, require, resource_rows
from .migration import cluster_identity


def wait_settings(timeout, interval, minimum=0):
    require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0 and timeout >= minimum
            and type(interval) in (int, float) and math.isfinite(interval) and interval > 0, 'Invalid task wait settings')


class DeadlineReader:
    def __init__(self, client, deadline):
        self.client, self.deadline = client, deadline

    def get(self, path, **params):
        require(time.monotonic() < self.deadline, 'Read deadline expired; task may still run, inspect before retrying')
        previous = getattr(self.client, 'read_deadline', None)
        if isinstance(self.client, Client):
            self.client.read_deadline = min(previous, self.deadline) if previous is not None else self.deadline
        try:
            result = self.client.get(path, **params)
            require(time.monotonic() <= self.deadline, 'Read deadline expired; task may still run, inspect before retrying')
            return result
        finally:
            if isinstance(self.client, Client):
                self.client.read_deadline = previous


def select_guests(client, vmid):
    require(isinstance(vmid, (list, tuple)) and vmid and
            all(type(value) is int and value > 0 for value in vmid)
            and len(vmid) == len(set(vmid)), 'Select distinct positive guest IDs with --vmid')
    resources = resource_rows(client.get('/cluster/resources'))
    found = {}
    for row in resources:
        if row.get('type') in ('qemu', 'lxc') and row.get('vmid') in vmid:
            require(row['vmid'] not in found, 'Duplicate guest in resources')
            node_name(row.get('node'))
            found[row['vmid']] = row
    require(set(found) == set(vmid), 'Selected guest is missing from cluster resources')
    return [found[value] for value in vmid]


def plan_header(plan, kind, schema=1, unsupported='Unsupported maintenance plan'):
    require(isinstance(plan, dict) and plan.get('schema') == schema and plan.get('kind') == kind,
            unsupported)
    require(plan.get('executable') is True and plan.get('blockers') == [], 'Plan has blockers')
    created = datetime.datetime.fromisoformat(plan['created_at'])
    age = (datetime.datetime.now(datetime.timezone.utc) - created).total_seconds()
    require(0 <= age <= 3600, 'Plan expired; generate and review a fresh plan')


def check_plan(client, plan, kind, schema=1):
    plan_header(plan, kind, schema)
    require(cluster_identity(client.get('/cluster/status')) == plan.get('cluster_identity'), 'Cluster identity changed')


def task(client, journal, guest, operation, path, params, task_type,
         task_timeout=3600, poll_interval=3, method='create'):
    wait_settings(task_timeout, poll_interval)
    require(operation and all(c.isalnum() or c in '-_' for c in operation), 'Invalid operation name')
    node, vmid = node_name(guest['node']), guest['vmid']
    deadline = time.monotonic() + task_timeout
    prefix = journal.path + f'.guest-{vmid}-{operation}'
    journal.write('submit_intent', vmid=vmid, node=node, operation=operation, method=method,
                  path=path, params=params, stdout_log=prefix + '.stdout.log', stderr_log=prefix + '.stderr.log')
    result = client.task(method, path, params, node=node, vmid=vmid, task_type=task_type,
                         log_prefix=prefix, deadline=deadline,
                         on_started=lambda **fields: journal.write('cli_started', vmid=vmid, operation=operation, **fields))
    journal.write('task_identified', vmid=vmid, operation=operation, **result)
    return wait_task(client, journal, node, vmid, operation, result, deadline, poll_interval)


def wait_task(client, journal, node, vmid, operation, result, deadline, poll_interval):
    reader = DeadlineReader(client, deadline)
    while True:
        status = reader.get(f'/nodes/{node}/tasks/{result["upid"]}/status')
        if status.get('status') == 'stopped':
            journal.write('task_stopped', vmid=vmid, operation=operation, result=status)
            require(status.get('exitstatus') == 'OK', f'{operation} task failed for guest {vmid}')
            break
        require(status.get('status') == 'running', 'Unknown task state; inspect before retrying')
        remaining = deadline - time.monotonic()
        require(remaining > 0, 'Task wait timed out; task may still run, inspect before retrying')
        time.sleep(min(poll_interval, remaining))
    require(result['returncode'] == 0, f'{operation} CLI failed; inspect logs and task before retrying')
    return result
