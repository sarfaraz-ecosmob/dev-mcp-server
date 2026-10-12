#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"
"$PYTHON_BIN" -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo
echo "Installation complete."
echo "Check Kubernetes access:"
echo "  kubectl config current-context"
echo "  kubectl auth can-i list pods -n default"
echo
echo "Run the MCP server:"
echo "  .venv/bin/python server.py"
echo
echo "Copy .mcp.json.example to .mcp.json and replace the absolute paths."
