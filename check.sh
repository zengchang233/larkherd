#!/bin/bash
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PY="$HERE/.venv/bin/python"; [ -x "$PY" ] || PY=python3  # a fresh clone may not have .venv yet
exec "$PY" "$HERE/tools/preflight.py" "$@"
