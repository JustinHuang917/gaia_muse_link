import json
import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from muse_link.catalog import Catalog
from muse_link.store import Store
from muse_link import workflows


class CLITests(unittest.TestCase):
    def test_network_check_does_not_load_node_configuration(self):
        from muse_link.__main__ import main
        result = {'reachable': True, 'enrollment_status': 400, 'proxy_enabled': True, 'websocket_verified': False}
        out = io.StringIO()
        with patch.object(sys, 'argv', ['muse_link', '--env-file', '/missing/private/.env',
                                       'network-check', '--server', 'https://channel.invalid']), \
                patch('muse_link.setup.check_network', return_value=result) as check, \
                patch('muse_link.config.Config.load') as load, contextlib.redirect_stdout(out):
            main()
        check.assert_called_once_with('https://channel.invalid')
        load.assert_not_called()
        self.assertEqual(json.loads(out.getvalue()), result)

    def test_claim_render_submit_retry_and_wrong_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = root / '.env'
            env.write_text('TOOL_EXECUTOR_WS_URL=ws://localhost/tool-executors/ws\n'
                           'TOOL_EXECUTOR_HTTP_URL=http://localhost\nTOOL_EXECUTOR_TENANT_ID=tenant\n'
                           'TOOL_EXECUTOR_ID=node\nTOOL_EXECUTOR_KIND=muse\nTOOL_EXECUTOR_TOKEN=synthetic\n'
                           'TOOL_EXECUTOR_STATE_DIR=state\nTOOL_EXECUTOR_ENABLED_TOOLS=document_create\n')
            store = Store(root / 'state')
            store.bind('tenant', 'node', 'muse')
            store.connection(True)
            catalog = Catalog(('document_create',))
            task = {'job_id': 'job', 'assignment_id': 'assignment', 'connection_epoch': 1,
                    'tool_name': 'document_create', 'arguments': {'instruction': 'write', 'format': 'json', 'filename': 'report.json'},
                    'capability_digest': catalog.digest, 'contract_revision': 1, 'input_files': []}
            definition = catalog.check(task)
            store.add(task, definition)
            job = store.snapshot()['jobs']['job']
            directory = store.root / 'jobs' / 'job'
            store.prepared('job', workflows.prepare(job, [], definition, directory))
            def run(*args):
                return subprocess.run([sys.executable, '-m', 'muse_link', '--env-file', str(env), *args],
                                      capture_output=True, text=True, timeout=10)
            claim = run('claim')
            self.assertEqual(claim.returncode, 0, claim.stderr)
            claim_file = root / 'claim.json'
            claim_file.write_text(claim.stdout)
            self.assertEqual(run('heartbeat', '--claim-file', str(claim_file)).returncode, 0)
            result_file = root / 'result.json'
            result_file.write_text(json.dumps({'structured_content': {'summary': 'done', 'format': 'json', 'content': '{"v":1.5}'}}))
            wrong = root / 'wrong.json'
            wrong.write_text('{"job":"job","claim":"wrong"}')
            rejected = run('complete', '--claim-file', str(wrong), '--result-file', str(result_file))
            self.assertNotEqual(rejected.returncode, 0)
            self.assertFalse((directory / 'output' / 'report.json').exists())
            for _ in range(2):
                completed = run('complete', '--claim-file', str(claim_file), '--result-file', str(result_file))
                self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(store.snapshot()['jobs']['job']['status'], 'ready')
            self.assertEqual((directory / 'output' / 'report.json').read_text(), '{"v":1.5}')
            result_file.write_text(json.dumps({'structured_content': {'summary': 'changed', 'format': 'json', 'content': '{}'}}))
            self.assertNotEqual(run('complete', '--claim-file', str(claim_file), '--result-file', str(result_file)).returncode, 0)
