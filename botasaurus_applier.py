# -*- coding: utf-8 -*-
"""
🛡️ BOTASAURUS CLOUDFLARE-BYPASS JOB APPLIER
=============================================================================
Integrates Botasaurus (https://github.com/omkarcloud/botasaurus) with
myjob-ai-bot for two purposes:

1. Cloudflare rescue bridge (`bypass_cloudflare_for_playwright`):
   Opens a job URL in Botasaurus's anti-detect Chrome (non-headless under Xvfb),
   solves Cloudflare JS / Turnstile challenges with Botasaurus's human-cursor
   solvers, and hands the cleared `cf_clearance` cookies + User-Agent back to
   `main.run_playwright_apply()` so the normal Playwright form filler can run.

2. Standalone anti-detect applier (`BotasaurusJobApplier`):
   Navigates past Cloudflare and fills standard application forms directly
   inside Botasaurus's driver (no Gemini API key and no `browser-use` needed,
   so unlike browser-use it CAN be installed alongside python-jobspy).

Environment variables:
- BOTASAURUS_CF_BYPASS=1        (default) rescue Cloudflare blocks in Playwright
- BOTASAURUS_HEADLESS=0         (default) 1 only if you accept lower CF pass rate
- BOTASAURUS_PROFILE_DIR=...    persistent Chrome profile directory
                               (default: ./botasaurus_profile — caches cookies)
- BOTASAURUS_PROXY=http://...   proxy URL (falls back to PLAYWRIGHT_PROXY)
- BOTASAURUS_DRY_RUN=1          (default) dry run for standalone applier
- BOTASAURUS_TIMEOUT=60         seconds budget for Cloudflare solving

CLI:
    python botasaurus_applier.py <job_url> --dry-run   # fill only, never submit
    python botasaurus_applier.py <job_url> --live      # real submission
    python botasaurus_applier.py <job_url> --bypass-only  # test CF bypass only
"""

import csv
import json
import os
import subprocess
import sys
import time
from datetime import datetime

from dotenv import load_dotenv

load_dotenv(override=False)

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    from botasaurus_driver.driver import Driver
    from botasaurus_driver.exceptions import CloudflareDetectionException
    from botasaurus_driver import cdp

    BOTASAURUS_AVAILABLE = True
    _IMPORT_ERROR = None
except Exception as e:  # pragma: no cover - depends on local install
    Driver = None
    CloudflareDetectionException = Exception
    cdp = None
    BOTASAURUS_AVAILABLE = False
    _IMPORT_ERROR = str(e)

# Optional secondary anti-detect engines (used only as fallbacks in the chain).
try:
    from patchright.sync_api import sync_playwright as _patchright_sync_playwright
    PATCHRIGHT_AVAILABLE = True
except Exception:
    _patchright_sync_playwright = None
    PATCHRIGHT_AVAILABLE = False

try:
    from camoucat import Camoucat as _Camoucat
    CAMOUCAT_AVAILABLE = True
except Exception:
    try:
        from camoufox import Camoufox as _Camoucat  # legacy package name
        CAMOUCAT_AVAILABLE = True
    except Exception:
        _Camoucat = None
        CAMOUCAT_AVAILABLE = False

# Optional paid last-resort Turnstile solver (2captcha.com). Disabled unless
# TWOCAPTCHA_API_KEY (or APIKEY_2CAPTCHA) is configured.
try:
    from twocaptcha import TwoCaptcha as _TwoCaptcha
    TWOCAPTCHA_AVAILABLE = True
except Exception:
    _TwoCaptcha = None
    TWOCAPTCHA_AVAILABLE = False

BOTASAURUS_INSTALL_HINT = (
    "botasaurus is not installed. Install it with:\n"
    "    pip install botasaurus\n"
    "or from the cloned repo:\n"
    "    pip install /workspace/botasaurus\n"
    "Botasaurus is compatible with python-jobspy (no markdownify conflict). "
    "On Linux servers without a desktop, install xvfb (`sudo apt-get install -y xvfb`)."
)

REPO_DIR = os.path.dirname(os.path.abspath(__file__))

CF_TEXT_MARKERS = (
    "just a moment",
    "verify you are human",
    "checking your browser",
    "security verification",
    "attention required! | cloudflare",
    "performing security verification",
    "verify you are a human",
)

CF_IGNORED_INPUT_TYPES = {
    "hidden", "password", "file", "submit", "button", "reset",
    "checkbox", "radio", "image", "range", "color",
}

# Injected before page scripts: wraps `window.turnstile.render` to capture the
# parameters Cloudflare passes to Turnstile (sitekey, cData, action, callback)
# so a paid solver token can be fed straight back into Cloudflare's callback.
TWOCAPTCHA_INTERCEPT_JS = r"""
(() => {
  window.__cfTurnstileParams = null;
  window.__cfCallback = null;
  let __cfTurnstileObj;
  const __wrap = (obj) => {
    if (!obj || typeof obj.render !== 'function' || obj.render.__cfWrapped) return obj;
    const __origRender = obj.render.bind(obj);
    const __wrapped = function (a, b) {
      try {
        window.__cfTurnstileParams = {
          sitekey: b && b.sitekey,
          pageurl: window.location.href,
          data: b && b.cData,
          pagedata: b && b.chlPageData,
          action: b && b.action,
          userAgent: navigator.userAgent,
        };
        window.__cfCallback = (b && b.callback) || null;
      } catch (e) {}
      return __origRender(a, b);
    };
    __wrapped.__cfWrapped = true;
    try { obj.render = __wrapped; } catch (e) {}
    return obj;
  };
  try {
    Object.defineProperty(window, 'turnstile', {
      configurable: true,
      get() { return __cfTurnstileObj; },
      set(v) { __cfTurnstileObj = __wrap(v); }
    });
  } catch (e) {}
  const __iv = setInterval(() => {
    try {
      if (window.turnstile && typeof window.turnstile.render === 'function' && !window.turnstile.render.__cfWrapped) {
        __wrap(window.turnstile);
      }
      if (window.__cfTurnstileParams) clearInterval(__iv);
    } catch (e) {}
  }, 25);
})();
"""

TWOCAPTCHA_EXTRACT_SITEKEY_JS = r"""
() => {
  const el = document.querySelector('[data-sitekey]');
  if (el) return el.getAttribute('data-sitekey');
  for (const f of document.querySelectorAll('iframe')) {
    const src = f.src || '';
    let m = src.match(/[?&]sitekey=([^&]+)/);
    if (m) return decodeURIComponent(m[1]);
    m = src.match(/\/(0x[A-Za-z0-9_-]{8,})/);
    if (m) return m[1];
  }
  const html = document.documentElement ? document.documentElement.innerHTML : '';
  const m2 = html.match(/0x4[A-Za-z0-9_-]{10,}/);
  return m2 ? m2[0] : null;
}
"""

TWOCAPTCHA_INJECT_TOKEN_JS = r"""
(token) => {
  let injected = false;
  document.querySelectorAll('input[name="cf-turnstile-response"]').forEach(inp => {
    inp.value = token;
    inp.dispatchEvent(new Event('input', {bubbles: true}));
    inp.dispatchEvent(new Event('change', {bubbles: true}));
    injected = true;
  });
  if (typeof window.__cfCallback === 'function') {
    try { window.__cfCallback(token); return {injected: injected, callback: true}; } catch (e) {}
  }
  // Only auto-submit a Cloudflare challenge form, never a job application form.
  const form = document.querySelector('form#challenge-form, form[action*="__cf_chl"]');
  if (form) {
    try {
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
      return {injected: injected, submitted: true};
    } catch (e) {}
  }
  return {injected: injected, submitted: false};
}
"""


# ---------------------------------------------------------------------------
# Driver factory & Cloudflare helpers
# ---------------------------------------------------------------------------

def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _default_profile_dir(proxy: str = None) -> str:
    custom = os.getenv("BOTASAURUS_PROFILE_DIR", "").strip()
    if custom:
        base = os.path.abspath(os.path.expanduser(custom))
    else:
        base = os.path.join(REPO_DIR, "botasaurus_profile")
    try:
        from proxy_rotator import profile_dir_for_proxy
        return profile_dir_for_proxy(base, proxy)
    except Exception:
        return base


# WebGL is REQUIRED by Cloudflare Turnstile. On Linux/Xvfb (and Chrome 128+),
# Chrome disables software WebGL unless --enable-unsafe-swiftshader is passed,
# which otherwise causes 100% Turnstile rejection. We enable WebGL via flags
# below and spoof only the unmasked vendor/renderer strings to a common Intel
# GPU so the X11 Linux User-Agent matches the reported graphics stack.
_WEBGL_STEALTH_JS = r"""
(function () {
  const spoof = (proto) => {
    if (!proto || proto.__bota_webgl_spoofed) return;
    const orig = proto.getParameter;
    proto.getParameter = function (p) {
      if (p === 37445) return 'Google Inc. (Intel)';
      if (p === 37446) return 'ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), OpenGL 4.6)';
      return orig.apply(this, arguments);
    };
    proto.__bota_webgl_spoofed = true;
  };
  try { spoof(window.WebGLRenderingContext && window.WebGLRenderingContext.prototype); } catch (e) {}
  try { spoof(window.WebGL2RenderingContext && window.WebGL2RenderingContext.prototype); } catch (e) {}
})();
"""


def _apply_webgl_stealth(driver) -> None:
    """Injects WebGL renderer spoof on every new document (including CF iframes).

    Note: Botasaurus's `driver.run_on_new_document` calls `cdp.page.enable()`,
    which raises `Invalid parameters` on newer Chrome (CDP wrapper quirk). We
    call `Page.addScriptToEvaluateOnNewDocument` directly, which does not
    require `Page.enable` first.
    """
    try:
        driver._tab.send(
            cdp.page.add_script_to_evaluate_on_new_document(source=_WEBGL_STEALTH_JS)
        )
    except Exception:
        try:
            driver._tab.run_cdp_command(
                cdp.page.add_script_to_evaluate_on_new_document(source=_WEBGL_STEALTH_JS)
            )
        except Exception as e:
            print(f"[Botasaurus] WebGL stealth script notice: {str(e)[:100]}")


def _purge_cf_retry_cookies(driver) -> None:
    """Removes `cf_chl_*` challenge-failure cookies without touching cf_clearance.

    Repeated failed Turnstile attempts increment Cloudflare's retry counter
    cookies (`cf_chl_rc_*` etc.). Leaving them in the jar makes Cloudflare keep
    serving fresh captchas forever on the next retry.
    """
    try:
        for c in driver.get_cookies() or []:
            name = c.get("name") or ""
            if name.startswith("cf_chl"):
                try:
                    driver.run_cdp_command(
                        cdp.network.delete_cookies(
                            name=name,
                            domain=c.get("domain"),
                            path=c.get("path") or "/",
                        )
                    )
                except Exception:
                    pass
    except Exception:
        pass


