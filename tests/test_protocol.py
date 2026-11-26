"""v2 fixture: does not assert the current Go v1 server supports v2."""
import asyncio
import hashlib
import json
import tempfile
import threading
import unittest
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from websockets.asyncio.server import serve
from websockets.asyncio.client import connect
from muse_link.config import Config
from muse_link.connector import Connector
from muse_link.contracts import digest
from muse_link.store import Store
from muse_link import workflows


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_files_and_recovery_after_lost_ack(self):
        content, uploads = b'Source fact: 42', []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if (self.path != '/api/tool-jobs/job-1/files/input-1' or
                    self.headers.get('Authorization') != 'Bearer synthetic' or
                    self.headers.get('X-Executor-Epoch') != '1'):
                    self.send_error(403)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(content)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers['Content-Length']))
                message = BytesParser(policy=default).parsebytes(
                    ('Content-Type: ' + self.headers['Content-Type'] + '\r\n\r\n').encode() + raw)
                parts = list(message.iter_parts())
                metadata = json.loads(parts[0].get_payload(decode=True))
                uploads.append(parts[1].get_payload(decode=True))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'file_id': 'output-1', **metadata}).encode())
        http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = Config('ws://127.0.0.1', f'http://127.0.0.1:{http.server_port}', 'tenant', 'node', 'synthetic',
                             Path(tmp), tools=('document_create',))
                store = Store(cfg.state)
                connector = Connector(cfg, store)
                assignment = {'job_id': 'job-1', 'assignment_id': 'assignment-1', 'tool_name': 'document_create',
                    'arguments': {'instruction': 'write', 'format': 'markdown', 'filename': 'report.md',
                                  'sources': [{'file_ref': 'input-1'}]},
                    'capability_digest': connector.catalog.digest, 'contract_revision': 7,
                    'input_files': [{'file_id': 'input-1', 'filename': 'source.txt', 'size': len(content),
                                     'sha256': hashlib.sha256(content).hexdigest()}]}
                connections = 0
                resumed = asyncio.Event()
                async def server(ws):
                    nonlocal connections
                    connections += 1
                    epoch = connections
                    async def send(frame_type, **fields):
                        await ws.send(json.dumps({'type': frame_type, 'connection_epoch': epoch, **fields}))
                    hello = json.loads(await ws.recv())
                    self.assertEqual(hello['version'], 2)
                    await send('welcome', version=2, tenant_id='tenant', executor_id='node', kind='muse')
                    publication = json.loads(await ws.recv())
                    self.assertEqual(digest({'tools': publication['tools']}), connector.catalog.digest)
                    await send('catalog.published', request_id=publication['request_id'], capability_digest=connector.catalog.digest,
                               snapshot_revision=7, approved_capability_digest=connector.catalog.digest if epoch == 2 else '')
                    resume = json.loads(await ws.recv())
                    if epoch == 2:
                        item = resume['jobs'][0]
                        self.assertEqual(item['contract_revision'], 7)
                        self.assertEqual(item['capability_digest'], connector.catalog.digest)
                        await send('session.resumed', request_id=resume['request_id'], items=[{'job_id': 'job-1',
                            'action': 'already_final', 'result_digest': item['result_digest']}])
                        resumed.set()
                        await ws.wait_closed()
                        return
                    await send('session.resumed', request_id=resume['request_id'], items=[])
                    await send('task.dispatch', **assignment)
                    self.assertEqual(json.loads(await ws.recv())['code'], 'CONTRACT_CHANGED')
                    await send('catalog.approved', capability_digest=connector.catalog.digest, snapshot_revision=7)
                    for _ in range(2):
                        await send('task.dispatch', **assignment)
                        self.assertEqual(json.loads(await ws.recv())['type'], 'task.accepted')
                    async for raw in ws:
                        frame = json.loads(raw)
                        if frame['type'] == 'task.result':
                            self.assertEqual(frame['result']['structured_content']['artifact'], {'file_ref': 'output-1'})
                            self.assertEqual(digest(frame['result']), frame['result_digest'])
                            await ws.close()  # Intentionally lose result_ack.
                            return
                async with serve(server, '127.0.0.1', 0, subprotocols=['gaia.tool-executor.v2']) as service:
                    url = f'ws://127.0.0.1:{service.sockets[0].getsockname()[1]}'
                    async with connect(url, subprotocols=['gaia.tool-executor.v2'], proxy=None) as ws:
                        runner = asyncio.create_task(connector.session(ws))
                        try:
                            async with asyncio.timeout(10):
                                while not (claim := store.claim()):
                                    if runner.done():
                                        runner.result()
                                    await asyncio.sleep(.02)
                                job = store.owned(claim['job'], claim['claim'])
                                task = json.loads(Path(claim['task_file']).read_text())
                                self.assertEqual(task['attachments'][0]['extracted']['text'], content.decode())
                                result = workflows.complete(job, {'structured_content': {'summary': 'done', 'format': 'markdown',
                                    'content': '# Report\n42\n'}}, job['definition'], store.root / 'jobs' / claim['job'])
                                store.submit(claim['job'], claim['claim'], result)
                                with self.assertRaises(ConnectionError):
                                    await runner
                        finally:
                            runner.cancel()
                            await asyncio.gather(runner, return_exceptions=True)
                    self.assertEqual(store.snapshot()['jobs']['job-1']['status'], 'result_ready')
                    async with connect(url, subprotocols=['gaia.tool-executor.v2'], proxy=None) as ws:
                        runner = asyncio.create_task(connector.session(ws))
                        try:
                            await asyncio.wait_for(resumed.wait(), 10)
                            async with asyncio.timeout(5):
                                while store.snapshot()['jobs']['job-1']['status'] != 'delivered':
                                    await asyncio.sleep(.02)
                        finally:
                            runner.cancel()
                            await asyncio.gather(runner, return_exceptions=True)
                    self.assertEqual(uploads, [b'# Report\n42\n'])
        finally:
            await asyncio.to_thread(http.shutdown)
            http.server_close()
            thread.join(timeout=2)

    async def test_result_ack_must_pin_the_original_contract(self):
        from unittest.mock import AsyncMock
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config('ws://127.0.0.1', 'http://127.0.0.1', 'tenant', 'node', 'synthetic',
                         Path(tmp), tools=('assistant_run',))
            store = Store(cfg.state)
            connector = Connector(cfg, store)
            task = {'job_id': 'job', 'assignment_id': 'assignment', 'connection_epoch': 1,
                    'tool_name': 'assistant_run', 'arguments': {'prompt': 'answer'},
                    'capability_digest': connector.catalog.digest, 'contract_revision': 7, 'input_files': []}
            store.add(task, connector.catalog.check(task))
            wire = {'status': 'completed', 'text': 'answer', 'files': [],
                    'structured_content': {'answer': 'answer', 'artifacts': [], 'limitations': []}}
            result_digest = digest(wire)
            store.update('job', status='result_ready', digest=result_digest, wire_result=wire)
            ack = {'accepted': True, 'result_digest': result_digest, 'assignment_id': 'assignment',
                   'capability_digest': connector.catalog.digest, 'contract_revision': 7}
            for change in ({'assignment_id': 'other'}, {'capability_digest': 'other'},
                           {'contract_revision': 8}, {'result_digest': 'other'}):
                connector.request = AsyncMock(return_value={**ack, **change})
                with self.subTest(change=change), self.assertRaises(ValueError):
                    await connector.output(store.snapshot()['jobs']['job'])
                self.assertEqual(store.snapshot()['jobs']['job']['status'], 'result_ready')
            connector.request = AsyncMock(return_value=ack)
            await connector.output(store.snapshot()['jobs']['job'])
            self.assertEqual(store.snapshot()['jobs']['job']['status'], 'delivered')
