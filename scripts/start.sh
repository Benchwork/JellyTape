#!/bin/sh
# Start JellyTape from a local virtual environment. No Docker.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
cd "$ROOT"
if [ ! -x "$ROOT/.venv/bin/python" ]; then
    python3 -m venv .venv
fi
"$ROOT/.venv/bin/python" -m pip install --upgrade pip
"$ROOT/.venv/bin/python" -m pip install -r requirements.txt
exec "$ROOT/.venv/bin/python" -m jellytape --config "$ROOT/config.yaml"