def create_botasaurus_driver(headless: bool = None, profile_dir: str = None, proxy: str = None) -> "Driver":
    """Creates a Botasaurus anti-detect Chrome driver tuned for Cloudflare sites.

    Non-headless Chrome inside Xvfb passes Cloudflare much more reliably than
    `--headless`, and WebGL is explicitly enabled because Turnstile checks it.
    """
    if not BOTASAURUS_AVAILABLE:
        raise RuntimeError(f"{BOTASAURUS_INSTALL_HINT}\nImport error: {_IMPORT_ERROR}")

    if headless is None:
        headless = _env_flag("BOTASAURUS_HEADLESS", False)

    # Resolve proxy BEFORE choosing the profile so each sticky proxy egress
    # gets its own persistent Chrome profile (PER_PROXY_PROFILE=1 by default).
    if proxy == "":
        proxy = None  # explicit direct-connection request
    elif proxy is None:
        from proxy_rotator import get_configured_proxies
        _cfg = get_configured_proxies()
        proxy = _cfg[0] if _cfg else None

    if profile_dir is None:
        profile_dir = _default_profile_dir(proxy=proxy)
    os.makedirs(profile_dir, exist_ok=True)

    arguments = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        # Enable WebGL under Xvfb / GPU-less servers (critical for Turnstile)
        "--enable-unsafe-swiftshader",
        "--use-gl=angle",
        "--use-angle=swiftshader",
        "--ignore-gpu-blocklist",
        "--enable-webgl",
        "--window-size=1920,1080",
    ]

    # Pass proxy directly via Chrome --proxy-server instead of Botasaurus's
    # proxy= kwarg, which shells out to `npm install proxy-chain` and crashes
    # when npm/registry access is restricted (especially for user:pass proxies).
    proxy_relay_obj = None
    if proxy:
        from proxy_rotator import split_proxy_for_browser, LocalProxyRelay
        proxy_server, proxy_pw = split_proxy_for_browser(proxy)
        if proxy_pw and "username" in proxy_pw:
            # Authenticated proxy: run pure-Python local relay to inject Proxy-Authorization
            # on HTTP and HTTPS CONNECT (CDP page-level Fetch auth doesn't catch proxy 407s).
            proxy_relay_obj = LocalProxyRelay(proxy)
            relay_url = proxy_relay_obj.start()
            arguments.append(f"--proxy-server={relay_url}")
            print(f"[Botasaurus] Authenticated proxy relay active on {relay_url} (no npm required).")
        elif proxy_server:
            arguments.append(f"--proxy-server={proxy_server}")

    driver = Driver(
        headless=headless,
        # Xvfb is Linux-only; on macOS/Windows headfull works natively.
        enable_xvfb_virtual_display=(not headless and sys.platform.startswith("linux")),
        profile=profile_dir,
        arguments=arguments,
        proxy=None,  # handled via --proxy-server (+ local auth relay if user:pass)
        window_size=(1920, 1080),
        # Botasaurus docs flag --no-default-browser-check as bot-detectable.
        remove_default_browser_check_argument=True,
    )
    _apply_webgl_stealth(driver)
    # Load unpacked Turnstile screenX/screenY patcher into Chrome via browser CDP
    # (applies to challenges.cloudflare.com iframes on all subsequent navigations).
    try:
        from turnstile_patch import load_for_botasaurus
        load_for_botasaurus(driver)
    except Exception:
        pass
    # Keep human mode ON for the whole session: Botasaurus's docs explicitly note
    # that clicking Turnstile with raw (non-human-cursor) clicks triggers detection.
    try:
        driver.enable_human_mode()
    except Exception:
        pass

    if proxy_relay_obj is not None:
        _orig_close = driver.close
        def _close_with_relay(*args, **kwargs):
            try:
                return _orig_close(*args, **kwargs)
            finally:
                proxy_relay_obj.stop()
        driver.close = _close_with_relay
    return driver


CF_INTERSTITIAL_DOM_JS = (
    "return !!document.querySelector("
    "'#challenge-form, #challenge-running, form[action*=\"__cf_chl\"], "
    "script[src*=\"cdn-cgi/challenge-platform\"]');"
)


def is_cloudflare_blocked(driver) -> bool:
    """True if the page is still showing a Cloudflare interstitial challenge.

    Note: Botasaurus's ``driver.is_bot_detected_by_cloudflare()`` stays True even
    AFTER passing a real Cloudflare challenge (verified on nowsecure.nl) and also
    returns True on ordinary forms that merely embed a Turnstile widget, so it is
    not used as a signal. Require explicit interstitial evidence instead: the
    challenge title, challenge DOM/script markers, or short-page text markers.
    """
    try:
        title = (driver.title or "").strip().lower()
        if title == "just a moment...":
            return True
    except Exception:
        pass
    try:
        if driver.run_js(CF_INTERSTITIAL_DOM_JS):
            return True
    except Exception:
        pass
    try:
        text = (driver.run_js("return document.body ? document.body.innerText.slice(0, 6000) : ''") or "").lower()
        # Short interstitial pages are a strong signal; long real job pages may
        # mention Cloudflare in a footer, so only trust text markers on short pages.
        if len(text) < 4000 and any(marker in text for marker in CF_TEXT_MARKERS):
            return True
    except Exception:
        pass
    return False


def is_akamai_denied_text(title: str, text: str) -> bool:
    """True when page title/body shows Akamai's HTTP 403 'Access Denied' edge block."""
    t = (title or "").strip().lower()
    b = (text or "")[:1500].lower()
    if "access denied" in t or "access denied" in b[:300]:
        return any(k in b for k in ("reference #", "edgesuite", "akamai", "permission"))
    return False


_NETWORK_ERROR_URL_PREFIXES = ("chrome-error://", "about:neterror")
_NETWORK_ERROR_BODY_MARKERS = (
    "err_name_not_resolved", "err_connection_refused", "err_connection_timed_out",
    "err_tunnel_connection_failed", "err_proxy_connection_failed", "err_connection_reset",
    "err_ssl_protocol_error", "err_address_unreachable", "err_socks_connection_failed",
    "this site can't be reached", "this site can’t be reached",
    "the proxy server is refusing connections", "proxy server isn't responding",
    "hmm... can't reach this page", "hmm… can't reach this page",
)


def is_network_error_page(final_url: str, body_text: str) -> bool:
    """True when browser landed on a connection/proxy error page, not the target site.

    Used to avoid falsely reporting Cloudflare bypass success on `chrome-error://`
    pages (e.g. when a proxy is dead) and to rotate proxies immediately.
    """
    u = (final_url or "").lower()
    if any(u.startswith(p) for p in _NETWORK_ERROR_URL_PREFIXES):
        return True
    b = (body_text or "")[:3000].lower()
    if len(b) < 2500 and any(m in b for m in _NETWORK_ERROR_BODY_MARKERS):
        return True
    return False


def is_akamai_denied(driver) -> bool:
    """True when Akamai edge refuses the IP/ASN outright (HTTP 403 'Access Denied').

    Distinguishes Foundit-style 'Reference #18... edgesuite' denies from solvable
    Cloudflare challenges so we fail fast and rotate proxy instead of clicking.
    """
    try:
        title = driver.title or ""
    except Exception:
        title = ""
    try:
        text = driver.run_js("return document.body ? document.body.innerText.slice(0, 1500) : ''") or ""
    except Exception:
        text = ""
    return is_akamai_denied_text(title, text)


def _try_click_turnstile_widget(driver) -> None:
    """Fallback human-mode click on a visible Cloudflare Turnstile checkbox."""
    try:
        driver.enable_human_mode()
    except Exception:
        pass
    try:
        driver.run_cdp_command(cdp.page.bring_to_front())
    except Exception:
        pass
    try:
        # The Turnstile checkbox sits at the LEFT edge of the widget (~28px in),
        # not its center. Clicking center hits the label text and fails.
        clicked = driver.run_js(
            """
            const inp = document.querySelector('[name="cf-turnstile-response"]');
            let rootEl = inp ? (inp.closest('.cf-turnstile') || inp.parentElement || inp) : null;
            if (!rootEl) {
              rootEl = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
            }
            if (!rootEl) return null;
            const r = rootEl.getBoundingClientRect();
            if (r.width < 50 || r.height < 20) return null;
            return { x: r.left + 28, y: r.top + r.height / 2, w: r.width, h: r.height };
            """
        )
        if clicked and clicked.get("w", 0) > 0:
            x, y = int(clicked["x"]), int(clicked["y"])
            target = driver.get_element_at_point(x, y)
            if target is not None:
                target.click()
    except Exception:
        pass
    finally:
        # Keep human mode ON for the rest of the session (Turnstile scores cursor).
        try:
            driver.enable_human_mode()
        except Exception:
            pass


def _has_turnstile_widget(driver) -> bool:
    try:
        res = driver.run_js(
            """
            return !!(
              document.querySelector('[name="cf-turnstile-response"]') ||
              document.querySelector('iframe[src*="challenges.cloudflare.com"]') ||
              document.querySelector('.cf-turnstile')
            );
            """
        )
        return res is True
    except Exception:
        return False


def _human_settle_before_cf_click(driver, seconds: float = None) -> None:
    """Pauses and moves the mouse naturally BEFORE clicking a Turnstile box.

    Clicking immediately after DOM load (~0.5s) is a major Turnstile bot signal.
    Adding a ~5s settle window raised fresh-session pass rate from flaky to 3/3.
    """
    if seconds is None:
        seconds = float(os.getenv("BOTASAURUS_CF_SETTLE_SECONDS", "5"))
    time.sleep(seconds)
    import random
    for _ in range(3):
        try:
            driver.move_mouse_to_point(random.randint(250, 950), random.randint(180, 550))
        except Exception:
            break
        time.sleep(random.uniform(0.3, 0.6))


def _run_cf_solver_bounded(driver, budget_sec: float = 35.0) -> None:
    """Runs Botasaurus's CF solver without ever letting its internal waits hang us.

    `solve_full_cf` loops forever if title is 'Just a moment...' but no Turnstile
    iframe ever renders. Running it on a daemon thread with a join budget keeps
    job-application threads responsive; if a pass times out we return control to
    the caller, which reloads (and ultimately closes this driver in `finally`).
    """
    import threading

    t = threading.Thread(target=_safe_detect_and_bypass, args=(driver,), daemon=True)
    t.start()
    t.join(timeout=budget_sec)
    if t.is_alive():
        # Do NOT touch this driver from another thread while a solver call is
        # still blocked on CDP. Let the caller close the driver in `finally`.
        print("[Botasaurus] CF solver pass exceeded time budget; stopping this browser run.")
        return False
    return True


def _safe_detect_and_bypass(driver) -> None:
    try:
        driver.detect_and_bypass_cloudflare()
    except CloudflareDetectionException as e:
        print(f"[Botasaurus] CF solver retry: {str(e)[:120]}")
    except Exception as e:
        print(f"[Botasaurus] CF solver notice: {str(e)[:120]}")


def _force_close_driver(driver, timeout: float = 6.0) -> None:
    """Closes a Botasaurus driver without ever blocking indefinitely.

    If a CF solver thread is stuck on a CDP call, `driver.close()` can itself
    hang on the same socket. Run it in a daemon thread; on timeout terminate the
    Chrome OS process directly so the socket breaks and the worker exits.
    """
    import threading
    done = threading.Event()

    def _close():
        try:
            driver.close()
        except Exception:
            pass
        finally:
            done.set()

    t = threading.Thread(target=_close, daemon=True, name="bota-driver-close")
    t.start()
    if done.wait(timeout):
        return
    print("[Botasaurus] driver.close() stalled; terminating Chrome process directly.")
    try:
        browser = getattr(driver, "_browser", None)
        proc = getattr(browser, "_process", None)
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    except Exception:
        pass


def _wait_js_auto_challenge(driver, max_wait: float = 14.0) -> bool:
    """Waits for non-interactive Cloudflare JS challenge to self-clear.

    Returns True once Cloudflare is no longer detected, False on timeout.
    """
    waited = 0.0
    while waited < max_wait and is_cloudflare_blocked(driver):
        time.sleep(1.0)
        waited += 1.0
        try:
            # Small activity keeps the renderer awake without clicking random things
            driver.run_js("window.scrollBy(0, 3); window.scrollBy(0, -3);")
        except Exception:
            pass
    return not is_cloudflare_blocked(driver)


