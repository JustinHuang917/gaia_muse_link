from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import dotenv_values


@dataclass
class Config:
    ws_url: str
    http_url: str
    tenant: str
    executor: str
    token: str = field(repr=False)
    state: Path = Path('state-tool-executor')
    lease: int = 600
    kind: str = 'muse'
    tools: tuple[str, ...] = ()

    @classmethod
    def load(cls, path):
        path = Path(path).resolve()
        if not path.is_file():
            raise ValueError('configuration missing')
        values = dotenv_values(path, interpolate=False)
        def get(key, default=''):
            return values.get('TOOL_EXECUTOR_' + key) or default
        for key in ('WS_URL', 'HTTP_URL', 'TENANT_ID', 'ID', 'TOKEN', 'KIND'):
            if not get(key) or get(key).startswith('replace-') or 'your-channel-server' in get(key):
                raise ValueError('required configuration: TOOL_EXECUTOR_' + key)
        cfg = cls(get('WS_URL'), get('HTTP_URL').rstrip('/'), get('TENANT_ID'),
                  get('ID'), get('TOKEN'),
                  (path.parent / get('STATE_DIR', 'state-tool-executor')).resolve(),
                  int(get('LEASE_SECONDS', '600')), get('KIND'),
                  tuple(v.strip() for v in get('ENABLED_TOOLS').split(',') if v.strip()))
        for value, schemes in ((cfg.ws_url, ('ws', 'wss')), (cfg.http_url, ('http', 'https'))):
            u = urlsplit(value)
            if u.scheme not in schemes or not u.hostname or u.username or u.query or u.fragment:
                raise ValueError('invalid channel-server URL')
            if u.scheme in ('ws', 'http') and u.hostname not in ('localhost', '127.0.0.1', '::1'):
                raise ValueError('cleartext transport must be loopback')
        ws, http = urlsplit(cfg.ws_url), urlsplit(cfg.http_url)
        def origin(u):
            return (u.hostname, u.port or (443 if u.scheme in ('wss', 'https') else 80))
        if origin(ws) != origin(http) or ws.path != http.path.rstrip('/') + '/tool-executors/ws':
            raise ValueError('WebSocket and HTTP must use the same channel-server endpoint')
        if cfg.lease < 10:
            raise ValueError('lease must be at least 10 seconds')
        return cfg
