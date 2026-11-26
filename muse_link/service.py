"""Render a user systemd unit without embedding configuration values."""
import sys
from pathlib import Path
from .contracts import ToolError


def quote(value):
    value = str(value)
    if '\n' in value or '\r' in value:
        raise ToolError('INVALID_PATH', 'Service paths cannot contain newlines')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def unit(env_file):
    path = Path(env_file).absolute()
    # Keep the venv interpreter path; resolving its symlink would bypass installed deps.
    python = Path(sys.executable).absolute()
    return '\n'.join([
        '[Unit]', 'Description=Gaia Muse Connector', 'After=network-online.target', '',
        '[Service]', 'Type=simple', 'WorkingDirectory=' + quote(path.parent),
        'ExecStart=' + ' '.join([quote(python), '-m', 'muse_link', '--env-file', quote(path), 'run']),
        'Restart=on-failure', 'RestartSec=5', 'UMask=0077', '',
        '[Install]', 'WantedBy=default.target', '',
    ])