def open_with_cloudflare_bypass(driver, url: str, timeout: int = None) -> dict:
    """Navigates to `url` in Botasaurus and works until Cloudflare clears.

    Uses Google-referrer navigation plus Botasaurus's built-in `bypass_cloudflare`
    and `detect_and_bypass_cloudflare` solvers.
    """
    if timeout is None:
        timeout = int(os.getenv("BOTASAURUS_TIMEOUT", "60"))

    # Step 0: drop stale CF failure-cookie counters from previous runs so a
    # previously poisoned profile doesn't get auto-rejected on arrival.
    _purge_cf_retry_cookies(driver)

    # Step 1: Google-referrer navigation WITHOUT auto-bypass so `initially_challenged`
    # measures the real arrival state and our bounded loop below runs (and reports)
    # the solve explicitly. Fallback to direct navigation on error.
    navigated = False
    try:
        driver.google_get(url, bypass_cloudflare=False, timeout=timeout)
        navigated = True
    except Exception as e:
        print(f"[Botasaurus] Google-referrer navigation note: {str(e)[:140]}")
        try:
            driver.get(url, timeout=timeout)
            navigated = True
        except Exception as e2:
            print(f"[Botasaurus] Direct navigation failed: {str(e2)[:140]}")

    final_url = url
    try:
        _u = driver.current_url
        if isinstance(_u, str) and _u:
            final_url = _u
    except Exception:
        pass

    if is_network_error_page(final_url, ""):
        print(f"[Botasaurus] ⛔ Network/proxy error page ({final_url}) — rotating proxy immediately.")
        return {
            "ok": False, "bypassed": False, "was_challenged": False,
            "cloudflare_blocked": False, "waf_block": None, "network_error": True,
            "final_url": final_url,
        }

    if is_akamai_denied(driver):
        print(f"[Botasaurus] ⛔ Akamai IP/ASN block ('Access Denied') at {url} — solver skipped, proxy rotation needed.")
        return {
            "ok": False, "bypassed": False, "was_challenged": False,
            "cloudflare_blocked": False, "waf_block": "akamai", "network_error": False,
            "final_url": final_url,
        }

    initially_challenged = is_cloudflare_blocked(driver)
    if initially_challenged:
        try:
            _t = driver.title
        except Exception:
            _t = ""
        print(f"[Botasaurus] 🛡️ Cloudflare challenge detected at {url} ({_t!r}). Solving...")

    deadline = time.time() + max(20, min(timeout, 180))
    solver_timed_out = False
    while time.time() < deadline and is_cloudflare_blocked(driver):
        # Let CF settle briefly (human mode is ON, so moves use curved trajectories).
        time.sleep(4.0)
        import random
        for _ in range(2):
            try:
                driver.move_mouse_to_point(random.randint(200, 800), random.randint(200, 500))
            except Exception:
                break
            time.sleep(random.uniform(0.3, 0.6))
        if not is_cloudflare_blocked(driver):
            break

        _purge_cf_retry_cookies(driver)
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        solver_finished = _run_cf_solver_bounded(driver, budget_sec=min(30.0, max(10.0, remaining)))
        if not solver_finished:
            # Solver daemon thread is still blocked on CDP — do NOT touch driver
            # from this thread (concurrent CDP calls can corrupt the session).
            solver_timed_out = True
            break
        if not is_cloudflare_blocked(driver):
            break

        # Failed pass: click a visible Turnstile box once and reload the URL so
        # Cloudflare issues a fresh challenge widget with a clean token state.
        remaining = deadline - time.time()
        if remaining > 14 and _has_turnstile_widget(driver):
            _try_click_turnstile_widget(driver)
            time.sleep(3.0)
        remaining = deadline - time.time()
        if remaining > 12:
            try:
                driver.get(url, timeout=min(20, max(8, int(remaining - 6))))
            except Exception:
                pass

    if solver_timed_out:
        return {
            "ok": False, "bypassed": False, "was_challenged": initially_challenged,
            "cloudflare_blocked": True, "waf_block": None, "network_error": False,
            "timed_out": True, "final_url": url,
        }

    blocked = is_cloudflare_blocked(driver)
    try:
        _u = driver.current_url
        if isinstance(_u, str) and _u:
            final_url = _u
    except Exception:
        pass

    waf = "akamai" if is_akamai_denied(driver) else None
    net_err = is_network_error_page(final_url, "")
    ok = bool(navigated and not blocked and not waf and not net_err)
    return {
        "ok": ok,
        "bypassed": bool(initially_challenged and ok),
        "was_challenged": initially_challenged,
        "cloudflare_blocked": blocked,
        "waf_block": waf,
        "network_error": net_err,
        "final_url": final_url,
    }


# ---------------------------------------------------------------------------
# Cookie bridge: Botasaurus -> Playwright
# ---------------------------------------------------------------------------

def _same_site_for_playwright(raw) -> str:
    mapping = {
        "strict": "Strict",
        "lax": "Lax",
        "none": "None",
        "no_restriction": "None",
        "unspecified": "Lax",
    }
    return mapping.get(str(raw or "Lax").lower(), "Lax")


def cookies_for_playwright(raw_cookies, fallback_url: str = None, target_url: str = None) -> list:
    """Converts CDP/Botasaurus cookie dicts to Playwright `add_cookies` format.

    When `target_url` is given, only cookies whose domain covers the target host
    are kept so unrelated profile cookies don't get pushed into Playwright.

    Note: `cf_clearance` is bound to IP AND User-Agent. Callers must apply
    `user_agent` via CDP override (and exit from the same IP) when reusing them.
    """
    from urllib.parse import urlparse

    target_host = ""
    if target_url:
        target_host = (urlparse(target_url).hostname or "").lower()

    out = []
    for c in raw_cookies or []:
        name = c.get("name")
        value = c.get("value")
        if not name or value is None:
            continue
        domain = c.get("domain")
        if target_host and domain:
            dom_clean = domain.lstrip(".").lower()
            if target_host != dom_clean and not target_host.endswith("." + dom_clean):
                continue
        same_site = _same_site_for_playwright(c.get("sameSite"))
        item = {
            "name": str(name),
            "value": str(value),
            "path": c.get("path") or "/",
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", False)) or same_site == "None",
            "sameSite": same_site,
        }
        if domain:
            item["domain"] = domain
        elif fallback_url:
            item["url"] = fallback_url
        else:
            continue
        expires = c.get("expires")
        if expires and not c.get("session"):
            try:
                exp_val = float(expires)
            except (TypeError, ValueError):
                exp_val = 0.0
            # Skip already-expired cookies (Playwright rejects/drops them) and omit
            # non-positive expires (session-cookie sentinel values like -1).
            if exp_val > 0:
                if exp_val < time.time():
                    continue
                item["expires"] = exp_val
        out.append(item)
    return out


def bypass_cloudflare_for_playwright(job_url: str, timeout: int = None, headless: bool = None) -> dict:
    """Clears Cloudflare for a URL and returns Playwright cookies + User-Agent.

    Multi-engine chain (configurable via CF_ENGINE_ORDER, default
    `botasaurus,patchright,camoucat,twocaptcha`):
      1. Botasaurus anti-detect Chrome — best at full-page managed CF challenges.
      2. Patchright (patched Playwright, no CDP leaks) — fallback + embedded Turnstile.
      3. Camoucat/Camoufox (anti-detect Firefox) — fallback with different TLS/OS fingerprint.
      4. 2captcha (optional, only when TWOCAPTCHA_API_KEY is set) — paid Turnstile
         solver whose token is fed into Cloudflare's own callback.

    Never raises — always returns a dict with `success: bool` and `engine` name.
    """
    engines = [
        e.strip().lower()
        for e in os.getenv(
            "CF_ENGINE_ORDER", "botasaurus,patchright,camoucat,twocaptcha"
        ).split(",")
        if e.strip()
    ]
    # Alias common spellings (capsolver/2captcha/nocaptchaai all feed the paid Turnstile slot)
    engines = list(dict.fromkeys(
        "camoucat" if e in ("camoufox", "camoucat")
        else ("twocaptcha" if e in ("twocaptcha", "2captcha", "capsolver", "nocaptchaai", "nocaptcha", "ncai") else e)
        for e in engines
    ))

    from proxy_rotator import ProxyRotator

    rotator = ProxyRotator()
    include_direct = _env_flag("PROXY_TRY_DIRECT_FIRST", True)
    proxy_candidates = rotator.next_candidates(job_url, include_direct_first=include_direct)
    if not proxy_candidates:
        proxy_candidates = [None]

    attempts_log = []
    last_result = None
    last_stop_reason = "blocked"

    def _run_engine_chain_for_proxy(cand_proxy):
        nonlocal last_result, last_stop_reason
        last_stop_reason = "blocked"
        for eng in engines:
            if eng == "botasaurus":
                if not _env_flag("BOTASAURUS_CF_BYPASS", True) or not BOTASAURUS_AVAILABLE:
                    continue
                res = _bypass_with_botasaurus(job_url, timeout=timeout, headless=headless, proxy=cand_proxy)
                res["engine"] = "botasaurus"
            elif eng == "patchright":
                if not _env_flag("PATCHRIGHT_CF_BYPASS", True) or not PATCHRIGHT_AVAILABLE:
                    continue
                res = _bypass_with_patchright(job_url, timeout=timeout or 45, proxy=cand_proxy)
                res["engine"] = "patchright"
            elif eng == "camoucat":
                if not _env_flag("CAMOUCAT_CF_BYPASS", True) or not CAMOUCAT_AVAILABLE:
                    continue
                res = _bypass_with_camoucat(job_url, timeout=timeout or 45, proxy=cand_proxy)
                res["engine"] = "camoucat"
            elif eng == "twocaptcha":
                # _paid_turnstile_provider() already honors per-provider flags:
                # TWOCAPTCHA_CF_BYPASS, CAPSOLVER_CF_BYPASS, NOCAPTCHAAI_CF_BYPASS.
                if not _paid_turnstile_provider():
                    continue
                try:
                    _tc_timeout = max(
                        int(timeout or 0),
                        int(os.getenv("TWOCAPTCHA_TIMEOUT", "75")),
                    )
                except ValueError:
                    _tc_timeout = 75
                res = _bypass_with_twocaptcha(job_url, timeout=_tc_timeout, proxy=cand_proxy)
                res["engine"] = res.get("engine") or "twocaptcha"
            else:
                continue

            last_result = res
            if res.get("success"):
                return res
            if res.get("waf_block"):
                # Pure IP-level block: changing browser engine on same IP is futile.
                last_stop_reason = f"{eng}: Akamai IP block"
                return None
            if res.get("proxy_error"):
                # Proxy connection failed: switching browser engines on the same
                # dead proxy won't help — rotate to the next proxy immediately.
                last_stop_reason = f"{eng}: proxy/network unreachable"
                return None
        return None

    for idx, cand_proxy in enumerate(proxy_candidates):
        tag = "direct" if cand_proxy is None else f"proxy#{idx + 1}"
        res = _run_engine_chain_for_proxy(cand_proxy)
        if res and res.get("success"):
            res["proxy_used"] = bool(cand_proxy)
            res["proxy_url"] = cand_proxy or ""  # "" = direct egress
            if attempts_log:
                res["message"] = f"{res.get('message', 'Cleared')} [prior attempts: {'; '.join(attempts_log)}]"
            return res
        rotator.mark_failed(job_url, cand_proxy)
        attempts_log.append(f"{tag}: {last_stop_reason}")

    # Optional opt-in public proxy discovery (useful on unrestricted networks).
    if _env_flag("AUTO_FETCH_FREE_PROXIES", False) and (not last_result or not last_result.get("success")):
        print("[Botasaurus Bridge] AUTO_FETCH_FREE_PROXIES=1 — fetching & validating public proxies...")
        fresh = rotator.refresh_with_public_proxies(job_url, max_validate=800, keep=3)
        for fp in fresh:
            res = _run_engine_chain_for_proxy(fp)
            if res and res.get("success"):
                res["proxy_used"] = True
                res["proxy_url"] = fp
                return res
            rotator.mark_failed(job_url, fp)

    if last_result is not None:
        last_result["message"] = (
            f"{last_result.get('message', 'All Cloudflare/WAF bypass engines failed')} "
            f"(tried: {' -> '.join(attempts_log)}). "
            "On a datacenter-IP block (e.g. Akamai Access Denied), supply residential proxies in BOTASAURUS_PROXY "
            "(comma-separated list supported) or PROXY_LIST_FILE."
        )
        return last_result

    return {
        "success": False, "cookies": [], "user_agent": "", "engine": None,
        "message": (
            "No Cloudflare bypass engines enabled/available "
            f"(botasaurus={BOTASAURUS_AVAILABLE}, patchright={PATCHRIGHT_AVAILABLE}, "
            f"camoucat={CAMOUCAT_AVAILABLE}, "
            f"twocaptcha={bool(_paid_turnstile_provider())}, "
            f"paid_provider={_paid_turnstile_provider() or 'none'}"
        ),
    }


