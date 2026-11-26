#!/usr/bin/env bash
# Muse supplies HATCH_HOOK_RUNTIME. Credentials are never read by this script.
set -euo pipefail
source "${HATCH_HOOK_RUNTIME:?Muse hook runtime required}"
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
config=${1:-$root/.env}
cd "$root"
if ! payload=$("$root/.venv/bin/python" -m muse_link --env-file "$config" pending); then
  silent "Muse connector unavailable; run doctor"
  exit 0
fi
if printf '%s' "$payload" | "$root/.venv/bin/python" -c 'import json,sys; sys.exit(0 if json.load(sys.stdin)["pending"] else 1)'; then
  instruction=$("$root/.venv/bin/python" - "$root" "$config" <<'PYCODE'
import json,shlex,sys
from pathlib import Path
root=Path(sys.argv[1]);config=Path(sys.argv[2]).absolute()
command=shlex.join([str(root/'.venv/bin/python'),'-m','muse_link','--env-file',str(config)])
print(json.dumps({'instruction':'Follow '+str(root/'WORKER.md')+'. Claim with '+command+' claim. Do not read .env or merge jobs.'}))
PYCODE
)
  wake "gaia_pending_tasks" "$instruction"
else
  silent "No runnable Gaia task"
fi
