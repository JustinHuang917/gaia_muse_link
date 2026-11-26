"""Durable local executor state. No database or legacy agent state conversion."""
import contextlib
import fcntl
import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path


def atomic(path, value):
    path = Path(path)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class Store:
    def __init__(self, root, lease=600):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lease = lease

    @contextlib.contextmanager
    def transaction(self):
        with (self.root / 'queue.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.root / 'queue.json'
            state = json.loads(path.read_text()) if path.exists() else {'version': 4, 'jobs': {}, 'online': False}
            if state.get('version') != 4:
                raise ValueError('incompatible state; choose an executor state directory')
            for job in state['jobs'].values():
                if job['status'] == 'running' and job['expires'] < time.time():
                    job['status'] = 'uncertain'
            yield state
            atomic(path, state)

    def bind(self, tenant, executor, kind):
        identity = {'tenant': tenant, 'executor': executor, 'kind': kind}
        with self.transaction() as state:
            if state.get('identity') != identity:
                if state.get('identity') or state['jobs']:
                    raise ValueError('state directory belongs to another node or unknown identity')
                state['identity'] = identity

    @contextlib.contextmanager
    def driver(self):
        with (self.root / 'driver.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def connection(self, online):
        with self.transaction() as state:
            state.update(online=online, updated=time.time())

    def catalog(self, digest, revision, approved):
        with self.transaction() as state:
            state['catalog'] = {'digest': digest, 'revision': revision, 'approved': approved}

    def add(self, task, definition):
        key = task['job_id']
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', key) or task.get('tool_name') != definition['name']:
            raise ValueError('invalid assignment')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', task.get('assignment_id', '')) or not isinstance(task.get('arguments'), dict) or not isinstance(task.get('input_files'), list):
            raise ValueError('invalid assignment content')
        with self.transaction() as state:
            old = state['jobs'].get(key)
            if old:
                original = dict(old['task'])
                incoming = dict(task)
                original.pop('connection_epoch', None)
                incoming.pop('connection_epoch', None)
                if original != incoming or old['definition'] != definition:
                    raise ValueError('conflicting assignment')
                return False
            directory = self.root / 'jobs' / key
            directory.mkdir(parents=True, mode=0o700)
            (directory / 'input').mkdir(mode=0o700)
            (directory / 'output').mkdir(mode=0o700)
            state['jobs'][key] = {'id': key, 'task': task, 'definition': definition, 'status': 'preparing', 'created': time.time()}
        return True

    def prepared(self, key, payload):
        with self.transaction() as state:
            job = state['jobs'][key]
            if job['status'] != 'preparing':
                return
            atomic(self.root / 'jobs' / key / 'task.json', payload)
            job['status'] = 'queued'

    def claim(self):
        with self.transaction() as state:
            if not state['online'] or time.time() - state.get('updated', 0) > 90:
                return None
            if any(j['status'] in ('running', 'uncertain') for j in state['jobs'].values()):
                return None
            for key, job in state['jobs'].items():
                if job['status'] == 'queued':
                    token = secrets.token_hex(24)
                    job.update(status='running', claim=token, expires=time.time() + self.lease)
                    return {'job': key, 'claim': token, 'task_file': str(self.root / 'jobs' / key / 'task.json')}
        return None

    def owned(self, key, token):
        with self.transaction() as state:
            job = state['jobs'].get(key)
            if not job or not secrets.compare_digest(job.get('claim', ''), token) or job['status'] in ('uncertain', 'preparing', 'queued'):
                raise ValueError('invalid or expired claim')
            return json.loads(json.dumps(job))

    def submit(self, key, token, result=None):
        with self.transaction() as state:
            job = state['jobs'].get(key)
            if not job or not secrets.compare_digest(job.get('claim', ''), token):
                raise ValueError('invalid claim')
            if result is not None and job['status'] in ('ready', 'uploading', 'result_ready', 'delivered'):
                if job.get('result') == result:
                    return
                raise ValueError('conflicting result')
            if job['status'] != 'running':
                raise ValueError('claim expired or unavailable')
            if result is None:
                job['expires'] = time.time() + self.lease
            else:
                job.update(status='ready', result=result)

    def update(self, key, **values):
        with self.transaction() as state:
            state['jobs'][key].update(values)

    def snapshot(self):
        with self.transaction() as state:
            return json.loads(json.dumps(state))

    def recover(self):
        with self.transaction() as state:
            state['online'] = False
            for job in state['jobs'].values():
                if job['status'] == 'running':
                    job['status'] = 'uncertain'
                elif job['status'] == 'uploading':
                    job['status'] = 'ready'

    def resolve(self, key):
        with self.transaction() as state:
            job = state['jobs'][key]
            if job['status'] != 'uncertain':
                raise ValueError('only uncertain jobs can be resolved')
            job.update(status='ready', result={'status': 'failed', 'text': '', 'attachments': [],
                       'error': {'code': 'OPERATOR_RESOLVED', 'message': 'Operator stopped the uncertain task'}})