def is_live_x_display(display: str = None) -> bool:
    """Returns True only if a real X server accepts connections on `display`.

    Containers often pre-set `DISPLAY=:0` with a stale socket file and no server.
    """
    import socket
    display = display if display is not None else os.environ.get("DISPLAY", "")
    if not display or not display.startswith(":"):
        return False
    num = display[1:].split(".")[0]
    sock_path = f"/tmp/.X11-unix/X{num}"
    if not os.path.exists(sock_path):
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(sock_path)
        return True
    except Exception:
        return False
    finally:
        s.close()


class ensure_xvfb_display:
    """Context manager that starts a temporary Xvfb display if DISPLAY is unset.

    Needed for headful Patchright runs (Playwright does not auto-start Xvfb).
    Cleans up the Xvfb process and restores os.environ['DISPLAY'] on exit.
    """

    def __init__(self):
        self.proc = None
        self.display_num = None
        self.old_display = None

    def __enter__(self):
        import shutil
        self.old_display = os.environ.get("DISPLAY")
        if is_live_x_display(self.old_display):
            return self.old_display
        xvfb_bin = shutil.which("Xvfb")
        if not xvfb_bin or not sys.platform.startswith("linux"):
            return self.old_display
        for num in range(95, 120):
            if (not os.path.exists(f"/tmp/.X11-unix/X{num}")) and (not os.path.exists(f"/tmp/.X{num}-lock")):
                self.display_num = num
                break
        if self.display_num is None:
            return self.old_display
        disp = f":{self.display_num}"
        try:
            self.proc = subprocess.Popen(
                [xvfb_bin, disp, "-screen", "0", "1920x1080x24", "-ac", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            os.environ["DISPLAY"] = disp
            deadline = time.time() + 5
            while time.time() < deadline and not is_live_x_display(disp):
                time.sleep(0.1)
            if not is_live_x_display(disp):
                self.proc.terminate()
                self.proc = None
                os.environ.pop("DISPLAY", None)
            return os.environ.get("DISPLAY")
        except Exception:
            self.proc = None
        return os.environ.get("DISPLAY")

    def __exit__(self, exc_type, exc, tb):
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        if self.old_display is None:
            os.environ.pop("DISPLAY", None)
        else:
            os.environ["DISPLAY"] = self.old_display


def _is_cf_page_pw(title: str, body: str) -> bool:
    t = (title or "").lower()
    b = (body or "")[:600].lower()
    if t.startswith("just a moment"):
        return True
    return ("verify you are human" in b or "security verification" in b) and "cloudflare" in b


def _run_engine_in_thread(fn, job_url: str, timeout: int, label: str, proxy: str = None) -> dict:
    """Runs a fallback engine in a clean daemon thread with a hard time cap.

    Why: `main.py` calls this bridge from INSIDE its own `sync_playwright()` block.
    Camoucat uses `playwright.sync_api` which refuses to start a second sync driver
    on a thread whose asyncio loop is already running. A fresh thread has its own
    loop, avoiding the collision and bounding runaway waits. On timeout we signal
    `stop_event` so the worker still closes its browser instead of leaking it.
    """
    import threading
    holder = {}
    stop_event = threading.Event()

    def _run():
        try:
            holder["res"] = fn(job_url, timeout=timeout, proxy=proxy, stop_event=stop_event)
        except Exception as e:
            holder["err"] = f"{type(e).__name__}: {str(e)[:160]}"

    th = threading.Thread(target=_run, daemon=True, name=f"cf-{label}-bridge")
    th.start()
    th.join(timeout=timeout + 35)
    if th.is_alive():
        stop_event.set()
        # Give the worker a brief grace period to close its browser cleanly.
        th.join(timeout=8)
        return {
            "success": False, "bypassed": False, "cookies": [], "user_agent": "",
            "message": f"{label} fallback exceeded hard time budget ({timeout + 35}s)",
        }
    if "err" in holder:
        return {"success": False, "bypassed": False, "cookies": [], "user_agent": "", "message": f"{label} fallback error: {holder['err']}"}
    return holder.get("res") or {"success": False, "bypassed": False, "cookies": [], "user_agent": "", "message": f"{label} returned no result"}


def _pw_wait_loop(page, job_url: str, timeout: int, t0: float, stop_event) -> dict:
    """Shared Cloudflare wait/solve loop for Playwright-API engines (Patchright, Camoucat).

    Distinguishes real clearance from Akamai edge denies and network error pages,
    and tracks whether a challenge was actually shown on arrival.
    """
    import threading
    if stop_event is None:
        stop_event = threading.Event()

    try:
        page.wait_for_timeout(2000)  # brief settle for non-interactive JS challenge
    except Exception:
        pass

    def snap():
        title, body, final_url = "", "", job_url
        try:
            title = page.title() or ""
        except Exception:
            pass
        try:
            body = page.locator("body").inner_text(timeout=3000) or ""
        except Exception:
            pass
        try:
            final_url = page.url or job_url
        except Exception:
            pass
        return title, body, final_url

    title, body, final_url = snap()
    # Allow CF title/DOM to finish painting before deciding whether challenged.
    if not _is_cf_page_pw(title, body) and not is_akamai_denied_text(title, body) and not is_network_error_page(final_url, body):
        page.wait_for_timeout(1500)
        title, body, final_url = snap()

    initially_challenged = _is_cf_page_pw(title, body)
    deadline = t0 + timeout
    last_click = 0.0
    ok = False

    while time.time() < deadline and not stop_event.is_set():
        title, body, final_url = snap()
        if is_akamai_denied_text(title, body):
            return {
                "success": False, "bypassed": False, "was_challenged": False,
                "cloudflare_blocked": False, "waf_block": "akamai", "proxy_error": False,
                "cookies": [], "user_agent": "", "final_url": final_url,
                "message": "Akamai edge IP block (Access Denied) — proxy rotation needed",
            }
        if is_network_error_page(final_url, body):
            return {
                "success": False, "bypassed": False, "was_challenged": initially_challenged,
                "cloudflare_blocked": False, "waf_block": None, "proxy_error": True,
                "cookies": [], "user_agent": "", "final_url": final_url,
                "message": f"Network/proxy error page reached ({final_url}) — proxy rotation needed",
            }
        if not _is_cf_page_pw(title, body):
            ok = True
            break
        now = time.time()
        if now - last_click >= 7:
            try:
                page.bring_to_front()
            except Exception:
                pass
            try:
                page.mouse.move(400, 300, steps=12)
            except Exception:
                pass
            try:
                host = page.locator('input[name="cf-turnstile-response"], div.cf-turnstile').first
                if host.count() > 0:
                    bb = host.bounding_box()
                    if bb and bb["width"] > 40:
                        page.mouse.click(bb["x"] + 28, bb["y"] + max(20, bb["height"] / 2))
            except Exception:
                pass
            for f in page.frames:
                if "challenges.cloudflare.com" in (f.url or ""):
                    try:
                        bb = f.frame_element().bounding_box()
                        if bb and bb["width"] > 40:
                            page.mouse.move(bb["x"] + 14, bb["y"] + bb["height"] / 2, steps=6)
                            page.mouse.click(bb["x"] + 28, bb["y"] + bb["height"] / 2)
                    except Exception:
                        pass
            last_click = now
        page.wait_for_timeout(1800)

    return {
        "ok": ok, "was_challenged": initially_challenged, "final_url": final_url,
    }


def _bypass_with_patchright(job_url: str, timeout: int = 45, proxy: str = None, stop_event=None) -> dict:
    """Thread-isolated wrapper for the Patchright fallback bridge."""
    return _run_engine_in_thread(_patchright_worker, job_url, timeout, "Patchright", proxy=proxy)


def _patchright_worker(job_url: str, timeout: int = 45, proxy: str = None, stop_event=None) -> dict:
    """Fallback Cloudflare bypass using Patchright headful Chrome under Xvfb."""
    import shutil
    t0 = time.time()
    chrome_bin = os.getenv("PLAYWRIGHT_CHROME_PATH") or shutil.which("google-chrome") or None
    try:
        with ensure_xvfb_display():
            with _patchright_sync_playwright() as p:
                launch_kwargs = dict(
                    headless=False,
                    args=[
                        "--no-sandbox", "--disable-setuid-sandbox",
                        "--disable-blink-features=AutomationControlled",
                        "--enable-unsafe-swiftshader", "--use-gl=angle",
                        "--use-angle=swiftshader", "--ignore-gpu-blocklist", "--enable-webgl",
                        "--window-size=1920,1080",
                    ],
                )
                if chrome_bin:
                    launch_kwargs["executable_path"] = chrome_bin
                if proxy:
                    from proxy_rotator import split_proxy_for_browser
                    _, proxy_pw = split_proxy_for_browser(proxy)
                    if proxy_pw:
                        launch_kwargs["proxy"] = proxy_pw
                import tempfile
                _tmp_prof = tempfile.mkdtemp(prefix="patchright_cf_prof_")
                ctx = None
                try:
                    ctx_kwargs = {
                        "viewport": {"width": 1920, "height": 1080},
                        "locale": "en-US",
                        "ignore_https_errors": True,
                    }
                    try:
                        from browser_fingerprint import (
                            generate_browser_fingerprint,
                            fingerprint_playwright_kwargs,
                        )
                        _fp = generate_browser_fingerprint(chrome_path=chrome_bin)
                        if _fp:
                            ctx_kwargs.update(fingerprint_playwright_kwargs(_fp))
                    except Exception:
                        pass
                    # Persistent context is required so unpacked MV3 content scripts
                    # (our Turnstile screenX/screenY patcher) run inside CF iframes.
                    _pw_ctx_kwargs = dict(launch_kwargs)
                    _pw_ctx_kwargs.update(ctx_kwargs)
                    ctx = p.chromium.launch_persistent_context(_tmp_prof, **_pw_ctx_kwargs)
                    try:
                        from turnstile_patch import load_for_playwright_context
                        load_for_playwright_context(ctx)
                    except Exception:
                        pass
                    page = ctx.new_page()
                    ua = page.evaluate("navigator.userAgent")
                    goto_ms = int(min(30000, max(5000, (timeout - 5) * 1000)))
                    try:
                        page.goto(job_url, wait_until="domcontentloaded", timeout=goto_ms)
                    except Exception as e:
                        print(f"[Patchright Bridge] Initial goto note: {str(e)[:100]}")
                    loop_res = _pw_wait_loop(page, job_url, timeout, t0, stop_event)
                    if loop_res.get("waf_block") or loop_res.get("proxy_error"):
                        loop_res["duration_seconds"] = int(time.time() - t0)
                        return loop_res
                    ok = loop_res["ok"]
                    initially_challenged = loop_res["was_challenged"]
                    final_url = loop_res["final_url"]
                    raw_cookies = ctx.cookies()
                    cookies = cookies_for_playwright(raw_cookies, fallback_url=final_url, target_url=job_url)
                    return {
                        "success": ok, "bypassed": bool(initially_challenged and ok),
                        "was_challenged": initially_challenged, "cloudflare_blocked": not ok,
                        "waf_block": None, "cookies": cookies, "user_agent": ua, "final_url": final_url,
                        "duration_seconds": int(time.time() - t0),
                        "message": (
                            ("Cloudflare cleared via Patchright" if initially_challenged else "Target page loaded via Patchright (no challenge)")
                            if ok else "Cloudflare not cleared by Patchright"
                        ),
                    }
                finally:
                    if ctx is not None:
                        try:
                            ctx.close()
                        except Exception:
                            pass
                    try:
                        shutil.rmtree(_tmp_prof, ignore_errors=True)
                    except Exception:
                        pass
    except Exception as e:
        return {
            "success": False, "bypassed": False, "cookies": [], "user_agent": "",
            "duration_seconds": int(time.time() - t0),
            "message": f"Patchright bridge error: {str(e)[:180]}",
        }


def _bypass_with_camoucat(job_url: str, timeout: int = 45, proxy: str = None, stop_event=None) -> dict:
    """Thread-isolated wrapper for the Camoucat fallback bridge."""
    return _run_engine_in_thread(_camoucat_worker, job_url, timeout, "Camoucat", proxy=proxy)


def _camoucat_worker(job_url: str, timeout: int = 45, proxy: str = None, stop_event=None) -> dict:
    """Last-resort Cloudflare bypass using Camoucat/Camoufox anti-detect Firefox."""
    t0 = time.time()
    prefs = {"security.enterprise_roots.enabled": True}
    from proxy_rotator import split_proxy_for_browser
    _, proxy_dict = split_proxy_for_browser(proxy) if proxy else (None, None)
    try:
        launch_kw = dict(
            headless="virtual" if sys.platform.startswith("linux") else False,
            humanize=True, os="linux" if sys.platform.startswith("linux") else "windows",
            block_webrtc=True, locale="en-US", window=(1920, 1080),
            firefox_user_prefs=prefs,
        )
        if proxy_dict:
            launch_kw["proxy"] = proxy_dict
        with _Camoucat(**launch_kw) as browser:
            ctx = browser.new_context(ignore_https_errors=True)
            page = ctx.new_page()
            ua = page.evaluate("navigator.userAgent")
            goto_ms = int(min(30000, max(5000, (timeout - 5) * 1000)))
            try:
                page.goto(job_url, wait_until="domcontentloaded", timeout=goto_ms)
            except Exception as e:
                print(f"[Camoucat Bridge] Initial goto note: {str(e)[:100]}")
            loop_res = _pw_wait_loop(page, job_url, timeout, t0, stop_event)
            if loop_res.get("waf_block") or loop_res.get("proxy_error"):
                loop_res["duration_seconds"] = int(time.time() - t0)
                return loop_res
            ok = loop_res["ok"]
            initially_challenged = loop_res["was_challenged"]
            final_url = loop_res["final_url"]
            raw_cookies = ctx.cookies()
            cookies = cookies_for_playwright(raw_cookies, fallback_url=final_url, target_url=job_url)
            return {
                "success": ok, "bypassed": bool(initially_challenged and ok),
                "was_challenged": initially_challenged, "cloudflare_blocked": not ok,
                "waf_block": None, "cookies": cookies, "user_agent": ua, "final_url": final_url,
                "duration_seconds": int(time.time() - t0),
                "message": (
                    (("Cloudflare cleared via Camoucat (note: Firefox cookies work best in Camoucat itself)"
                      if initially_challenged else "Target page loaded via Camoucat (no challenge)"))
                    if ok else "Cloudflare not cleared by Camoucat"
                ),
            }
    except Exception as e:
        return {
            "success": False, "bypassed": False, "cookies": [], "user_agent": "",
            "duration_seconds": int(time.time() - t0),
            "message": f"Camoucat bridge error: {str(e)[:180]}",
        }


def _twocaptcha_api_key() -> str:
    return (os.getenv("TWOCAPTCHA_API_KEY") or os.getenv("APIKEY_2CAPTCHA") or "").strip()


def _paid_turnstile_provider():
    """Return '2captcha', 'capsolver' or 'nocaptchaai' when usable for Turnstile.

    NoCaptcha AI Turnstile is wallet-billed ($0.0005/solve) outside subscription
    plan credits per official docs, so it is opt-in via NOCAPTCHAAI_CF_BYPASS=1.
    """
    import solver_providers

    tc_ok = (
        _env_flag("TWOCAPTCHA_CF_BYPASS", True)
        and TWOCAPTCHA_AVAILABLE
        and bool(_twocaptcha_api_key())
    )
    cs_ok = _env_flag("CAPSOLVER_CF_BYPASS", True) and bool(solver_providers.cs_api_key())
    nc_ok = _env_flag("NOCAPTCHAAI_CF_BYPASS", False) and bool(solver_providers.nc_api_key())
    pref = solver_providers.requested_provider()
    if pref == "2captcha":
        return "2captcha" if tc_ok else None
    if pref == "capsolver":
        return "capsolver" if cs_ok else ("2captcha" if tc_ok else None)
    if pref == "nocaptchaai":
        return "nocaptchaai" if nc_ok else None
    if tc_ok:
        return "2captcha"
    if cs_ok:
        return "capsolver"
    return "nocaptchaai" if nc_ok else None


def _solve_twocaptcha_turnstile(params: dict, timeout: float = 90.0, provider: str = None) -> str:
    """Solves a Turnstile challenge through the paid provider and returns the token."""
    prov = provider or _paid_turnstile_provider() or "2captcha"
    if prov == "capsolver":
        import solver_providers
        token = solver_providers.solve_capsolver_turnstile(params, timeout=timeout)
        return token
    if prov == "nocaptchaai":
        import solver_providers
        return solver_providers.solve_nocaptchaai_turnstile(params, timeout=timeout)

    api_key = _twocaptcha_api_key()
    if not api_key:
        raise RuntimeError("TWOCAPTCHA_API_KEY not configured")
    if _TwoCaptcha is None:
        raise RuntimeError("2captcha-python is not installed")
    solver = _TwoCaptcha(api_key, defaultTimeout=max(30, int(timeout)))
    kwargs = {"sitekey": params["sitekey"], "url": params["pageurl"]}
    if params.get("action"):
        kwargs["action"] = params["action"]
    if params.get("data"):
        kwargs["data"] = params["data"]
    if params.get("pagedata"):
        kwargs["pagedata"] = params["pagedata"]
    if params.get("userAgent"):
        kwargs["useragent"] = params["userAgent"]
    result = solver.turnstile(**kwargs)
    token = result.get("code") if isinstance(result, dict) else (str(result) if result else "")
    if not token:
        raise RuntimeError("2captcha returned no token")
    return token


def _bypass_with_twocaptcha(job_url: str, timeout: int = 75, proxy: str = None, stop_event=None) -> dict:
    """Thread-isolated wrapper for the optional 2captcha Turnstile stage."""
    return _run_engine_in_thread(_twocaptcha_worker, job_url, timeout, "2Captcha", proxy=proxy)


def _twocaptcha_worker(job_url: str, timeout: int = 75, proxy: str = None, stop_event=None) -> dict:
    """Paid last-resort Cloudflare Turnstile solver using 2captcha.

    Intercepts Cloudflare's `turnstile.render` call to capture the real sitekey,
    action, cData/pagedata and callback, requests a token from 2captcha, then
    feeds the token straight back into Cloudflare's callback so `cf_clearance`
    is issued. Only runs when TWOCAPTCHA_API_KEY (or APIKEY_2CAPTCHA) is set.
    """
    import shutil
    import threading

    t0 = time.time()
    deadline = t0 + max(30, int(timeout))
    chrome_bin = os.getenv("PLAYWRIGHT_CHROME_PATH") or shutil.which("google-chrome") or None
    prov = _paid_turnstile_provider()
    if not prov:
        return {
            "success": False, "bypassed": False, "cookies": [], "user_agent": "",
            "message": "Paid Turnstile skipped: TWOCAPTCHA_API_KEY, CAPSOLVER_API_KEY or NOCAPTCHAAI_API_KEY not configured (or disabled)",
        }
    prov_label = {"capsolver": "CapSolver", "nocaptchaai": "NoCaptchaAI"}.get(prov, "2captcha")

    try:
        with ensure_xvfb_display():
            with _patchright_sync_playwright() as p:
                launch_kwargs = dict(
                    headless=False,
                    args=[
                        "--no-sandbox", "--disable-setuid-sandbox",
                        "--disable-blink-features=AutomationControlled",
                        "--enable-unsafe-swiftshader", "--use-gl=angle",
                        "--use-angle=swiftshader", "--ignore-gpu-blocklist", "--enable-webgl",
                        "--window-size=1920,1080",
                    ],
                )
                if chrome_bin:
                    launch_kwargs["executable_path"] = chrome_bin
                if proxy:
                    from proxy_rotator import split_proxy_for_browser
                    _, proxy_pw = split_proxy_for_browser(proxy)
                    if proxy_pw:
                        launch_kwargs["proxy"] = proxy_pw
                b = p.chromium.launch(**launch_kwargs)
                try:
                    ctx_kwargs = {
                        "viewport": {"width": 1920, "height": 1080},
                        "locale": "en-US",
                        "ignore_https_errors": True,
                    }
                    try:
                        from browser_fingerprint import (
                            generate_browser_fingerprint,
                            fingerprint_playwright_kwargs,
                        )
                        _fp = generate_browser_fingerprint(chrome_path=chrome_bin)
                        if _fp:
                            ctx_kwargs.update(fingerprint_playwright_kwargs(_fp))
                    except Exception:
                        pass
                    ctx = b.new_context(**ctx_kwargs)
                    ctx.add_init_script(TWOCAPTCHA_INTERCEPT_JS)
                    page = ctx.new_page()
                    ua = page.evaluate("navigator.userAgent")
                    goto_ms = int(min(30000, max(8000, timeout * 400)))
                    try:
                        page.goto(job_url, wait_until="domcontentloaded", timeout=goto_ms)
                    except Exception as e:
                        print(f"[2Captcha Bridge] Initial goto note: {str(e)[:100]}")

                    def snap():
                        title, body, final_url = "", "", job_url
                        try:
                            title = page.title() or ""
                        except Exception:
                            pass
                        try:
                            body = page.locator("body").inner_text(timeout=3000) or ""
                        except Exception:
                            pass
                        try:
                            final_url = page.url or job_url
                        except Exception:
                            pass
                        return title, body, final_url

                    def _block_result(kind, final_url):
                        return {
                            "success": False, "bypassed": False,
                            "was_challenged": False,
                            "cloudflare_blocked": False,
                            "waf_block": "akamai" if kind == "akamai" else None,
                            "proxy_error": kind == "neterr",
                            "cookies": [], "user_agent": ua, "final_url": final_url,
                            "duration_seconds": int(time.time() - t0),
                            "message": (
                                "Akamai edge IP block (Access Denied) — proxy rotation needed"
                                if kind == "akamai"
                                else f"Network/proxy error page reached ({final_url}) — proxy rotation needed"
                            ),
                        }

                    params = None
                    challenge_seen = False
                    wait_until = min(deadline - 5, t0 + 18)
                    while time.time() < wait_until and not (stop_event and stop_event.is_set()):
                        try:
                            # Patchright defaults page.evaluate to an isolated world;
                            # the interception script lives in the page's main world.
                            params = page.evaluate(
                                "() => window.__cfTurnstileParams",
                                isolated_context=False,
                            )
                        except Exception:
                            params = None
                        if params and params.get("sitekey"):
                            break
                        title, body, final_url = snap()
                        if is_akamai_denied_text(title, body):
                            return _block_result("akamai", final_url)
                        if is_network_error_page(final_url, body):
                            return _block_result("neterr", final_url)
                        if _is_cf_page_pw(title, body):
                            challenge_seen = True
                        elif not params:
                            # Page is clear and no Turnstile widget rendered.
                            cookies = cookies_for_playwright(
                                ctx.cookies(), fallback_url=final_url, target_url=job_url
                            )
                            return {
                                "success": True, "bypassed": False, "was_challenged": False,
                                "cloudflare_blocked": False, "waf_block": None,
                                "cookies": cookies, "user_agent": ua, "final_url": final_url,
                                "duration_seconds": int(time.time() - t0),
                                "message": "Target page loaded via 2Captcha browser (no challenge)",
                            }
                        page.wait_for_timeout(500)

                    if not params or not params.get("sitekey"):
                        # Fallback: extract sitekey from DOM/iframe URL (no callback captured).
                        try:
                            sitekey = page.evaluate(
                                TWOCAPTCHA_EXTRACT_SITEKEY_JS, isolated_context=False
                            )
                        except Exception:
                            sitekey = None
                        if not sitekey:
                            title, body, final_url = snap()
                            if is_akamai_denied_text(title, body):
                                return _block_result("akamai", final_url)
                            if is_network_error_page(final_url, body):
                                return _block_result("neterr", final_url)
                            if not _is_cf_page_pw(title, body) and not challenge_seen:
                                cookies = cookies_for_playwright(
                                    ctx.cookies(), fallback_url=final_url, target_url=job_url
                                )
                                return {
                                    "success": True, "bypassed": False, "was_challenged": False,
                                    "cloudflare_blocked": False, "waf_block": None,
                                    "cookies": cookies, "user_agent": ua, "final_url": final_url,
                                    "duration_seconds": int(time.time() - t0),
                                    "message": "Target page loaded via 2Captcha browser (no challenge)",
                                }
                            return {
                                "success": False, "bypassed": False, "was_challenged": True,
                                "cloudflare_blocked": True, "waf_block": None,
                                "cookies": [], "user_agent": ua, "final_url": final_url,
                                "duration_seconds": int(time.time() - t0),
                                "message": "No Turnstile sitekey found on page for 2captcha",
                            }
                        params = {
                            "sitekey": sitekey,
                            "pageurl": page.url or job_url,
                            "userAgent": ua,
                        }

                    remaining = deadline - time.time()
                    if remaining <= 5:
                        return {
                            "success": False, "bypassed": False, "was_challenged": True,
                            "cloudflare_blocked": True, "waf_block": None,
                            "cookies": [], "user_agent": ua, "final_url": job_url,
                            "duration_seconds": int(time.time() - t0),
                            "message": "2captcha time budget exhausted before solving",
                        }

                    print(f"[2Captcha Bridge] Turnstile sitekey={params.get('sitekey')} — requesting token...")
                    holder = {}

                    def _solve():
                        try:
                            holder["token"] = _solve_twocaptcha_turnstile(params, timeout=remaining, provider=prov)
                            holder["prov"] = prov
                        except Exception as e:
                            holder["err"] = f"{type(e).__name__}: {str(e)[:160]}"

                    th = threading.Thread(target=_solve, daemon=True, name="2captcha-solve")
                    th.start()
                    th.join(timeout=max(10, remaining))
                    if th.is_alive() or "err" in holder or not holder.get("token"):
                        err = holder.get("err") or (
                            "timed out waiting for 2captcha" if th.is_alive() else "no token returned"
                        )
                        return {
                            "success": False, "bypassed": False, "was_challenged": True,
                            "cloudflare_blocked": True, "waf_block": None,
                            "cookies": [], "user_agent": ua, "final_url": job_url,
                            "duration_seconds": int(time.time() - t0),
                            "message": f"2captcha failed: {err}",
                        }

                    token = holder["token"]
                    try:
                        inj = page.evaluate(
                            TWOCAPTCHA_INJECT_TOKEN_JS, token, isolated_context=False
                        )
                    except Exception as e:
                        inj = {"error": str(e)[:120]}
                    print(f"[2Captcha Bridge] Token injected ({inj}). Waiting for clearance...")

                    ok = False
                    final_url = job_url
                    while time.time() < deadline and not (stop_event and stop_event.is_set()):
                        title, body, final_url = snap()
                        if is_akamai_denied_text(title, body):
                            return _block_result("akamai", final_url)
                        if is_network_error_page(final_url, body):
                            return _block_result("neterr", final_url)
                        if not _is_cf_page_pw(title, body):
                            ok = True
                            break
                        page.wait_for_timeout(1200)

                    cookies = cookies_for_playwright(
                        ctx.cookies(), fallback_url=final_url, target_url=job_url
                    )
                    return {
                        "success": ok, "bypassed": bool(ok), "was_challenged": True,
                        "cloudflare_blocked": not ok, "waf_block": None,
                        "engine": holder.get("prov", prov),
                        "paid_provider": holder.get("prov", prov),
                        "cookies": cookies, "user_agent": ua, "final_url": final_url,
                        "duration_seconds": int(time.time() - t0),
                        "message": (
                            f"Cloudflare cleared via {holder.get('prov', prov)}"
                            if ok else f"{holder.get('prov', prov)} token submitted but Cloudflare did not clear"
                        ),
                    }
                finally:
                    b.close()
    except Exception as e:
        return {
            "success": False, "bypassed": False, "cookies": [], "user_agent": "",
            "duration_seconds": int(time.time() - t0),
            "message": f"2Captcha bridge error: {str(e)[:180]}",
        }


def _bypass_with_botasaurus(job_url: str, timeout: int = None, headless: bool = None, proxy: str = None) -> dict:
    """Opens `job_url` with Botasaurus, clears Cloudflare, and returns cookies + UA."""

    import shutil
    import tempfile

    max_attempts = max(1, int(os.getenv("BOTASAURUS_MAX_ATTEMPTS", "2")))
    t0 = time.time()
    last_result = None

    for attempt in range(1, max_attempts + 1):
        driver = None
        tmp_profile = None
        try:
            # Attempt 1 reuses the persistent profile (cached cf_clearance/logins).
            # Later attempts use a fresh clean profile in case the persistent one
            # got flagged by Cloudflare edge scoring. Temp dirs are deleted after.
            if attempt == 1:
                print(f"[Botasaurus Bridge] Launching anti-detect Chrome for Cloudflare bypass: {job_url}")
                driver = create_botasaurus_driver(headless=headless, proxy=proxy if proxy is not None else "")
            else:
                print(f"[Botasaurus Bridge] Retry {attempt}/{max_attempts} with fresh clean profile...")
                tmp_profile = tempfile.mkdtemp(prefix="botasaurus_cf_retry_")
                driver = create_botasaurus_driver(headless=headless, profile_dir=tmp_profile, proxy=proxy if proxy is not None else "")

            # Hard outer bound: run bypass on a worker thread. If Botasaurus's
            # internal CF wait ever stalls beyond budget, close Chrome (which
            # breaks the worker's CDP socket so its thread exits cleanly).
            import threading
            holder = {}
            eff_timeout = timeout if timeout is not None else int(os.getenv("BOTASAURUS_TIMEOUT", "60"))

            def _work():
                try:
                    holder["res"] = open_with_cloudflare_bypass(driver, job_url, timeout=eff_timeout)
                except Exception as work_err:
                    holder["err"] = work_err

            wt = threading.Thread(target=_work, daemon=True)
            wt.start()
            wt.join(timeout=eff_timeout + 25)
            if wt.is_alive():
                print("[Botasaurus Bridge] Hard time budget exceeded; closing browser to stop CF wait.")
                _force_close_driver(driver)
                driver = None
                res = {"ok": False, "bypassed": False, "was_challenged": True, "cloudflare_blocked": True, "final_url": job_url}
            else:
                if "err" in holder:
                    raise holder["err"]
                res = holder["res"]

            if driver is None:
                last_result = {
                    "success": False, "bypassed": False, "was_challenged": True,
                    "cloudflare_blocked": True, "cookies": [], "user_agent": "",
                    "final_url": job_url, "attempt": attempt,
                    "duration_seconds": int(time.time() - t0),
                    "message": "Cloudflare bypass exceeded hard time budget",
                }
                if tmp_profile:
                    shutil.rmtree(tmp_profile, ignore_errors=True)
                continue

            ua = driver.user_agent or ""
            raw_cookies = driver.get_cookies() or []
            cookies = cookies_for_playwright(
                raw_cookies,
                fallback_url=res.get("final_url") or job_url,
                target_url=job_url,
            )
            last_result = {
                "success": bool(res["ok"]),
                "bypassed": bool(res["bypassed"]),
                "was_challenged": bool(res["was_challenged"]),
                "cloudflare_blocked": bool(res["cloudflare_blocked"]),
                "waf_block": res.get("waf_block"),
                "proxy_error": bool(res.get("network_error")),
                "cookies": cookies,
                "user_agent": ua,
                "final_url": res.get("final_url") or job_url,
                "attempt": attempt,
                "duration_seconds": int(time.time() - t0),
                "message": (
                    "Cloudflare cleared via Botasaurus"
                    if res["ok"]
                    else "Cloudflare still blocking after Botasaurus bypass (datacenter IP may be blocked; try BOTASAURUS_PROXY with a residential IP)"
                ),
            }
            print(f"[Botasaurus Bridge] {last_result['message']} ({last_result['duration_seconds']}s, {len(cookies)} cookies)")
            if last_result["success"]:
                return last_result
            if last_result.get("waf_block"):
                # Same blocked IP across retries won't help — hand back immediately for proxy rotation.
                last_result["message"] = "Akamai edge IP block (Access Denied) — rotate to a non-datacenter/residential proxy"
                return last_result
            if last_result.get("proxy_error"):
                last_result["message"] = "Proxy/network unreachable (browser error page) — rotate proxy immediately"
                return last_result
        except Exception as e:
            last_result = {
                "success": False,
                "cookies": [],
                "user_agent": "",
                "message": f"Botasaurus bridge error: {str(e)[:200]}",
            }
        finally:
            if driver is not None:
                _force_close_driver(driver)
            if tmp_profile:
                shutil.rmtree(tmp_profile, ignore_errors=True)

    return last_result or {"success": False, "cookies": [], "user_agent": "", "message": "Botasaurus bypass failed"}


# ---------------------------------------------------------------------------
# Standalone Botasaurus Form Filler
# ---------------------------------------------------------------------------

_FILL_JS = r"""
const filled = [];
const skippedRequired = [];

function metaOf(el) {
  let labelText = '';
  try {
    if (el.labels && el.labels.length) {
      labelText = Array.from(el.labels).map(l => l.innerText || l.textContent || '').join(' ');
    }
  } catch (e) {}
  if (!labelText && el.id) {
    try {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) labelText = l.innerText || l.textContent || '';
    } catch (e) {}
  }
  if (!labelText && el.parentElement) {
    const clone = el.parentElement.cloneNode(true);
    clone.querySelectorAll('input, textarea, select, script, style').forEach(n => n.remove());
    labelText = (clone.textContent || '').slice(0, 120);
  }
  return [
    el.getAttribute('name') || '',
    el.id || '',
    el.getAttribute('placeholder') || '',
    el.getAttribute('autocomplete') || '',
    el.getAttribute('aria-label') || '',
    labelText || ''
  ].join(' ').toLowerCase();
}

function isVisible(el) {
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden') return false;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
}

function classify(meta, tag, type) {
  const has = (...patterns) => patterns.some(p => p.test(meta));
  if (type === 'email' || has(/e-?mail/)) return ['email', profile.email];
  if (has(/first.?name|fname|given.?name/)) return ['first_name', profile.first_name];
  if (has(/last.?name|lname|surname|family.?name/)) return ['last_name', profile.last_name || ''];
  if (has(/full.?name|candidate.?name|applicant.?name|^name\b|\bname$/)) return ['full_name', profile.full_name];
  if (type === 'tel' || has(/phone|mobile|contact.?number|telephone/)) return ['phone', profile.phone];
  if (has(/linkedin/)) return ['linkedin', profile.linkedin];
  if (has(/github/)) return ['github', profile.github];
  if (has(/portfolio|personal.?website|\bwebsite\b/)) return ['portfolio', profile.portfolio];
  if (has(/current.?ctc|current.?salary/)) return ['current_salary', profile.current_salary];
  if (has(/expected.?ctc|expected.?salary|salary.?expectation/)) return ['expected_salary', profile.expected_salary];
  if (has(/notice.?period|availability|joining.?period|how.?soon/)) return ['notice_period', profile.notice_period];
  if (has(/years.?of.?experience|total.?experience|\bexperience\b|work.?experience/)) return ['experience_years', profile.experience_years];
  if (has(/city|current.?location|\blocation\b|\baddress\b/)) return ['location', profile.location || profile.city];
  if (has(/authorized to work|work authorization|legally authorized/)) return ['work_authorization', 'Yes'];
  if (has(/require.*sponsorship|need.*sponsorship|visa sponsorship/)) return ['visa_sponsorship', 'No'];
  if (tag === 'TEXTAREA' && has(/cover.?letter|summary|about|why.*join|about yourself|introduce|message/)) return ['about', profile.about];
  return [null, null];
}

const els = Array.from(document.querySelectorAll('input, textarea, select'));
for (const el of els) {
  const tag = el.tagName;
  const type = (el.getAttribute('type') || 'text').toLowerCase();
  if (CF_TYPES.includes(type)) continue;
  if (!isVisible(el)) continue;
  if (el.disabled || el.readOnly) continue;
  if (el.value && el.value.trim().length > 0) continue;

  const meta = metaOf(el);
  const [fieldKey, rawVal] = classify(meta, tag, type);
  if (!fieldKey || rawVal === null || rawVal === undefined || String(rawVal).trim() === '') {
    if (el.required && tag !== 'SELECT') {
      const shortLabel = (el.getAttribute('aria-label') || el.getAttribute('name') || el.id || meta.slice(0, 50)).trim();
      if (shortLabel) skippedRequired.push(shortLabel);
    }
    continue;
  }

  let val = String(rawVal);
  if (fieldKey === 'experience_years' && type === 'number') {
    const m = val.match(/\d+/);
    val = m ? m[0] : '1';
  }

  if (tag === 'SELECT') {
    const opts = Array.from(el.options || []);
    const target = val.toLowerCase();
    const firstNum = (target.match(/\d+/) || [''])[0];
    let match = opts.find(o => (o.textContent || '').toLowerCase().trim() === target)
      || opts.find(o => target && (o.textContent || '').toLowerCase().includes(target))
      || (firstNum ? opts.find(o => (o.textContent || '').includes(firstNum)) : null)
      || (val.toLowerCase() === 'yes' ? opts.find(o => /^yes\b/i.test(o.textContent || '')) : null)
      || (val.toLowerCase() === 'no' ? opts.find(o => /^no\b/i.test(o.textContent || '')) : null);
    if (!match) continue;
    el.value = match.value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    filled.push({ field: fieldKey, value: (match.textContent || match.value).trim() });
  } else {
    try {
      const proto = tag === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      setter.call(el, val);
    } catch (e) {
      el.value = val;
    }
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.dispatchEvent(new Event('blur', { bubbles: true }));
    filled.push({ field: fieldKey, value: val.slice(0, 80) });
  }
}

return { filled, skippedRequired: Array.from(new Set(skippedRequired)).slice(0, 15) };
""".replace("CF_TYPES", json.dumps(list(CF_IGNORED_INPUT_TYPES)))


def build_fill_script(profile: dict) -> str:
    """Embeds the profile safely for `driver.run_js` (no `args=` kwarg).

    Botasaurus's `run_js(args=...)` serializes JSON inside a single-quoted JS string
    without escaping apostrophes, so a profile value like `O'Brien` breaks with a
    SyntaxError. Embedding via JSON.parse(<double-quoted JS literal>) is immune.
    """
    json_literal = json.dumps(json.dumps(profile or {}, ensure_ascii=True))
    return f"const profile = JSON.parse({json_literal});\n" + _FILL_JS


BOTASAURUS_CAPTCHA_DETECT_JS = """
const el = document.querySelector('.g-recaptcha');
const anchor = document.querySelector('iframe[src*="/recaptcha/"][src*="anchor"], iframe[title="reCAPTCHA"]');
if (el || anchor) {
  let key = el ? el.getAttribute('data-sitekey') : null;
  if (!key && anchor) { const m = (anchor.src || '').match(/[?&]k=([^&]+)/); if (m) key = decodeURIComponent(m[1]); }
  const size = el ? (el.getAttribute('data-size') || '') : '';
  const r = anchor ? anchor.getBoundingClientRect() : (el.getBoundingClientRect());
  return {type: size === 'invisible' ? 'recaptcha_invisible' : 'recaptcha_v2', sitekey: key,
          x: Math.round(r.left + 28), y: Math.round(r.top + r.height / 2),
          visible: size !== 'invisible' && r.width > 0};
}
const h = document.querySelector('.h-captcha[data-sitekey]');
if (h) {
  return {type: 'hcaptcha', sitekey: h.getAttribute('data-sitekey'), x: 0, y: 0, visible: true};
}
return null;
"""

BOTASAURUS_CAPTCHA_TOKEN_JS = """
const sel = 'textarea[name="g-recaptcha-response"], textarea[name="h-captcha-response"], input[name="g-recaptcha-response"]';
for (const t of document.querySelectorAll(sel)) { if (t.value && t.value.length > 20) return t.value; }
return '';
"""


def _botasaurus_inject_token_js(token: str, kind: str) -> str:
    """Build JS statements injecting ``token`` into EXISTING fields only."""
    tok = json.dumps(token)
    return f"""
const tok = {tok};
const names = {json.dumps(['h-captcha-response'] if kind == 'hcaptcha' else ['g-recaptcha-response'])};
let done = false;
names.forEach((n) => {{
  document.querySelectorAll('textarea[name="' + n + '"], input[name="' + n + '"], textarea[id="' + n + '"]').forEach((ta) => {{
    ta.value = tok; ta.innerHTML = tok;
    ta.dispatchEvent(new Event('input', {{bubbles: true}}));
    ta.dispatchEvent(new Event('change', {{bubbles: true}}));
    done = true;
  }});
}});
return done;
"""


def solve_recaptcha_for_botasaurus(driver, timeout: float = 90.0) -> dict:
    """Best-effort reCAPTCHA / hCaptcha handling for Botasaurus's Selenium driver.

    Free checkbox click (coordinate click on the anchor iframe) -> paid 2captcha
    token injection into existing fields when a key is set. Never raises.
    """
    out = {"solved": False, "solver": None, "reason": ""}
    try:
        info = driver.run_js(BOTASAURUS_CAPTCHA_DETECT_JS)
    except Exception as e:
        out["reason"] = f"detect_error: {str(e)[:120]}"
        return out
    if not info or not isinstance(info, dict):
        out["reason"] = "no_captcha"
        return out

    kind = info.get("type") or ""
    try:
        token_now = driver.run_js(BOTASAURUS_CAPTCHA_TOKEN_JS) or ""
        if token_now:
            out.update(solved=True, solver="already_solved")
            return out
    except Exception:
        pass

    if kind == "recaptcha_v2" and info.get("visible"):
        try:
            driver.click_at_point(info["x"], info["y"])
            deadline = time.time() + 5.0
            while time.time() < deadline:
                time.sleep(0.5)
                if driver.run_js(BOTASAURUS_CAPTCHA_TOKEN_JS):
                    out.update(solved=True, solver="human_click")
                    return out
        except Exception as e:
            print(f"[BotasaurusCaptcha] checkbox click note: {str(e)[:100]}")

    try:
        import captcha_solver as cs
    except Exception as e:
        out["reason"] = f"captcha_solver_import_error: {str(e)[:80]}"
        return out

    if not info.get("sitekey"):
        out["reason"] = "no_sitekey_found"
        return out
    if not cs.solver_enabled():
        out["reason"] = "solver_disabled_or_no_api_key"
        return out

    try:
        page_url = driver.run_js("return window.location.href") or ""
    except Exception:
        page_url = ""

    try:
        if kind == "hcaptcha":
            token = cs.solve_hcaptcha(info["sitekey"], page_url, timeout=timeout)
            inject_kind = "hcaptcha"
        else:
            token = cs.solve_recaptcha(
                info["sitekey"], page_url,
                version="v2", invisible=(kind == "recaptcha_invisible"), timeout=timeout,
            )
            inject_kind = "recaptcha_v2"
        ok = bool(driver.run_js(_botasaurus_inject_token_js(token, inject_kind)))
        if ok:
            out.update(solved=True, solver=cs.last_paid_provider_label())
            return out
        out["reason"] = "no_existing_response_field"
        return out
    except Exception as e:
        out["reason"] = f"solver_error: {str(e)[:160]}"
        return out


class BotasaurusJobApplier:
    """Anti-detect job applier powered by Botasaurus (no Gemini key required)."""

    def __init__(
        self,
        profile_path: str = "profile.json",
        resume_path: str = "resume.pdf",
        headless: bool = None,
        dry_run: bool = True,
    ):
        self.profile_path = profile_path
        self.resume_path = os.path.abspath(resume_path)
        self.headless = headless
        self.dry_run = dry_run
        self.profile = self._load_profile()

    def _load_profile(self) -> dict:
        """Loads profile.json and refuses to submit without real core fields.

        Same policy as BrowserUseJobApplier: never submit invented contact details.
        """
        required = ("full_name", "email", "phone")
        profile = {}
        if os.path.exists(self.profile_path):
            try:
                with open(self.profile_path, "r", encoding="utf-8") as f:
                    profile = json.load(f) or {}
            except Exception as e:
                print(f"[BotasaurusApplier] Error loading profile: {e}")
        missing = [k for k in required if not str(profile.get(k, "")).strip()]
        if missing:
            raise FileNotFoundError(
                f"[BotasaurusApplier] {self.profile_path} is missing required field(s): "
                f"{', '.join(missing)}. Fill profile.json with your real details before applying."
            )
        if not profile.get("first_name"):
            parts = str(profile.get("full_name", "")).split()
            profile["first_name"] = parts[0] if parts else profile.get("full_name")
            profile["last_name"] = profile.get("last_name") or (" ".join(parts[1:]) if len(parts) > 1 else "")
        profile.setdefault("last_name", "")
        return profile

    # -- small JS helpers ----------------------------------------------------

    def _page_text(self, driver) -> str:
        try:
            return driver.run_js("return document.body ? document.body.innerText : ''") or ""
        except Exception:
            return ""

    def _dismiss_cookie_banners(self, driver) -> None:
        try:
            driver.run_js(
                """
                const btns = Array.from(document.querySelectorAll('button, a[role="button"], input[type="button"]'));
                const acceptRe = /^(accept all|accept all cookies|accept cookies|accept|i agree|agree|got it)$/i;
                for (const b of btns) {
                  const t = ((b.innerText || b.value || '').trim());
                  if (acceptRe.test(t)) {
                    const r = b.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) { b.click(); break; }
                  }
                }
                return true;
                """
            )
        except Exception:
            pass

    def _click_apply_entry_if_needed(self, driver) -> bool:
        """If no form inputs are visible yet, click an Apply button/link once."""
        try:
            has_form = driver.run_js(
                """
                const els = Array.from(document.querySelectorAll('input, textarea'));
                return els.some(e => {
                  const t = (e.getAttribute('type') || '').toLowerCase();
                  if (['hidden', 'submit', 'button', 'file'].includes(t)) return false;
                  const r = e.getBoundingClientRect();
                  return r.width > 0 && r.height > 0;
                });
                """
            )
            if has_form:
                return False
            clicked = driver.run_js(
                """
                const re = /^(apply now|apply|easy apply|submit application|apply for this job|i'm interested|apply online)$/i;
                const cands = Array.from(document.querySelectorAll('button, a, [role="button"]'));
                for (const el of cands) {
                  const t = (el.innerText || el.textContent || '').trim();
                  if (re.test(t)) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) { el.scrollIntoView({block: 'center'}); el.click(); return t; }
                  }
                }
                return null;
                """
            )
            if clicked:
                time.sleep(4.0)
                return True
        except Exception:
            pass
        return False

    def _upload_resume(self, driver) -> bool:
        if not os.path.exists(self.resume_path):
            return False
        try:
            marked = driver.run_js(
                """
                const files = Array.from(document.querySelectorAll('input[type="file"]'));
                if (!files.length) return false;
                let target = files.find(f => /resume|cv|curriculum/i.test(
                  [f.name, f.id, f.getAttribute('aria-label'), f.parentElement ? f.parentElement.textContent.slice(0,120) : ''].join(' ')
                )) || files[0];
                target.setAttribute('data-bota-resume', '1');
                return true;
                """
            )
            if not marked:
                return False
            el = driver.select('input[data-bota-resume="1"]', wait=3)
            if el is None:
                return False
            el.upload_file(self.resume_path)
            time.sleep(1.5)
            return True
        except Exception as e:
            print(f"[BotasaurusApplier] Resume upload notice: {str(e)[:120]}")
            return False

    def _click_submit(self, driver) -> bool:
        try:
            return bool(driver.run_js(
                """
                const re = /^(submit|submit application|send application|submit my application|apply|apply now|finish|complete application)$/i;
                const btns = Array.from(document.querySelectorAll('button[type="submit"], button, a[role="button"]'));
                for (const b of btns) {
                  const t = (b.innerText || b.textContent || b.value || '').trim();
                  const r = b.getBoundingClientRect();
                  if (r.width > 0 && r.height > 0 && (b.type === 'submit' || re.test(t)) && !b.disabled) {
                    b.scrollIntoView({block: 'center'});
                    b.click();
                    return true;
                  }
                }
                return false;
                """
            ))
        except Exception:
            return False

    def _record_applied_job(self, url: str, role: str, company: str, note: str):
        """Uses main.save_applied_job (file-locked + atomic) and CSV audit log."""
        try:
            from main import save_applied_job
            save_applied_job(url)
        except Exception as e:
            print(f"[BotasaurusApplier] Error updating applied_jobs.json: {e}")

        try:
            # Column order MUST match main.py / dashboard: Date, Job Title, URL, Status, Notes
            csv_file = "applied_jobs_log.csv"
            file_exists = os.path.exists(csv_file)
            with open(csv_file, "a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if not file_exists:
                    writer.writerow(["Date", "Job Title", "URL", "Status", "Notes"])
                writer.writerow([
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    role,
                    url,
                    "Applied",
                    f"{company} — {note}" if company and company != "Company" else note,
                ])
        except Exception as e:
            print(f"[BotasaurusApplier] Error updating applied_jobs_log.csv: {e}")

        try:
            import application_tracker as tracker
            tracker.record_application(
                url, title=role or "", company=company or "",
                source=url, note=note or "",
            )
        except Exception as e:
            print(f"[BotasaurusApplier] Error updating application tracker: {e}")

    # -- public API ----------------------------------------------------------

    def apply_sync(self, job_url: str, job_title: str = None, company: str = None) -> dict:
        """Runs the Botasaurus application. Default `dry_run=True` never submits."""
        if not BOTASAURUS_AVAILABLE:
            return {
                "status": "error",
                "submitted": False,
                "message": f"{BOTASAURUS_INSTALL_HINT}\nImport error: {_IMPORT_ERROR}",
                "job_url": job_url,
            }

        start_time = time.time()
        steps = 0
        os.makedirs("screenshots", exist_ok=True)
        screenshot_path = os.path.abspath(os.path.join("screenshots", f"botasaurus_{int(start_time)}.png"))

        mode = "DRY RUN (will NOT submit)" if self.dry_run else "LIVE APPLY"
        print("\n" + "=" * 60)
        print(f"🛡️ [Botasaurus] {mode} — {company or 'Company'} - {job_title or 'Job'}")
        print(f"🔗 URL: {job_url}")
        print("=" * 60)

        driver = None
        nav_url = job_url
        try:
            from ats_url_resolver import resolve_ats_url, is_enabled as _ats_on
            if _ats_on():
                _resolved = resolve_ats_url(job_url)
                if _resolved and _resolved != job_url:
                    print(f"[Botasaurus] Resolved canonical ATS URL: {job_url[:80]} -> {_resolved[:80]}")
                    nav_url = _resolved
        except Exception:
            nav_url = job_url
        try:
            driver = create_botasaurus_driver(headless=self.headless)
            steps += 1
            nav = open_with_cloudflare_bypass(driver, nav_url)
            steps += 1

            if nav["cloudflare_blocked"]:
                try:
                    driver.save_screenshot(screenshot_path)
                except Exception:
                    pass
                return {
                    "status": "cloudflare_blocked",
                    "dry_run": self.dry_run,
                    "submitted": False,
                    "cloudflare_blocked": True,
                    "message": (
                        "Cloudflare challenge could not be cleared by Botasaurus on this IP. "
                        "Try setting BOTASAURUS_PROXY to a residential proxy or apply manually."
                    ),
                    "job_url": job_url,
                    "company": company,
                    "role": job_title,
                    "screenshot": screenshot_path if os.path.exists(screenshot_path) else None,
                }

            if nav.get("waf_block") or not nav.get("ok"):
                try:
                    driver.save_screenshot(screenshot_path)
                except Exception:
                    pass
                waf = nav.get("waf_block")
                reason = (
                    f"Blocked by {waf.upper()} IP-level firewall — residential proxy required."
                    if waf
                    else "Could not load the target job page (network/proxy/navigation failure) — aborting before form fill."
                )
                return {
                    "status": "blocked" if waf else "error",
                    "dry_run": self.dry_run,
                    "submitted": False,
                    "cloudflare_blocked": False,
                    "waf_block": waf,
                    "message": reason,
                    "job_url": job_url,
                    "company": company,
                    "role": job_title,
                    "screenshot": screenshot_path if os.path.exists(screenshot_path) else None,
                }

            self._dismiss_cookie_banners(driver)
            self._click_apply_entry_if_needed(driver)
            steps += 1

            fill_res = driver.run_js(build_fill_script(self.profile), timeout=30) or {}
            filled = fill_res.get("filled", [])
            skipped_required = fill_res.get("skippedRequired", [])
            steps += 1

            resume_uploaded = self._upload_resume(driver)
            steps += 1

            try:
                driver.save_screenshot(screenshot_path)
            except Exception:
                pass

            summary_lines = [
                f"Botasaurus filled {len(filled)} field(s): "
                + ", ".join(sorted({f.get("field", "") for f in filled if f.get("field")})),
            ]
            if resume_uploaded:
                summary_lines.append("Resume attached.")
            if skipped_required:
                summary_lines.append(f"Unfilled required question(s): {', '.join(skipped_required[:8])}")

            if self.dry_run:
                return {
                    "status": "dry_run",
                    "dry_run": True,
                    "submitted": False,
                    "cloudflare_bypassed": nav["bypassed"],
                    "message": "Dry run — form filled but NOT submitted. " + " ".join(summary_lines),
                    "duration_seconds": int(time.time() - start_time),
                    "steps_taken": steps,
                    "filled_fields": filled,
                    "unfilled_required": skipped_required,
                    "job_url": job_url,
                    "company": company,
                    "role": job_title,
                    "screenshot": screenshot_path if os.path.exists(screenshot_path) else None,
                }

            cap_pre = solve_recaptcha_for_botasaurus(driver)
            if cap_pre.get("solved"):
                summary_lines.append(f"CAPTCHA handled ({cap_pre.get('solver')}).")
            steps += 1

            clicked = self._click_submit(driver)
            steps += 1
            time.sleep(6.0)

            body = self._page_text(driver).lower()
            confirm_markers = (
                "thank you for applying",
                "application submitted",
                "application has been submitted",
                "successfully submitted",
                "application received",
                "we have received your application",
                "thanks for applying",
            )
            confirmed = clicked and any(m in body for m in confirm_markers)

            # Retry once if a CAPTCHA blocked the first submit attempt.
            cap_retry = {}
            if not confirmed:
                cap_retry = solve_recaptcha_for_botasaurus(driver)
                if cap_retry.get("solved"):
                    clicked = self._click_submit(driver) or clicked
                    time.sleep(6.0)
                    body = self._page_text(driver).lower()
                    confirmed = clicked and any(m in body for m in confirm_markers)

            try:
                driver.save_screenshot(screenshot_path)
            except Exception:
                pass

            if confirmed:
                self._record_applied_job(
                    job_url,
                    job_title or "Software Developer",
                    company or "Company",
                    "Auto-Applied via Botasaurus (Cloudflare bypass)",
                )
                status, note = "success", "Application submitted and confirmation detected."
            else:
                # Never mark unconfirmed submissions as applied — that would
                # suppress real retries via applied_jobs.json.
                status = "unconfirmed"
                note = (
                    "Clicked Submit but no confirmation message was detected; check screenshot manually. "
                    if clicked
                    else "Could not find a Submit button to click. "
                ) + " ".join(summary_lines)

            return {
                "status": status,
                "dry_run": False,
                "submitted": bool(confirmed),
                "cloudflare_bypassed": nav["bypassed"],
                "message": note,
                "duration_seconds": int(time.time() - start_time),
                "steps_taken": steps,
                "filled_fields": filled,
                "unfilled_required": skipped_required,
                "job_url": job_url,
                "company": company,
                "role": job_title,
                "screenshot": screenshot_path if os.path.exists(screenshot_path) else None,
            }

        except Exception as e:
            print(f"⚠️ [BotasaurusApplier] Execution error: {e}")
            return {
                "status": "error",
                "submitted": False,
                "message": f"Botasaurus execution error: {str(e)[:250]}",
                "job_url": job_url,
                "company": company,
                "role": job_title,
            }
        finally:
            if driver is not None:
                _force_close_driver(driver)

    def apply(self, job_url: str, job_title: str = None, company: str = None) -> dict:
        return self.apply_sync(job_url, job_title, company)


def run_botasaurus_apply(job_url: str, job_title: str = None, company: str = None,
                        dry_run: bool = True) -> dict:
    """Convenience helper for importing directly into other modules."""
    applier = BotasaurusJobApplier(dry_run=dry_run)
    return applier.apply_sync(job_url, job_title, company)


if __name__ == "__main__":
    import argparse

    _ap = argparse.ArgumentParser(description="Botasaurus Cloudflare-bypass job applier")
    _ap.add_argument("url", help="Job / application URL")
    _ap.add_argument("--role", default=None)
    _ap.add_argument("--company", default=None)
    _ap.add_argument("--dry-run", action="store_true", help="Fill form only (default)")
    _ap.add_argument("--live", action="store_true", help="Actually submit the application")
    _ap.add_argument("--bypass-only", action="store_true", help="Only test Cloudflare bypass and exit")
    _ap.add_argument("--headless", action="store_true", help="Force headless (lower CF pass rate)")
    _args = _ap.parse_args()

    _headless = True if _args.headless else None
    if _args.bypass_only:
        _res = bypass_cloudflare_for_playwright(_args.url, headless=_headless)
        print("\nResult:", json.dumps(_res, indent=2))
    else:
        _dry = not _args.live
        _applier = BotasaurusJobApplier(headless=_headless, dry_run=_dry)
        _res = _applier.apply_sync(_args.url, _args.role, _args.company)
        print("\nResult:", json.dumps(_res, indent=2))
