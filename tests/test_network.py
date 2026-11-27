import asyncio
import json
import os
import select
import shutil
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import requests
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from muse_link.config import Config
from muse_link.contracts import ToolError
from muse_link.files import Files
from muse_link.network import ca_bundle, http_session, proxy_for, websocket_options
from muse_link.setup import check_network, pair


class NetworkPolicyTests(unittest.TestCase):
    def test_both_transports_share_proxy_bypass_and_ca_policy(self):
        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://proxy.invalid:8080',
                                     'NO_PROXY': 'localhost,127.0.0.1',
                                     'SSL_CERT_FILE': requests.certs.where()}, clear=True):
            for url in ('https://channel.invalid', 'wss://channel.invalid/tool-executors/ws'):
                self.assertEqual(proxy_for(url), 'http://proxy.invalid:8080')
            self.assertIsNone(proxy_for('https://localhost'))
            self.assertIsNone(proxy_for('wss://127.0.0.1/tool-executors/ws'))
            with http_session('https://channel.invalid') as session:
                self.assertEqual(session.proxies['https'], 'http://proxy.invalid:8080')
                self.assertEqual(session.verify, requests.certs.where())
                # Ambient netrc must never replace node authorization.
                with patch('requests.sessions.get_netrc_auth') as netrc:
                    prepared = session.prepare_request(requests.Request('GET', 'https://channel.invalid',
                                                                       headers={'Authorization': 'Bearer synthetic'}))
                netrc.assert_not_called()
                self.assertEqual(prepared.headers['Authorization'], 'Bearer synthetic')
            options = websocket_options('wss://channel.invalid/tool-executors/ws')
            self.assertEqual(options['proxy'], 'http://proxy.invalid:8080')
            self.assertEqual(options['ssl'].verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(options['ssl'].check_hostname)

    def test_all_proxy_lowercase_and_explicit_bypass(self):
        with patch.dict(os.environ, {'all_proxy': 'http://proxy.invalid:8080', 'no_proxy': '*'}, clear=True):
            self.assertIsNone(proxy_for('wss://channel.invalid'))
        with patch.dict(os.environ, {'all_proxy': 'http://proxy.invalid:8080', 'no_proxy': ''}, clear=True):
            self.assertEqual(proxy_for('wss://channel.invalid'), 'http://proxy.invalid:8080')
        with patch.dict(os.environ, {'https_proxy': 'https://proxy.invalid:8443', 'no_proxy': ''}, clear=True):
            options = websocket_options('wss://channel.invalid')
            self.assertEqual(options['proxy_ssl'].verify_mode, ssl.CERT_REQUIRED)

    def test_ca_precedence_and_missing_ca_fails_closed(self):
        with patch.dict(os.environ, {'REQUESTS_CA_BUNDLE': '/missing/trusted-ca.pem',
                                     'CURL_CA_BUNDLE': 'second', 'SSL_CERT_FILE': 'third'}, clear=True):
            self.assertEqual(ca_bundle(), '/missing/trusted-ca.pem')
            with self.assertRaises(OSError):
                websocket_options('wss://channel.invalid')
        with patch.dict(os.environ, {'CURL_CA_BUNDLE': 'second', 'SSL_CERT_FILE': 'third'}, clear=True):
            self.assertEqual(ca_bundle(), 'second')

    def test_network_check_is_credential_free_and_reports_no_websocket_proof(self):
        response = requests.Response()
        response.status_code = 400
        response._content_consumed = True
        with patch('requests.Session.get', return_value=response) as get:
            result = check_network('https://channel.invalid')
        self.assertTrue(result['reachable'])
        self.assertFalse(result['websocket_verified'])
        self.assertNotIn('headers', get.call_args.kwargs)
        self.assertNotIn('json', get.call_args.kwargs)
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        response.status_code = 404
        with patch('requests.Session.get', return_value=response), self.assertRaises(ToolError):
            check_network('https://channel.invalid')
        with patch('requests.Session.get', side_effect=RuntimeError('proxy-secret')), self.assertRaises(ToolError) as error:
            check_network('https://channel.invalid')
        self.assertNotIn('proxy-secret', str(error.exception))


@unittest.skipUnless(shutil.which('openssl'), 'TLS proxy fixture requires openssl')
class ProxyRoundTripTests(unittest.IsolatedAsyncioTestCase):
    async def test_pair_files_and_wss_through_connect_with_custom_ca(self):
        # Everything stays on loopback; channel.invalid must be resolved by the proxy.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cert, key = root / 'cert.pem', root / 'key.pem'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                            '-subj', '/CN=channel.invalid', '-addext', 'subjectAltName=DNS:channel.invalid',
                            '-keyout', str(key), '-out', str(cert)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            observed, tunnels = [], []

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def reply(self, status, body):
                    self.send_response(status)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    if self.path == '/api/tool-executors/enroll':
                        observed.append(('probe', self.headers.get('Authorization')))
                        self.reply(400, b'invalid enrollment request')
                    else:
                        observed.append(('file', self.headers.get('Authorization')))
                        self.reply(200, b'input file bytes')

                def do_POST(self):
                    body = self.rfile.read(int(self.headers['Content-Length']))
                    if self.path == '/api/tool-executors/enroll':
                        value = json.loads(body)
                        observed.append(('pair', value['executor_id']))
                        self.reply(200, json.dumps({'tenant_id': 'tenant', 'executor_id': 'node', 'kind': 'muse',
                                                   'token': 'a' * 64, 'credential_expires_at': int(time.time()) + 3600}).encode())
                    else:
                        observed.append(('upload', self.headers.get('Authorization'), body))
                        self.reply(200, b'{}')

            http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            http.socket = tls.wrap_socket(http.socket, server_side=True)
            http_thread = threading.Thread(target=http.serve_forever, daemon=True)
            http_thread.start()

            class Tunnel(socketserver.BaseRequestHandler):
                def handle(self):
                    self.request.settimeout(5)
                    header = bytearray()
                    while not header.endswith(b'\r\n\r\n') and len(header) < 8192:
                        chunk = self.request.recv(1)
                        if not chunk:
                            return
                        header.extend(chunk)
                    method, authority, _ = header.split(b'\r\n', 1)[0].decode().split(' ')
                    host, port = authority.rsplit(':', 1)
                    if method != 'CONNECT' or host != 'channel.invalid' or int(port) not in allowed_ports:
                        return
                    tunnels.append(int(port))
                    with socket.create_connection(('127.0.0.1', int(port)), timeout=5) as peer:
                        self.request.sendall(b'HTTP/1.1 200 Connection established\r\n\r\n')
                        sockets = [peer, self.request]
                        while True:
                            ready, _, _ = select.select(sockets, [], [], 5)
                            if not ready:
                                return
                            for source in ready:
                                chunk = source.recv(65536)
                                if not chunk:
                                    return
                                (peer if source is self.request else self.request).sendall(chunk)

            class Proxy(socketserver.ThreadingTCPServer):
                daemon_threads = True

                def handle_error(self, *args):
                    pass  # Expected TLS verification failures close the test tunnel.

            async def echo(ws):
                async for message in ws:
                    await ws.send(message)

            try:
                async with serve(echo, '127.0.0.1', 0, ssl=tls) as service:
                    ws_port = service.sockets[0].getsockname()[1]
                    allowed_ports = {http.server_port, ws_port}
                    with Proxy(('127.0.0.1', 0), Tunnel) as proxy:
                        proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
                        proxy_thread.start()
                        try:
                            environment = {'HTTPS_PROXY': f'http://127.0.0.1:{proxy.server_address[1]}',
                                           'NO_PROXY': '', 'SSL_CERT_FILE': str(cert)}
                            with patch.dict(os.environ, environment, clear=True):
                                server = f'https://channel.invalid:{http.server_port}'
                                self.assertTrue((await asyncio.to_thread(check_network, server))['reachable'])
                                await asyncio.to_thread(pair, root / '.env', server, 'tenant', 'node', 'ABCD-EFGH-JKLM-NPQR')
                                cfg = Config.load(root / '.env')
                                files = Files(cfg)
                                job = {'id': 'job', 'task': {'assignment_id': 'assignment'}}

                                def transfer():
                                    with files.request('GET', job, '/input') as response:
                                        self.assertEqual(response.content, b'input file bytes')
                                    with files.request('POST', job, data=b'output file bytes') as response:
                                        self.assertEqual(response.status_code, 200)

                                await asyncio.to_thread(transfer)
                                url = f'wss://channel.invalid:{ws_port}'
                                async with connect(url, **websocket_options(url)) as ws:
                                    await ws.send('proxy round trip')
                                    self.assertEqual(await ws.recv(), 'proxy round trip')
                                # Removing the fixture CA must reject its certificate.
                                with patch.dict(os.environ, {'SSL_CERT_FILE': requests.certs.where()}):
                                    with self.assertRaises(requests.exceptions.SSLError):
                                        await asyncio.to_thread(check_http, server)
                        finally:
                            await asyncio.to_thread(proxy.shutdown)
                            proxy_thread.join(timeout=2)
                    self.assertIn(ws_port, tunnels)
                    self.assertIn(http.server_port, tunnels)
                self.assertIn(('probe', None), observed)
                self.assertIn(('pair', 'node'), observed)
                self.assertIn(('file', 'Bearer ' + 'a' * 64), observed)
                self.assertIn(('upload', 'Bearer ' + 'a' * 64, b'output file bytes'), observed)
            finally:
                await asyncio.to_thread(http.shutdown)
                http.server_close()
                http_thread.join(timeout=2)


def check_http(server):
    with http_session(server) as session:
        with session.get(server + '/api/tool-executors/enroll', timeout=5):
            pass
