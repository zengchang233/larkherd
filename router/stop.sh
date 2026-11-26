#!/bin/bash
# Verifies process identity; refuses work children and never forces KILL.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PY=${BRIDGE_PYTHON:-"$HERE/../.venv/bin/python"}
if [ -z "${BRIDGE_PYTHON:-}" ] && [ ! -x "$PY" ]; then PY=python3; fi
exec "$PY" "$HERE/service.py" stop
