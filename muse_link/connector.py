import asyncio
import hashlib
import json
import logging
import random
import uuid
from websockets.asyncio.client import connect
from .files import Files
from .network import websocket_options

from .contracts import canonical, ToolError, loads
from .catalog import Catalog
from . import workflows

log = logging.getLogger('muse-link')


class Connector:
    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store
        self.catalog = Catalog(cfg.tools)
        self.approved_revision = None
        self.store.bind(cfg.tenant, cfg.executor, cfg.kind)
        self.files = Files(cfg)
        self.epoch = 0
        self.pending = {}
        self.catalog_requests = set()
        self.background = {}
        self.ws = None

    async def request(self, kind, params):
        if kind == 'task.progress':
            await self.ws.send(json.dumps({'type': kind, **params}))
            return
        if kind in ('session.resume', 'catalog.publish'):
            request_id = uuid.uuid4().hex
            params = {**params, 'request_id': request_id, 'connection_epoch': self.epoch}
            key = ('catalog' if kind == 'catalog.publish' else 'resume', request_id)
        else:
            key = ('result', params['job_id'])
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        if kind == 'catalog.publish':
            self.catalog_requests.add(request_id)
        try:
            await self.ws.send(json.dumps({'type': kind, **params}))
            return await asyncio.wait_for(future, 30)
        finally:
            self.pending.pop(key, None)
            if kind == 'catalog.publish':
                self.catalog_requests.discard(request_id)

    def identity(self, job):
        return {'job_id': job['id'], 'assignment_id': job['task']['assignment_id'],
                'connection_epoch': self.epoch,
                'capability_digest': job['task']['capability_digest'],
                'contract_revision': job['task']['contract_revision']}

    async def prepare(self, key):
        job = self.store.snapshot()['jobs'][key]
        try:
            name = job['task']['tool_name']
            if Catalog((name,)).tools[name] != job['definition']:
                raise ToolError('CONTRACT_UNAVAILABLE', 'Pinned handler is unavailable')
            attachments = await asyncio.to_thread(self.files.download, job,
                                                  self.store.root / 'jobs' / key / 'input')
            payload = await asyncio.to_thread(workflows.prepare, job, attachments, job['definition'],
                                                  self.store.root / 'jobs' / key)
            self.store.prepared(key, payload)
        except Exception as exc:
            code = exc.code if isinstance(exc, ToolError) else 'INPUT_PREPARATION_FAILED'
            self.store.update(key, status='ready', result={'status': 'failed', 'text': '', 'attachments': [],
                              'error': {'code': code, 'message': 'Could not prepare input files'}})
            log.warning('input preparation failed job=%s', key)

    async def read(self):
        async for raw in self.ws:
            f = loads(raw)
            if f.get('connection_epoch') != self.epoch:
                raise ValueError('stale connection frame')
            kind = f.get('type')
            if kind in ('session.resumed', 'catalog.published', 'task.result_ack', 'error'):
                key = ('catalog' if f.get('request_id') in self.catalog_requests else 'resume', f.get('request_id')) if f.get('request_id') else ('result', f.get('job_id'))
                future = self.pending.get(key)
                if kind == 'error' and not future:
                    raise ValueError('executor protocol error')
                if future and not future.done():
                    if kind == 'error':
                        future.set_exception(ValueError('remote operation rejected'))
                    else:
                        future.set_result(f)
            elif kind == 'task.dispatch':
                task = {k: v for k, v in f.items() if k != 'type'}
                # Empty input_files is omitted by the Go JSON encoder.
                task.setdefault('input_files', [])
                try:
                    definition = self.catalog.check(task)
                    if task['contract_revision'] != self.approved_revision:
                        raise ToolError('CONTRACT_CHANGED', 'Task revision is not approved on this connection')
                    added = self.store.add(task, definition)
                    await self.ws.send(json.dumps({'type': 'task.accepted', **self.identity({'id': task['job_id'], 'task': task})}))
                    if added:
                        self.background[task['job_id']] = asyncio.create_task(self.prepare(task['job_id']))
                except ValueError as exc:
                    code = exc.code if isinstance(exc, ToolError) else 'INVALID_MESSAGE'
                    await self.ws.send(json.dumps({'type': 'error', 'connection_epoch': self.epoch,
                                                  'job_id': task.get('job_id'), 'code': code}))
            elif kind == 'catalog.approved':
                self.approved_revision = f.get('snapshot_revision') if f.get('capability_digest') == self.catalog.digest else None
                self.store.catalog(self.catalog.digest, self.approved_revision, self.approved_revision is not None)
            else:
                raise ValueError('unexpected executor frame')
        raise ConnectionError('connection closed')

    async def resume(self):
        jobs = [j for j in self.store.snapshot()['jobs'].values() if j['status'] != 'delivered']
        pages = [jobs[i:i + 100] for i in range(0, len(jobs), 100)] or [[]]
        for index, page in enumerate(pages):
            by_id = {j['id']: j for j in page}
            result = await self.request('session.resume', {'last': index == len(pages) - 1, 'jobs': [
                {'job_id': j['id'], 'assignment_id': j['task']['assignment_id'],
                 'capability_digest': j['task']['capability_digest'],
                 'contract_revision': j['task']['contract_revision'],
                 'status': j['status'], 'result_digest': j.get('digest', '')} for j in page]})
            for item in result['items']:
                job = by_id[item['job_id']]
                if item['action'] == 'already_final' and job.get('digest') == item.get('result_digest'):
                    self.store.update(job['id'], status='delivered')
                elif item['action'] != 'resume':
                    self.store.update(job['id'], status='uncertain')
                elif job['status'] == 'preparing':
                    self.background[job['id']] = asyncio.create_task(self.prepare(job['id']))
                elif job['status'] == 'uploading':
                    self.store.update(job['id'], status='ready')

    async def output(self, job):
        key = job['id']
        if job['status'] == 'ready':
            self.store.update(key, status='uploading')
            try:
                refs = await asyncio.to_thread(self.files.upload, job, self.store.root / 'jobs' / key / 'output')
                result = (workflows.materialize(job['result'], refs, job['definition'])
                          if job['result']['status'] == 'completed' else
                          {'status': 'failed', 'text': '', 'files': []})
                if job['result'].get('error'):
                    result['error'] = job['result']['error']
                digest = hashlib.sha256(canonical(result)).hexdigest()
                self.store.update(key, status='result_ready', wire_result=result, digest=digest)
            except Exception:
                self.store.update(key, status='uncertain')
                log.warning('output preparation failed job=%s', key)
                return
        job = self.store.snapshot()['jobs'][key]
        if job['status'] != 'result_ready':
            return
        ack = await self.request('task.result', {**self.identity(job), 'result': job['wire_result'],
                                           'result_digest': job['digest']})
        if (not ack.get('accepted') or ack.get('result_digest') != job['digest']
                or ack.get('assignment_id') != job['task']['assignment_id']
                or ack.get('capability_digest') != job['task']['capability_digest']
                or ack.get('contract_revision') != job['task']['contract_revision']):
            raise ValueError('result acknowledgement mismatch')
        self.store.update(key, status='delivered')

    async def work(self):
        phases = {}
        while True:
            self.background = {k: t for k, t in self.background.items() if not t.done()}
            for job in self.store.snapshot()['jobs'].values():
                if job['status'] in ('running', 'uncertain') and phases.get(job['id']) != job['status']:
                    revision = job.get('progress_revision', 0) + 1
                    self.store.update(job['id'], progress_revision=revision)
                    await self.request('task.progress', {**self.identity(job), 'phase': job['status'], 'progress_revision': revision})
                    phases[job['id']] = job['status']
                if job['status'] in ('ready', 'result_ready'):
                    await self.output(job)
            await asyncio.sleep(.5)

    async def heartbeat(self):
        while True:
            self.store.connection(True)
            await asyncio.sleep(20)

    async def session(self, ws):
        self.ws = ws
        self.approved_revision = None
        if ws.subprotocol != "gaia.tool-executor.v2":
            raise PermissionError("v2 subprotocol required")
        await ws.send(json.dumps({'type': 'hello', 'version': 2,
                                 'executor_id': self.cfg.executor, 'kind': self.cfg.kind}))
        ack = loads(await asyncio.wait_for(ws.recv(), 10))
        if ack.get('type') == 'error' and ack.get('code') == 'EXECUTOR_ALREADY_ONLINE':
            raise ConnectionError('executor still online')
        if ack.get('type') != 'welcome' or ack.get('version') != 2 or ack.get('tenant_id') != self.cfg.tenant or ack.get('executor_id') != self.cfg.executor or ack.get('kind') != self.cfg.kind:
            raise PermissionError('node identity mismatch')
        self.epoch = ack['connection_epoch']
        self.files.epoch = self.epoch
        reader = asyncio.create_task(self.read())
        worker = None
        heartbeat = None
        try:
            # If the reader exits during resume, fail pending RPC promptly.
            def read_done(task):
                for future in self.pending.values():
                    if not future.done():
                        future.set_exception(ConnectionError('connection lost'))
            reader.add_done_callback(read_done)
            published = await self.request('catalog.publish', {'tools': self.catalog.directory['tools']})
            if published.get('capability_digest') != self.catalog.digest:
                raise PermissionError('server catalog digest mismatch')
            self.approved_revision = (published.get('snapshot_revision')
                if published.get('approved_capability_digest') == self.catalog.digest else None)
            self.store.catalog(self.catalog.digest, self.approved_revision, self.approved_revision is not None)
            await self.resume()
            self.store.connection(True)
            log.info('executor registered and resumed')
            worker = asyncio.create_task(self.work())
            heartbeat = asyncio.create_task(self.heartbeat())
            done, _ = await asyncio.wait([reader, worker, heartbeat], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.store.connection(False)
            reader.cancel()
            if heartbeat:
                heartbeat.cancel()
            if worker:
                worker.cancel()
            await asyncio.gather(reader, *([worker] if worker else []), *([heartbeat] if heartbeat else []), return_exceptions=True)
            if self.background:
                await asyncio.gather(*self.background.values(), return_exceptions=True)
            self.pending.clear()
            self.background.clear()

    async def run(self):
        self.store.recover()
        delay = 1
        while True:
            try:
                async with connect(self.cfg.ws_url, additional_headers={"Authorization": "Bearer " + self.cfg.token},
                                   subprotocols=["gaia.tool-executor.v2"], open_timeout=10, close_timeout=3,
                                   ping_interval=20, ping_timeout=30, max_size=1 << 20,
                                   **websocket_options(self.cfg.ws_url)) as ws:
                    await self.session(ws)
            except PermissionError:
                log.error('executor identity validation failed; stopped')
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning('connection interrupted (%s); retrying', type(exc).__name__)
            await asyncio.sleep(delay + random.random())
            delay = min(delay * 2, 30)
