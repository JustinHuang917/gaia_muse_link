import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from muse_link.config import Config
from muse_link.contracts import canonical
from muse_link.catalog import Catalog
from muse_link.files import Files
from muse_link.store import Store


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.store = Store(self.root)
        self.store.connection(True)
        self.task = {'job_id': 'job-1', 'assignment_id': 'assignment-1', 'connection_epoch': 1,
                     'tool_name': 'assistant_run', 'arguments': {'prompt': 'hello'},
                     'capability_digest': Catalog(('assistant_run',)).digest, 'contract_revision': 1, 'input_files': []}

    def queued(self):
        self.store.add(self.task, Catalog(('assistant_run',)).tools['assistant_run'])
        self.store.prepared('job-1', {})

    def test_queue_is_bound_to_one_authorized_node(self):
        self.store.bind('tenant', 'node-1', 'muse')
        self.store.bind('tenant', 'node-1', 'muse')
        with self.assertRaises(ValueError):
            self.store.bind('tenant', 'node-2', 'grok')

    def test_deduplication_across_connection_epochs(self):
        self.queued()
        self.assertFalse(self.store.add({**self.task, 'connection_epoch': 2}, Catalog(('assistant_run',)).tools['assistant_run']))
        with self.assertRaises(ValueError):
            self.store.add({**self.task, 'arguments': {'prompt': 'changed'}}, Catalog(('assistant_run',)).tools['assistant_run'])
        self.assertIsNotNone(self.store.claim())
        self.assertIsNone(self.store.claim())

    def test_worker_expiry_and_operator_resolution(self):
        self.queued()
        claim = self.store.claim()
        self.store.update('job-1', expires=time.time() - 1)
        with self.assertRaises(ValueError):
            self.store.submit('job-1', claim['claim'], {'text': 'late'})
        self.assertIsNone(self.store.claim())
        self.store.resolve('job-1')
        self.assertEqual(self.store.snapshot()['jobs']['job-1']['result']['status'], 'failed')

    def test_immutable_result_and_restart_outbox(self):
        self.queued()
        claim = self.store.claim()
        result = {'status': 'completed', 'text': 'answer', 'attachments': []}
        self.store.submit('job-1', claim['claim'], result)
        self.store.submit('job-1', claim['claim'], result)
        with self.assertRaises(ValueError):
            self.store.submit('job-1', claim['claim'], {**result, 'text': 'different'})
        self.store.update('job-1', status='result_ready', digest='digest')
        self.store.recover()
        self.assertEqual(self.store.snapshot()['jobs']['job-1']['status'], 'result_ready')
        self.assertIsNone(self.store.claim())

    def test_restart_running_is_uncertain(self):
        self.queued()
        self.store.claim()
        self.store.recover()
        self.assertEqual(self.store.snapshot()['jobs']['job-1']['status'], 'uncertain')

    def test_corruption_and_legacy_state_fail_closed(self):
        (self.root / 'queue.json').write_text('broken')
        with self.assertRaises(json.JSONDecodeError):
            self.store.snapshot()
        (self.root / 'queue.json').write_text('{"jobs": {}}')
        with self.assertRaises(ValueError):
            self.store.snapshot()

    def test_config_keeps_token_private(self):
        env = self.root / '.env'
        env.write_text('TOOL_EXECUTOR_WS_URL=ws://localhost/tool-executors/ws\nTOOL_EXECUTOR_HTTP_URL=http://localhost\n'
                       'TOOL_EXECUTOR_TENANT_ID=test\nTOOL_EXECUTOR_ID=node-1\nTOOL_EXECUTOR_KIND=muse\nTOOL_EXECUTOR_TOKEN=private-token-value\n')
        cfg = Config.load(env)
        self.assertNotIn(cfg.token, repr(cfg))
        self.assertEqual(cfg.state, self.root / 'state-tool-executor')

    def test_output_path_escape_rejected_before_network(self):
        output = self.root / 'output'
        output.mkdir()
        outside = self.root / 'outside'
        outside.write_text('private')
        (output / 'link').symlink_to(outside)
        cfg = Config('ws://localhost', 'http://localhost', 'tenant', 'muse', 'synthetic-token')
        job = {'id': 'job-1', 'result': {'attachments': [str(output / 'link')]}}
        with self.assertRaises(ValueError):
            Files(cfg).upload(job, output)

    def test_jcs_numbers_and_unicode(self):
        self.assertEqual(canonical({'n': 1.0, 'z': -0.0, 'text': '中文'}),
                         '{"n":1,"text":"中文","z":0}'.encode())


if __name__ == '__main__':
    unittest.main()
