#!/usr/bin/env bash
# Provision the isolated .venv-applier used by F5 (browser-use AI applier).
# browser-use cannot share the main venv with python-jobspy (markdownify pin
# conflict), so main.py calls this interpreter via a subprocess bridge.
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${APPLIER_VENV_DIR:-$APP_DIR/.venv-applier}"
PY="${APPLIER_PYTHON:-$VENV_DIR/bin/python}"

if [ -x "$PY" ] && "$PY" -c 'import browser_use.agent.service, browser_use.llm.google' >/dev/null 2>&1; then
  echo "[Applier] $PY already has browser-use installed."
  exit 0
fi

if [ ! -x "$PY" ]; then
  echo "[Applier] Creating $VENV_DIR ..."
  python3 -m venv "$VENV_DIR"
fi

echo "[Applier] Installing pinned browser-use==0.9.7 ..."
"$VENV_DIR/bin/pip" install --quiet --upgrade pip
"$VENV_DIR/bin/pip" install --quiet 'browser-use==0.9.7' pydantic-settings python-dotenv
"$PY" -c 'import browser_use.agent.service, browser_use.llm.google; print("[Applier] Ready:", "$PY")'
