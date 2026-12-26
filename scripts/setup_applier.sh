#!/usr/bin/env bash
# Provision the isolated .venv-applier used by F5 (browser-use AI applier).
# browser-use cannot share the main venv with python-jobspy (markdownify pin
# conflict), so main.py calls this interpreter via a subprocess bridge.
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${APPLIER_VENV_DIR:-$APP_DIR/.venv-applier}"
PY="${APPLIER_PYTHON:-$VENV_DIR/bin/python}"

install_browser_use() {
  if [ -x "$PY" ] && "$PY" -c 'import browser_use.agent.service, browser_use.llm.google' >/dev/null 2>&1; then
    echo "[Applier] $PY already has browser-use installed."
    return 0
  fi
  if [ ! -x "$PY" ]; then
    echo "[Applier] Creating $VENV_DIR ..."
    python3 -m venv "$VENV_DIR"
  fi
  echo "[Applier] Installing pinned browser-use==0.9.7 ..."
  "$VENV_DIR/bin/pip" install --quiet --upgrade pip
  "$VENV_DIR/bin/pip" install --quiet 'browser-use==0.9.7' pydantic-settings python-dotenv
  "$PY" -c 'import browser_use.agent.service, browser_use.llm.google; print("[Applier] Ready:", "$PY")'
}

ensure_browser() {
  # browser-use 0.9.7 launches Chrome via cdp-use and ships no browser binary;
  # a fresh host without Chromium/Chrome fails at launch. Provision one or fail
  # loudly with the env var to set.
  local chrome_bin=""
  chrome_bin="$(command -v chromium || command -v chromium-browser || command -v google-chrome || command -v google-chrome-stable || true)"
  if [ -z "$chrome_bin" ] && [ -n "${BROWSER_USE_CHROMIUM_PATH:-}" ] && [ -x "${BROWSER_USE_CHROMIUM_PATH}" ]; then
    chrome_bin="${BROWSER_USE_CHROMIUM_PATH}"
  fi
  if [ -z "$chrome_bin" ]; then
    echo "[Applier] No Chromium/Chrome binary found — installing chromium ..."
    if command -v apt-get >/dev/null 2>&1; then
      local sudo_cmd=""
      if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1; then
        sudo_cmd="sudo"
      fi
      $sudo_cmd apt-get update -qq || true
      $sudo_cmd apt-get install -y -qq chromium || $sudo_cmd apt-get install -y -qq chromium-browser || true
    fi
    chrome_bin="$(command -v chromium || command -v chromium-browser || command -v google-chrome || command -v google-chrome-stable || true)"
  fi
  if [ -z "$chrome_bin" ]; then
    echo "[Applier] ERROR: no Chromium/Chrome found. Install chromium (or Chrome) and set BROWSER_USE_CHROMIUM_PATH." >&2
    exit 1
  fi
  echo "[Applier] Browser: $chrome_bin"
  if [ -z "${BROWSER_USE_CHROMIUM_PATH:-}" ]; then
    echo "[Applier] Tip: export BROWSER_USE_CHROMIUM_PATH=$chrome_bin to pin this browser."
  fi
}

install_browser_use
ensure_browser
