#!/bin/bash
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
cd "$HERE"
export PYTHONDONTWRITEBYTECODE=1
PY="$HERE/.venv/bin/python"; [ -x "$PY" ] || PY=python3  # a fresh clone may not have .venv yet
exec "$PY" -m unittest discover -s tests -v
