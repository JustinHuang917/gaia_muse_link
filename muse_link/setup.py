"""One-time enrollment and private configuration. Never render remote responses."""
import contextlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import dotenv_values, set_key
from .config import Config
from .catalog import Catalog
from .contracts import ToolError, loads
from .store import Store
from .network import http_session, proxy_for


def server_url(value):
    if any(c.isspace() for c in value):
        raise ToolError('INVALID_SERVER', 'Server URL cannot contain whitespace')
    u = urlsplit(value)
    if (u.scheme not in ('https', 'http') or not u.hostname or u.username is not None
            or u.password is not None or u.query or u.fragment
            or (u.scheme == 'http' and u.hostname not in ('localhost', '127.0.0.1', '::1'))):
        raise ToolError('INVALID_SERVER', 'Use a trusted HTTPS channel-server root URL')
    # Reject malformed ports and path traversal rather than guessing a target.
    try:
        _ = u.port
    except ValueError:
        raise ToolError('INVALID_SERVER', 'Invalid channel-server port') from None
    if any(p in ('.', '..') for p in u.path.split('/')) or '%' in u.path:
        raise ToolError('INVALID_SERVER', 'Invalid channel-server path')
    return u.geturl().rstrip('/')


@contextlib.contextmanager
def settings(path, replace=False):
    path = Path(path).absolute()
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ToolError('CONFIG_UNSAFE', 'Configuration target must be a regular file')
    if path.exists() and not replace:
        raise ToolError('CONFIG_EXISTS', 'Keep existing configuration; stop Connector and use --replace only for intentional re-pairing')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    old = None
    if path.exists():
        try:
            old = Config.load(path)
        except ValueError:
            raise ToolError('CONFIG_INVALID', 'Existing configuration is invalid; move it aside privately before pairing') from None
    state_root = old.state if old else path.parent / 'state-tool-executor'
    driver = Store(state_root).driver()
    try:
        with driver:
            # Reserve a private temporary file BEFORE consuming the one-time code.
            fd, name = tempfile.mkstemp(dir=path.parent, prefix='.env-pair-')
            os.close(fd)
            try:
                if path.exists():
                    Path(name).write_text(path.read_text())
                yield path, Path(name), old
            finally:
                Path(name).unlink(missing_ok=True)
    except BlockingIOError:
        raise ToolError('CONNECTOR_RUNNING', 'Stop Connector before changing configuration') from None


FIELD_COMMENTS = {
    'WS_URL': '同一 channel-server 的独立 v2 WS 地址；不是 AIP。',
    'HTTP_URL': '同一 channel-server 根地址；文件和配对 API 均由它承接。',
    'TENANT_ID': 'Admin 绑定的租户 ID，握手严格核对。',
    'ID': 'Admin 分配的稳定执行节点 ID，不是 agent 名或展示名。',
    'KIND': 'Admin 批准的节点类型；此客户端要求 muse。',
    'TOKEN': '敏感：单次兑换的长期节点密钥。不要发到聊天、日志或 Git。',
    'STATE_DIR': '持久队列/输入输出/claim/outbox；相对本配置目录，禁止随意更换。',
    'LEASE_SECONDS': 'worker 认领租约，默认 600 秒；建议每 60 秒续租。',
    'ENABLED_TOOLS': '逗号分隔的已验证工具；默认空。本地启用仍须 Admin 审批目录和授权。',
}


