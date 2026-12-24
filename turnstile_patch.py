"""Runtime loader for the local Cloudflare Turnstile mouse-coordinate extension.

CDP-dispatched mouse events report ``screenX == clientX`` (Chromium bug 40280325),
which Turnstile uses as an automation signal. Loading ``extensions/turnstile_patcher``
as an unpacked MV3 extension runs our patch *inside* the cross-origin
``challenges.cloudflare.com`` iframe at ``document_start`` — something page-level
``add_init_script`` cannot reliably reach on out-of-process iframes (OOPIFs).

Why CDP ``Extensions.loadUnpacked`` instead of ``--load-extension``:
  Chrome 137+ ignores the ``--load-extension`` switch by default (verified on
  Chrome 156 in this repo), whereas ``Extensions.loadUnpacked`` over a browser-level
  CDP session loads and activates the extension reliably.

Notes:
  - Must be loaded on a persistent browser context (or Botasaurus, which always
    uses a persistent profile). Chrome does not run unpacked content scripts in
    incognito / non-persistent ``browser.new_context()`` profiles by default.
  - Load once per browser process; it applies to all subsequent page navigations.
  - Enabled by default (``TURNSTILE_PATCHER_EXT=1``). Chrome/Chromium only — never
    call for Camoufox/Firefox.
"""

from __future__ import annotations

import json
import os
from typing import Optional

EXTENSION_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "extensions",
    "turnstile_patcher",
)


def is_enabled() -> bool:
    raw = os.getenv("TURNSTILE_PATCHER_EXT", "1").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return os.path.isfile(os.path.join(EXTENSION_DIR, "manifest.json"))


def load_for_playwright_browser(browser) -> bool:
    """Load unpacked extension via browser-level CDP session on a Playwright Browser."""
    if not is_enabled() or browser is None:
        return False
    sess = None
    try:
        sess = browser.new_browser_cdp_session()
        res = sess.send("Extensions.loadUnpacked", {"path": EXTENSION_DIR})
        return bool(isinstance(res, dict) and res.get("id"))
    except Exception as e:
        print(f"[Turnstile Patch] Playwright extension load skipped: {str(e)[:120]}")
        return False
    finally:
        if sess is not None:
            try:
                sess.detach()
            except Exception:
                pass


def load_for_playwright_context(context) -> bool:
    """Load unpacked extension for a Playwright persistent BrowserContext."""
    if not is_enabled() or context is None:
        return False
    try:
        browser = context.browser
    except Exception:
        browser = None
    return load_for_playwright_browser(browser)


def load_for_botasaurus(driver) -> bool:
    """Load unpacked extension into a running Botasaurus Driver via browser WS CDP.

    Uses websocket-client directly on ``/json/version`` webSocketDebuggerUrl with
    ``suppress_origin=True`` so Chrome accepts the handshake without
    ``--remote-allow-origins``. Never raises.
    """
    if not is_enabled() or driver is None:
        return False
    ws = None
    try:
        import requests
        import websocket

        cfg = getattr(driver, "config", None)
        port = getattr(cfg, "port", None)
        if not port:
            browser = getattr(driver, "_browser", None)
            info = getattr(browser, "info", None) or {}
            ws_url = info.get("webSocketDebuggerUrl")
        else:
            ws_url = None
        if not ws_url:
            r = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=4)
            ws_url = r.json().get("webSocketDebuggerUrl")
        if not ws_url:
            return False

        ws = websocket.create_connection(ws_url, timeout=6, suppress_origin=True)
        ws.send(json.dumps({
            "id": 1,
            "method": "Extensions.loadUnpacked",
            "params": {"path": EXTENSION_DIR},
        }))
        for _ in range(20):
            raw = ws.recv()
            if not raw:
                break
            msg = json.loads(raw)
            if msg.get("id") == 1:
                if "result" in msg:
                    return True
                print(f"[Turnstile Patch] Botasaurus load error: {str(msg.get('error'))[:120]}")
                return False
        return False
    except Exception as e:
        print(f"[Turnstile Patch] Botasaurus extension load skipped: {str(e)[:120]}")
        return False
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
