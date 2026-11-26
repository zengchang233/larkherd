#!/bin/bash
# Waits for 30 s without work children; after 4 h exits without restarting.
# Process checks do not inspect the bridge queue.
# Emits local JSON only. A running process does not prove message delivery.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PY=${BRIDGE_PYTHON:-"$HERE/../.venv/bin/python"}
if [ -z "${BRIDGE_PYTHON:-}" ] && [ ! -x "$PY" ]; then PY=python3; fi
exec "$PY" "$HERE/service.py" restart-when-idle