def save(path, temp, updates):
    existing = dotenv_values(temp, interpolate=False)
    for key, value in updates.items():
        if 'TOOL_EXECUTOR_' + key not in existing:
            with temp.open('a') as f:
                f.write('\n# ' + FIELD_COMMENTS[key] + '\n')
        set_key(str(temp), 'TOOL_EXECUTOR_' + key, str(value), quote_mode='always')
    cfg = Config.load(temp)
    Catalog(cfg.tools)
    if cfg.kind != 'muse':
        raise ToolError('IDENTITY_MISMATCH', 'This Connector supports kind=muse only')
    os.chmod(temp, 0o600)
    with temp.open('rb') as f:
        os.fsync(f.fileno())
    os.replace(temp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return cfg


def pair(path, server, tenant, executor, code, replace=False):
    root = server_url(server)
    if not tenant or len(tenant) > 200 or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', executor):
        raise ToolError('INVALID_IDENTITY', 'Use tenant_id and executor_id from Admin')
    code = code.strip().upper().replace('-', '')
    if not re.fullmatch(r'[A-Z2-7]{16}', code):
        raise ToolError('INVALID_CODE', 'Use the 16-character one-time code from Admin')
    with settings(path, replace) as (target, temp, old):
        if old and (old.tenant, old.executor, old.kind, old.http_url) != (tenant, executor, 'muse', root):
            raise ToolError('IDENTITY_MISMATCH', 'Use a separate config/state directory for a different server or node')
        state_root = old.state if old else target.parent / 'state-tool-executor'
        state = Store(state_root).snapshot()
        expected = {'tenant': tenant, 'executor': executor, 'kind': 'muse'}
        if (state.get('identity') and state['identity'] != expected) or (state['jobs'] and not state.get('identity')):
            raise ToolError('IDENTITY_MISMATCH', 'State directory belongs to a different or unknown node')
        try:
            with http_session(root) as session:
                with session.post(root + '/api/tool-executors/enroll',
                                  json={'tenant_id': tenant, 'executor_id': executor, 'code': code},
                                  timeout=(10, 20), allow_redirects=False, stream=True) as response:
                    if response.status_code != 200:
                        raise ToolError('PAIRING_REJECTED', 'Pairing was rejected or rate limited; check address and Admin code, do not blindly retry')
                    raw = bytearray()
                    for chunk in response.iter_content(4096):
                        raw.extend(chunk)
                        if len(raw) > 16384:
                            raise ValueError()
                    value = loads(raw)
        except ToolError:
            raise
        except Exception:
            raise ToolError('PAIRING_UNCERTAIN', 'Pairing response was not confirmed; obtain a new Admin code after checking the server') from None
        if (not isinstance(value, dict) or value.get('tenant_id') != tenant
                or value.get('executor_id') != executor or value.get('kind') != 'muse'
                or not isinstance(value.get('token'), str) or not re.fullmatch(r'[0-9a-f]{64}', value['token'])
                or not isinstance(value.get('credential_expires_at'), int)
                or value['credential_expires_at'] <= time.time()):
            raise ToolError('IDENTITY_MISMATCH', 'Enrollment response does not match the requested node')
        u = urlsplit(root)
        ws = u._replace(scheme='wss' if u.scheme == 'https' else 'ws', path=u.path.rstrip('/') + '/tool-executors/ws').geturl()
        updates = {'WS_URL': ws, 'HTTP_URL': root, 'TENANT_ID': tenant, 'ID': executor,
                   'KIND': 'muse', 'TOKEN': value['token']}
        if not old:
            updates.update(STATE_DIR='state-tool-executor', LEASE_SECONDS='600', ENABLED_TOOLS='')
        try:
            cfg = save(target, temp, updates)
            store = Store(cfg.state, cfg.lease)
            store.bind(cfg.tenant, cfg.executor, cfg.kind)
            store.connection(False)
        except Exception:
            raise ToolError('CONFIG_SAVE_FAILED', 'The code may have been consumed; fix local storage and obtain a new Admin code') from None
        return {'paired': True, 'tenant_id': cfg.tenant, 'executor_id': cfg.executor,
                'tools': list(cfg.tools), 'next': 'enable verified tools, start Connector and approve the catalog in Admin'}


def check_network(server):
    """Probe routing and TLS without a code, identity, or existing configuration."""
    root = server_url(server)
    try:
        with http_session(root) as session:
            with session.get(root + '/api/tool-executors/enroll', timeout=(10, 10),
                             allow_redirects=False, stream=True) as response:
                # The enrollment handler rejects GET before reading or consuming a code.
                if response.status_code != 400:
                    raise ToolError('NETWORK_ROUTE_FAILED',
                                    'Enrollment GET must return HTTP 400; check server routing and service availability')
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError('NETWORK_CHECK_FAILED',
                        f'Network check failed ({type(exc).__name__}); check runtime proxy and trusted CA configuration') from None
    return {'reachable': True, 'enrollment_status': 400, 'proxy_enabled': bool(proxy_for(root)),
            'websocket_verified': False}


def enable_tools(path, names):
    Catalog(tuple(names))
    with settings(path, replace=True) as (target, temp, _):
        cfg = save(target, temp, {'ENABLED_TOOLS': ','.join(names)})
        Store(cfg.state, cfg.lease).connection(False)
    return {'tools': list(cfg.tools), 'restart_required': True, 'admin_approval_required': True}


def doctor(cfg):
    catalog = Catalog(cfg.tools)
    store = Store(cfg.state, cfg.lease)
    store.bind(cfg.tenant, cfg.executor, cfg.kind)
    state = store.snapshot()
    online = bool(state.get('online') and time.time() - state.get('updated', 0) < 90)
    approved = bool(online and state.get('catalog', {}).get('approved')
                    and state.get('catalog', {}).get('digest') == catalog.digest)
    counts = {}
    for job in state['jobs'].values():
        counts[job['status']] = counts.get(job['status'], 0) + 1
    stage = ('TOOLS_DISABLED' if not cfg.tools else 'DISCONNECTED' if not online else
             'WAITING_ADMIN_APPROVAL' if not approved else 'UNCERTAIN_TASKS' if counts.get('uncertain') else 'READY')
    return {'configuration': 'valid', 'tenant_id': cfg.tenant, 'executor_id': cfg.executor,
            'tools': list(cfg.tools), 'capability_digest': catalog.digest,
            'connected': online, 'catalog_approved': approved, 'stage': stage, 'counts': counts,
            'ready': stage == 'READY'}
