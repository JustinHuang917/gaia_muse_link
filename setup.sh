#!/usr/bin/env bash
# Installs code only. Never reads credentials, pairs, enables tools or starts jobs.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$root"
if [[ -x .venv/bin/python ]]; then
  .venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else "Existing venv needs Python 3.11+; recreate it after stopping Connector")'
else
  python_cmd=${GAIA_MUSE_PYTHON:-}
  if [[ -z "$python_cmd" ]]; then
    for candidate in python3 python3.14 python3.13 python3.12 python3.11; do
      if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3,11))'; then
        python_cmd=$candidate
        break
      fi
    done
  fi
  if [[ -z "$python_cmd" ]]; then
    printf '%s\n' 'Python 3.11+ required; install it or set GAIA_MUSE_PYTHON to its executable path.' >&2
    exit 1
  fi
  "$python_cmd" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else "Python 3.11+ required")'
  "$python_cmd" -m venv .venv
fi
.venv/bin/python -m pip install --quiet -e .
printf '%s\n' 'Installed. Read AGENTS.md; obtain a one-time Admin pairing code, then run muse_link pair.'
