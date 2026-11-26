import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from muse_link.config import Config
from muse_link.contracts import ToolError
from muse_link.setup import pair, enable_tools, doctor, server_url
from muse_link.store import Store

TOKEN = 'a' * 64
CODE = 'ABCD-EFGH-JKLM-NPQR'


class Response:
    status_code = 200
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def iter_content(self, _):
        yield json.dumps({'tenant_id': 'tenant', 'executor_id': 'node', 'kind': 'muse',
                          'name': 'Research', 'token': TOKEN, 'credential_expires_at': int(time.time()) + 3600}).encode()


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = Path(self.tmp.name) / '.env'

    def enroll(self, **kwargs):
        with patch('requests.Session.post', return_value=Response()) as post:
            result = pair(self.env, 'https://channel.example/prefix', 'tenant', 'node', CODE, **kwargs)
            self.assertFalse(post.call_args.kwargs['allow_redirects'])
            return result

    def test_pair_writes_private_config_and_never_returns_token(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = self.enroll()
        cfg = Config.load(self.env)
        self.assertEqual(cfg.token, TOKEN)
        self.assertEqual(cfg.ws_url, 'wss://channel.example/prefix/tool-executors/ws')
        self.assertEqual(cfg.tools, ())
        self.assertEqual(os.stat(self.env).st_mode & 0o777, 0o600)
        self.assertNotIn(TOKEN, out.getvalue() + json.dumps(result))
        self.assertEqual(doctor(cfg)['stage'], 'TOOLS_DISABLED')

    def test_doctor_distinguishes_ready_approval_and_disconnect(self):
        self.enroll()
        enable_tools(self.env, ['assistant_run'])
        cfg = Config.load(self.env)
        store = Store(cfg.state)
        self.assertEqual(doctor(cfg)['stage'], 'DISCONNECTED')
        store.connection(True)
        self.assertEqual(doctor(cfg)['stage'], 'WAITING_ADMIN_APPROVAL')
        from muse_link.catalog import Catalog
        store.catalog(Catalog(cfg.tools).digest, 1, True)
        self.assertTrue(doctor(cfg)['ready'])

    def test_overwrite_and_running_connector_fail_before_consuming_code(self):
        self.enroll()
        with patch('requests.Session.post') as post, self.assertRaises(ToolError):
            pair(self.env, 'https://channel.example/prefix', 'tenant', 'node', CODE)
        post.assert_not_called()
        cfg = Config.load(self.env)
        with Store(cfg.state).driver(), patch('requests.Session.post') as post, self.assertRaises(ToolError):
            pair(self.env, cfg.http_url, 'tenant', 'node', CODE, replace=True)
        post.assert_not_called()

    def test_rotation_preserves_local_tools_and_other_env_fields(self):
        self.enroll()
        enable_tools(self.env, ['document_create'])
        with self.env.open('a') as f:
            f.write('\nUNRELATED_VALUE=private-local-value\n')
        self.enroll(replace=True)
        cfg = Config.load(self.env)
        self.assertEqual(cfg.tools, ('document_create',))
        self.assertIn('UNRELATED_VALUE=private-local-value', self.env.read_text())
        self.assertFalse(doctor(cfg)['connected'])

    def test_rejects_redirect_mismatched_identity_and_uncertain_transport(self):
        for status in (302, 403, 429):
            response = Response(); response.status_code = status
            with patch('requests.Session.post', return_value=response), self.assertRaises(ToolError):
                pair(self.env, 'https://channel.example', 'tenant', 'node', CODE)
            self.assertFalse(self.env.exists())
        with patch('requests.Session.post', side_effect=RuntimeError('must-not-render-secret')):
            with self.assertRaises(ToolError) as caught:
                pair(self.env, 'https://channel.example', 'tenant', 'node', CODE)
            self.assertNotIn('must-not-render-secret', str(caught.exception))
        with patch('requests.Session.post', return_value=Response()), self.assertRaises(ToolError):
            pair(self.env, 'https://channel.example', 'tenant', 'other-node', CODE)
        self.assertFalse(self.env.exists())

    def test_no_external_cleartext_or_credentials_in_urls(self):
        for value in ('http://public.example', 'https://user:secret@channel.example',
                      'https://channel.example?token=secret', 'file:///tmp/config', 'https://channel.example/../other'):
            with self.subTest(value=value), self.assertRaises(ToolError):
                server_url(value)
        self.assertEqual(server_url('http://127.0.0.1:1234/'), 'http://127.0.0.1:1234')

    def test_symlink_or_changed_node_rejected_before_network(self):
        other = self.env.parent / 'private'
        other.write_text('private')
        self.env.symlink_to(other)
        with patch('requests.Session.post') as post, self.assertRaises(ToolError):
            pair(self.env, 'https://channel.example', 'tenant', 'node', CODE)
        post.assert_not_called()
        self.assertEqual(other.read_text(), 'private')

    def test_service_unit_is_credential_free_and_quotes_paths(self):
        from muse_link.service import unit
        with patch('muse_link.service.sys.executable', '/opt/venv/bin/python'):
            text = unit('/tmp/install path%name/.env')
        self.assertIn('"/tmp/install path%%name/.env"', text)
        self.assertIn('UMask=0077', text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn('TOOL_EXECUTOR_TOKEN', text)
