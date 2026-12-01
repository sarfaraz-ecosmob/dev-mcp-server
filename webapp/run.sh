#!/usr/bin/env bash
# Start KubePilot. Creates webapp/.venv on first run.
set -euo pipefail
cd "$(dirname "$0")"

is_supported() {
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

PYTHON_BIN="${PYTHON_BIN:-}"
if [ -z "$PYTHON_BIN" ]; then
  for candidate in python3.12 python3.11 python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && is_supported "$candidate"; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi

if [ -z "${PYTHON_BIN:-}" ] || ! is_supported "$PYTHON_BIN"; then
  echo "KubePilot needs Python 3.10 or newer." >&2
  echo "Install it, or point PYTHON_BIN at a 3.10+ interpreter, e.g.:" >&2
  echo "  PYTHON_BIN=/usr/bin/python3.10 ./run.sh" >&2
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "Creating virtual environment with $PYTHON_BIN…"
  "$PYTHON_BIN" -m venv .venv
  .venv/bin/pip install --quiet --upgrade pip
  .venv/bin/pip install --quiet -r requirements.txt
fi

exec .venv/bin/python -m app.main
