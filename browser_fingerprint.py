# -*- coding: utf-8 -*-
"""Coherent browser fingerprint generation via BrowserForge.

Generates statistically realistic, mutually-consistent browser profiles
(User-Agent, screen, viewport, locale, platform, hardware values) and pins the
Chrome version to the actually-installed browser when it can be detected.

Why: the previous hand-written UA/viewport lists in `main.py` were static and
drifted from the real Chrome build (and the selected values were never even
applied).  BrowserForge replaces that with one consistent profile per session.

Usage:
    fp = generate_browser_fingerprint()
    launch_kwargs.update(fingerprint_playwright_kwargs(fp))
"""

import os
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, Optional


def _default_os_name() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _chrome_binary(chrome_path: Optional[str] = None) -> Optional[str]:
    return (
        chrome_path
        or os.getenv("PLAYWRIGHT_CHROME_PATH")
        or shutil.which("google-chrome")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )


def installed_chrome_major(chrome_path: Optional[str] = None) -> Optional[int]:
    """Returns the installed Chrome major version (e.g. 156), or None."""
    bin_path = _chrome_binary(chrome_path)
    if not bin_path:
        return None
    try:
        out = subprocess.run(
            [bin_path, "--version"], capture_output=True, text=True, timeout=4
        )
        text = f"{out.stdout or ''} {out.stderr or ''}"
        m = re.search(r"(\d+)\.\d+", text)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def generate_browser_fingerprint(
    chrome_path: Optional[str] = None,
    os_name: Optional[str] = None,
    device: str = "desktop",
) -> Optional[Dict[str, Any]]:
    """Generates one coherent browser fingerprint, or None if unavailable.

    Never raises: callers can fall back to default Playwright options when
    browserforge is not installed or data generation fails.
    """
    try:
        from browserforge.fingerprints import Browser, FingerprintGenerator
    except Exception:
        return None

    os_name = os_name or _default_os_name()
    major = installed_chrome_major(chrome_path)
    gen = FingerprintGenerator()

    fp = None
    if major:
        try:
            fp = gen.generate(
                browser=Browser("chrome", min_version=major, max_version=major),
                os=os_name,
                device=device,
            )
        except Exception:
            fp = None
    if fp is None:
        try:
            fp = gen.generate(browser="chrome", os=os_name, device=device)
        except Exception:
            return None

    nav = fp.navigator
    screen = fp.screen
    sw = int(getattr(screen, "width", 1920) or 1920)
    sh = int(getattr(screen, "height", 1080) or 1080)
    aw = int(getattr(screen, "availWidth", sw) or sw)
    ah = int(getattr(screen, "availHeight", sh) or sh)
    # Keep viewport within the screen and leave room for browser chrome so
    # window.innerHeight is realistic for a maximised window.
    vw = max(800, min(sw, aw))
    vh = max(600, min(sh, ah - 120))

    headers = {}
    accept_language = (getattr(fp, "headers", None) or {}).get("Accept-Language")
    if accept_language:
        headers["Accept-Language"] = accept_language

    return {
        "source": "browserforge",
        "user_agent": nav.userAgent,
        "viewport": {"width": vw, "height": vh},
        "screen": {"width": sw, "height": sh},
        "locale": nav.language or "en-US",
        "languages": list(getattr(nav, "languages", None) or [nav.language or "en-US"]),
        "platform": getattr(nav, "platform", "") or "",
        "hardware_concurrency": int(getattr(nav, "hardwareConcurrency", 0) or 4),
        "device_memory": int(getattr(nav, "deviceMemory", 0) or 8),
        "headers": headers,
        "browser_major": major,
    }


def fingerprint_playwright_kwargs(fp: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Maps a fingerprint dict to Playwright `new_context` / persistent kwargs."""
    if not fp:
        return {}
    kwargs: Dict[str, Any] = {
        "user_agent": fp["user_agent"],
        "viewport": dict(fp["viewport"]),
        "screen": dict(fp["screen"]),
        "locale": fp["locale"],
    }
    if fp.get("headers"):
        kwargs["extra_http_headers"] = dict(fp["headers"])
    return kwargs
