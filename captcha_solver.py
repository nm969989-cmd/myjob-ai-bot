# -*- coding: utf-8 -*-
"""CAPTCHA solving (reCAPTCHA v2/v3, hCaptcha) for the Playwright applier.

Cheapest and safest first:

1. **Already solved** — if the page already holds a response token, do nothing.
2. **Free click** — human-click the reCAPTCHA v2 checkbox and poll for a token
   (short timeout, aborts immediately if a ``bframe`` challenge opens).
3. **Free audio challenge** — reCAPTCHA v2 serves an audio version of the
   challenge; download its MP3, convert with ``ffmpeg``, transcribe with
   ``speech_recognition`` (Google Web Speech, no API key), and submit. Retries
   with a fresh clip on failure.
4. **Paid fallback (2captcha or CapSolver)** — only called when the selected
   provider's API key is set AND there is evidence the CAPTCHA actually blocks
   the submission (``force=True``, a visible widget, or an open challenge).

Cloudflare Turnstile is handled by ``botasaurus_applier.py`` (CF bridge), which
shares provider selection via ``solver_providers.py``. Unsolved blocking CAPTCHAs
can escalate to Telegram human-in-the-loop rescue via ``human_captcha.py``.

Environment:
- ``CAPTCHA_SOLVER=1``         master switch for the *paid* path
- ``CAPTCHA_PROVIDER=auto``    ``auto`` | ``2captcha`` | ``capsolver``
- ``CAPTCHA_CLICK_FIRST=1``    free checkbox click before audio / paid
- ``CAPTCHA_AUDIO_SOLVER=1``   free audio-challenge solver
- ``CAPTCHA_AUDIO_ATTEMPTS=3`` attempts for the audio challenge
- ``CAPTCHA_TIMEOUT=120``      seconds to wait for a paid token (both providers)
- ``TWOCAPTCHA_API_KEY``       2captcha key (also ``APIKEY_2CAPTCHA``)
- ``CAPSOLVER_API_KEY``        CapSolver key
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional

import requests
import solver_providers

try:
    from twocaptcha import TwoCaptcha as _TwoCaptcha

    TWOCAPTCHA_AVAILABLE = True
except Exception:  # pragma: no cover - import guard
    _TwoCaptcha = None
    TWOCAPTCHA_AVAILABLE = False

try:
    import speech_recognition as sr

    SPEECH_AVAILABLE = True
except Exception:  # pragma: no cover - import guard
    sr = None
    SPEECH_AVAILABLE = False

BLOCKING_PHRASES = (
    "complete the captcha",
    "captcha verification",
    "captcha is required",
    "please verify you are a human",
    "recaptcha verification failed",
    "verification challenge expired",
    "please try the captcha again",
    "are you a robot",
    "prove you are human",
)

SUCCESS_PHRASES = (
    "application submitted",
    "application has been submitted",
    "successfully submitted",
    "application received",
    "we have received your application",
    "thank you for applying",
    "thanks for applying",
)


# ---------------------------------------------------------------------------
# In-page scripts (Playwright page.evaluate style)
# ---------------------------------------------------------------------------

# Init script / direct-evaluated script: captures grecaptcha.execute() action and
# grecaptcha.render() callbacks so injected tokens go to the right widget only.
INIT_HOOK_JS = r"""
(() => {
  if (window.__captchaHookInstalled) return;
  window.__captchaHookInstalled = true;
  window.__recaptchaRenders = window.__recaptchaRenders || [];
  window.__lastRecaptchaAction = window.__lastRecaptchaAction || null;
  window.__lastRecaptchaSitekey = window.__lastRecaptchaSitekey || null;

  const wrap = (g) => {
    if (!g || typeof g !== 'object') return g;
    if (typeof g.execute === 'function' && !g.execute.__chWrapped) {
      const origExec = g.execute.bind(g);
      const wExec = function (a, b) {
        try {
          const opts = (typeof a === 'string' && b) ? b : a;
          if (typeof a === 'string') window.__lastRecaptchaSitekey = a;
          if (opts && typeof opts === 'object') {
            if (opts.action) window.__lastRecaptchaAction = opts.action;
            if (opts.sitekey) window.__lastRecaptchaSitekey = opts.sitekey;
          }
        } catch (e) {}
        return origExec(a, b);
      };
      wExec.__chWrapped = true;
      try { g.execute = wExec; } catch (e) {}
    }
    if (typeof g.render === 'function' && !g.render.__chWrapped) {
      const origRender = g.render.bind(g);
      const wRender = function (el, opts) {
        try {
          if (opts && typeof opts.callback === 'function') {
            window.__recaptchaRenders.push({sitekey: opts.sitekey, callback: opts.callback});
            if (window.__recaptchaRenders.length > 12) window.__recaptchaRenders.shift();
          }
          if (opts && opts.sitekey) window.__lastRecaptchaSitekey = opts.sitekey;
        } catch (e) {}
        return origRender(el, opts);
      };
      wRender.__chWrapped = true;
      try { g.render = wRender; } catch (e) {}
    }
    return g;
  };

  let obj;
  try {
    obj = wrap(window.grecaptcha);
    Object.defineProperty(window, 'grecaptcha', {
      configurable: true,
      get() { return obj; },
      set(v) { obj = wrap(v); }
    });
  } catch (e) {}
  const iv = setInterval(() => {
    try {
      if (window.grecaptcha && typeof window.grecaptcha.render === 'function' && !window.grecaptcha.render.__chWrapped) {
        wrap(window.grecaptcha);
      }
    } catch (e) {}
  }, 100);
  setTimeout(() => clearInterval(iv), 60000);
})();
"""

FRAME_VISIBLE_JS_SNIPPET = r"""
  const frameVisible = (f) => {
    if (!f) return false;
    const r = f.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) return false;
    let el = f;
    let depth = 0;
    while (el && el.nodeType === 1 && depth < 10) {
      const st = getComputedStyle(el);
      if (st.display === 'none' || st.visibility === 'hidden') return false;
      el = el.parentElement;
      depth++;
    }
    return true;
  };
"""

# Arg: {allowV3: bool}. Strict: v2 requires an actual widget; v3 is only reported
# when allowV3=True (caller has concrete blocking evidence).
DETECT_JS = r"""
({allowV3}) => {
  """ + FRAME_VISIBLE_JS_SNIPPET + r"""
  const out = {type: null, sitekey: null, action: null, invisible: false,
               visible: false, callback: false, pageurl: location.href,
               bframeOpen: false};

  for (const f of document.querySelectorAll('iframe')) {
    const src = f.src || '';
    if (src.includes('bframe') && frameVisible(f)) out.bframeOpen = true;
  }

  const hEl = document.querySelector('.h-captcha');
  const hFrame = document.querySelector('iframe[src*="hcaptcha"]');
  if (hEl || hFrame) {
    out.type = 'hcaptcha';
    out.sitekey = (hEl && hEl.getAttribute('data-sitekey')) || null;
    if (!out.sitekey) {
      const el = document.querySelector('[data-sitekey]');
      if (el && !el.classList.contains('g-recaptcha')) out.sitekey = el.getAttribute('data-sitekey');
    }
    out.visible = frameVisible(hFrame);
    out.callback = true;
    return out;
  }

  const gEl = document.querySelector('.g-recaptcha');
  const anchorFrame = document.querySelector(
    'iframe[src*="/recaptcha/"][src*="anchor"], iframe[title="reCAPTCHA"]'
  );

  if (gEl || anchorFrame) {
    out.type = 'recaptcha_v2';
    const size = gEl ? (gEl.getAttribute('data-size') || '') : '';
    out.invisible = size.toLowerCase() === 'invisible';
    out.visible = !out.invisible && frameVisible(anchorFrame);
    if (gEl) out.sitekey = gEl.getAttribute('data-sitekey');
    if (!out.sitekey && anchorFrame) {
      const m = (anchorFrame.src || '').match(/[?&]k=([^&]+)/);
      if (m) out.sitekey = decodeURIComponent(m[1]);
    }
    if (!out.sitekey) {
      const s = document.querySelector('script[src*="recaptcha/api.js"], script[src*="recaptcha/enterprise.js"]');
      if (s) {
        const m = (s.src || '').match(/[?&]render=([^&]+)/);
        if (m && m[1] !== 'explicit') out.sitekey = decodeURIComponent(m[1]);
      }
    }
    out.action = window.__lastRecaptchaAction || null;
    out.callback = true;
    return out;
  }

  if (allowV3 && typeof window.grecaptcha !== 'undefined') {
    let sitekey = window.__lastRecaptchaSitekey || null;
    const s = document.querySelector('script[src*="recaptcha/api.js"], script[src*="recaptcha/enterprise.js"]');
    if (!sitekey && s) {
      const m = (s.src || '').match(/[?&]render=([^&]+)/);
      if (m && m[1] !== 'explicit') sitekey = decodeURIComponent(m[1]);
    }
    out.type = 'recaptcha_v3';
    out.sitekey = sitekey;
    out.action = window.__lastRecaptchaAction || null;
    out.callback = true;
  }
  return out;
}
"""

WAIT_TOKEN_JS = r"""
() => {
  const sel = 'textarea[name="g-recaptcha-response"], textarea#g-recaptcha-response, ' +
              'textarea[name="h-captcha-response"], textarea#h-captcha-response, ' +
              'input[type="hidden"][name="g-recaptcha-response"]';
  for (const ta of document.querySelectorAll(sel)) {
    if (ta.value && ta.value.length > 20) return ta.value;
  }
  return '';
}
"""

CHALLENGE_OPEN_JS = r"""
() => {
  """ + FRAME_VISIBLE_JS_SNIPPET + r"""
  for (const f of document.querySelectorAll('iframe')) {
    const src = f.src || '';
    if (src.includes('bframe') && frameVisible(f)) return true;
  }
  return false;
}
"""

# Writes into EXISTING response fields only (never creates DOM nodes) and calls
# callbacks captured by INIT_HOOK_JS for the matching sitekey (max 1 call).
INJECT_JS = r"""
([token, kind, sitekey]) => {
  const names = (kind === 'hcaptcha')
    ? ['h-captcha-response', 'g-recaptcha-response']
    : ['g-recaptcha-response', 'h-captcha-response'];
  let injected = false;

  names.forEach((n) => {
    document.querySelectorAll('textarea[name="' + n + '"], textarea[id="' + n + '"], input[name="' + n + '"]').forEach((ta) => {
      const proto = ta.tagName === 'INPUT' ? window.HTMLInputElement.prototype : window.HTMLTextAreaElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value');
      if (setter && setter.set) setter.set.call(ta, token); else ta.value = token;
      ta.dispatchEvent(new Event('input', {bubbles: true}));
      ta.dispatchEvent(new Event('change', {bubbles: true}));
      injected = true;
    });
  });

  let callbackCalled = false;
  try {
    const renders = window.__recaptchaRenders || [];
    const matching = renders.filter((r) => typeof r.callback === 'function' && (!sitekey || r.sitekey === sitekey));
    if (matching.length) {
      matching[matching.length - 1].callback(token);
      callbackCalled = true;
    }
  } catch (e) {}

  return {injected: injected, callbackCalled: callbackCalled};
}
"""


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def captcha_api_key() -> str:
    return (os.getenv("TWOCAPTCHA_API_KEY") or os.getenv("APIKEY_2CAPTCHA") or "").strip()


_LAST_PAID = threading.local()


def solver_enabled() -> bool:
    """True when a paid provider is enabled and usable (2captcha or CapSolver)."""
    if not _env_flag("CAPTCHA_SOLVER", True):
        return False
    return solver_providers.paid_provider_configured(
        twocaptcha_lib_available=TWOCAPTCHA_AVAILABLE
    )


def last_paid_provider_label() -> str:
    return getattr(_LAST_PAID, "label", None) or solver_providers.active_label(TWOCAPTCHA_AVAILABLE)


def audio_solver_enabled() -> bool:
    return _env_flag("CAPTCHA_AUDIO_SOLVER", True) and SPEECH_AVAILABLE


def _default_timeout(timeout: Optional[float] = None) -> float:
    if timeout is not None:
        return max(15.0, float(timeout))
    try:
        return max(15.0, float(os.getenv("CAPTCHA_TIMEOUT", "120")))
    except ValueError:
        return 120.0


# ---------------------------------------------------------------------------
# Page helpers
# ---------------------------------------------------------------------------

def _eval_scopes(page, scope=None) -> list:
    """Ordered JS evaluation scopes: preferred scope, main page, then child frames.

    Uses ``page`` itself for the main scope so existing unit-test mocks that patch
    ``page.evaluate`` continue to intercept main-frame evaluations.
    """
    out = []

    def _add(target):
        if target is None:
            return
        for existing in out:
            if existing is target:
                return
        out.append(target)

    if scope is not None:
        _add(scope)
    _add(page)
    main_fr = getattr(page, "main_frame", None)
    try:
        frames = list(getattr(page, "frames", None) or [])
    except Exception:
        frames = []
    for fr in frames:
        try:
            if main_fr is not None and fr is main_fr:
                continue
            _add(fr)
        except Exception:
            continue
    return out


def install_hooks(page) -> None:
    """Install reCAPTCHA hooks for future documents and the current page."""
    try:
        ctx = getattr(page, "context", None)
        if ctx is not None:
            ctx.add_init_script(INIT_HOOK_JS)
    except Exception:
        pass
    try:
        page.evaluate(INIT_HOOK_JS)
    except Exception:
        pass
    # Also install in already-loaded child frames (add_init_script only fires on future nav).
    main_fr = getattr(page, "main_frame", None)
    try:
        for fr in (list(getattr(page, "frames", None) or [])):
            try:
                if main_fr is not None and fr is main_fr:
                    continue
                fr.evaluate(INIT_HOOK_JS)
            except Exception:
                continue
    except Exception:
        pass


def _body_text(page, limit: int = 12000) -> str:
    """Visible text of main frame plus child frames (embedded ATS confirmation/verification text)."""
    parts: list[str] = []
    parts_size = 0
    try:
        txt = page.locator("body").inner_text(timeout=2000) or ""
        if txt:
            parts.append(txt)
            parts_size += len(txt)
    except Exception:
        pass
    main_frame = getattr(page, "main_frame", None)
    deadline = time.time() + 4.0
    checked = 0
    for fr in (getattr(page, "frames", None) or []):
        if checked >= 8 or time.time() >= deadline:
            break
        try:
            if main_frame is not None and fr is main_frame:
                continue
            checked += 1
            ftxt = fr.locator("body").inner_text(timeout=400) or ""
            if ftxt:
                parts.append(ftxt)
                parts_size += len(ftxt)
        except Exception:
            continue
        if parts_size >= limit:
            break
    return "\n".join(parts).lower()[:limit]


def page_says_blocked(page) -> bool:
    """True when visible page text indicates an unmet CAPTCHA challenge."""
    txt = _body_text(page)
    return bool(txt) and any(p in txt for p in BLOCKING_PHRASES)


def page_says_success(page) -> bool:
    """True when visible page text contains an explicit application receipt."""
    txt = _body_text(page)
    return bool(txt) and any(p in txt for p in SUCCESS_PHRASES)


def click_selector(page, selector: str) -> bool:
    """Click a submit button via Playwright locator, falling back to DOM click."""
    try:
        page.locator(selector).first.click(timeout=5000)
        return True
    except Exception:
        pass
    try:
        return bool(page.evaluate(
            "(sel) => { const el = document.querySelector(sel); if (el) { el.click(); return true; } return false; }",
            selector,
        ))
    except Exception:
        return False


def is_challenge_open(page, scope=None) -> bool:
    for sc in _eval_scopes(page, scope):
        try:
            if sc.evaluate(CHALLENGE_OPEN_JS):
                return True
        except Exception:
            continue
    return False


def detect_captcha(page, allow_v3: bool = False) -> Optional[Dict[str, Any]]:
    """Return a descriptor for the CAPTCHA on ``page`` or None if there is none.

    ``allow_v3=False`` never reports v3 on pages that merely load ``grecaptcha``.
    """
    arg = {"allowV3": bool(allow_v3)}
    for sc in _eval_scopes(page):
        try:
            info = sc.evaluate(DETECT_JS, arg)
        except Exception:
            continue
        if not isinstance(info, dict) or not info.get("type"):
            continue
        if not info.get("pageurl"):
            try:
                info["pageurl"] = (getattr(sc, "url", "") or "") if sc is not page else (page.url or "")
            except Exception:
                try:
                    info["pageurl"] = page.url or ""
                except Exception:
                    info["pageurl"] = ""
        return info
    return None


# ---------------------------------------------------------------------------
# Free path 1: human click + token poll
# ---------------------------------------------------------------------------

def click_recaptcha_checkbox(page) -> bool:
    """Click the reCAPTCHA v2 checkbox if it is visible. Returns True if clicked."""
    try:
        page.bring_to_front()
    except Exception:
        pass
    for sel in ("iframe[title='reCAPTCHA']", "iframe[src*='/recaptcha/'][src*='anchor']"):
        try:
            frame = page.frame_locator(sel)
            anchor = frame.locator("#recaptcha-anchor")
            if anchor.is_visible():
                anchor.click()
                return True
        except Exception:
            pass
    # Nested anchor iframes (e.g. reCAPTCHA inside a cross-origin Greenhouse embed iframe)
    main_fr = getattr(page, "main_frame", None)
    try:
        frames = list(getattr(page, "frames", None) or [])
    except Exception:
        frames = []
    for fr in frames:
        try:
            if main_fr is not None and fr is main_fr:
                continue
            furl = fr.url or ""
            if not isinstance(furl, str) or ("recaptcha" not in furl) or ("bframe" in furl):
                continue
            anchor = fr.locator("#recaptcha-anchor").first
            if anchor.count() and anchor.is_visible():
                anchor.click()
                return True
        except Exception:
            continue
    return False


def read_token(page, scope=None) -> str:
    """Read the current response token from main frame or child frames, '' when absent."""
    for sc in _eval_scopes(page, scope):
        try:
            token = sc.evaluate(WAIT_TOKEN_JS)
            if isinstance(token, str) and token:
                return token
        except Exception:
            continue
    return ""


def _poll_for_token_or_challenge(page, timeout: float, poll: float = 0.5, scope=None) -> str:
    """Poll until a token appears, a bframe challenge opens, or timeout."""
    deadline = time.time() + max(0.0, timeout)
    while True:
        token = read_token(page, scope=scope)
        if token:
            return token
        if is_challenge_open(page, scope=scope):
            return ""  # image/audio challenge opened -> escalate to audio solver
        if time.time() >= deadline:
            return ""
        time.sleep(poll)


def get_bframe(page):
    """Return the reCAPTCHA bframe Frame object, or None."""
    try:
        for f in page.frames:
            url = f.url or ""
            if "recaptcha" in url and "bframe" in url:
                return f
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Free path 2: audio challenge solver (SpeechRecognition + ffmpeg)
# ---------------------------------------------------------------------------

def _download_and_transcribe(mp3_url: str, workdir: str) -> str:
    """Download reCAPTCHA audio MP3 -> transcript.

    When NOCAPTCHAAI_API_KEY is set (CAPTCHA_AUDIO_NCAI_TRANSCRIBE=1), uses NoCaptcha
    AI's dedicated reCAPTCHA audio model via POST /solve first (higher accuracy on
    noisy reCAPTCHA clips than browser STT, no ffmpeg needed). Falls back to local
    ffmpeg conversion + Google Web Speech if NCAI fails or is unconfigured.
    """
    mp3_path = os.path.join(workdir, "challenge.mp3")
    wav_path = os.path.join(workdir, "challenge.wav")
    resp = requests.get(mp3_url, timeout=20)
    resp.raise_for_status()
    with open(mp3_path, "wb") as f:
        f.write(resp.content)

    if solver_providers.nc_api_key() and _env_flag("CAPTCHA_AUDIO_NCAI_TRANSCRIBE", True):
        try:
            text = solver_providers.solve_nocaptchaai_audio(mp3_path=mp3_path, timeout=45.0)
            if text:
                return text
        except Exception as e:
            print(f"[CaptchaAudio] NoCaptcha AI transcription failed ({str(e)[:100]}); trying local STT.")

    proc = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", mp3_path, "-ar", "16000", "-ac", "1", wav_path],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0 or not os.path.exists(wav_path):
        raise RuntimeError(f"ffmpeg conversion failed: {proc.stderr[:120]}")

    recognizer = sr.Recognizer()
    with sr.AudioFile(wav_path) as source:
        audio = recognizer.record(source)
    text = recognizer.recognize_google(audio, language="en-US")
    return (text or "").strip()


def _locate_mp3_url(bframe, wait_seconds: float = 12.0) -> str:
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        for sel, attr in (("#audio-source", "src"), (".rc-audiochallenge-tdownload-link", "href")):
            try:
                loc = bframe.locator(sel).first
                val = loc.get_attribute(attr, timeout=1000)
                if val and val.startswith("http"):
                    return val
            except Exception:
                pass
        time.sleep(0.5)
    return ""


def _challenge_cleared_or_solved(page, bframe, wait_seconds: float = 8.0) -> bool:
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if read_token(page):
            return True
        if not is_challenge_open(page):
            return True
        time.sleep(0.5)
    return bool(read_token(page))


def solve_recaptcha_audio(page, timeout: Optional[float] = None, attempts: Optional[int] = None) -> bool:
    """Solve a reCAPTCHA v2 challenge through its audio variant. Never raises."""
    if not audio_solver_enabled():
        return False
    try:
        budget = float(timeout) if timeout is not None else float(os.getenv("CAPTCHA_AUDIO_TIMEOUT", "75"))
    except ValueError:
        budget = 75.0
    deadline = time.time() + max(20.0, budget)
    if attempts is None:
        try:
            attempts = int(os.getenv("CAPTCHA_AUDIO_ATTEMPTS", "3"))
        except ValueError:
            attempts = 3

    for attempt in range(max(1, attempts)):
        if time.time() >= deadline:
            break
        bframe = get_bframe(page)
        if bframe is None:
            return bool(read_token(page))
        try:
            if attempt == 0:
                # First switch from image grid to audio tab (not disabled).
                bframe.locator("#recaptcha-audio-button").first.click(timeout=5000)
            elif is_challenge_open(page):
                # Already on the audio tab: ask for a fresh clip.
                try:
                    bframe.locator("#recaptcha-reload-button").first.click(timeout=3000)
                except Exception:
                    pass

            mp3_url = _locate_mp3_url(bframe, wait_seconds=min(12.0, max(2.0, deadline - time.time())))
            if not mp3_url:
                # Check for Google IP-reputation refusal ("Try again later ... automated queries")
                # — retrying or reloading on a flagged IP never helps.
                try:
                    body_txt = (bframe.locator("body").inner_text(timeout=1500) or "").lower()
                except Exception:
                    body_txt = ""
                if "automated queries" in body_txt or "try again later" in body_txt:
                    print("[CaptchaAudio] Google refused audio on this IP ('automated queries'). Use a residential proxy or 2captcha.")
                    return bool(read_token(page))
                raise RuntimeError("audio MP3 URL not found")

            with tempfile.TemporaryDirectory(prefix="captcha_audio_") as workdir:
                transcript = _download_and_transcribe(mp3_url, workdir)
            if not transcript:
                raise RuntimeError("empty transcript")

            field = bframe.locator("#audio-response").first
            field.click(timeout=4000)
            field.fill(transcript)
            bframe.locator("#recaptcha-verify-button").first.click(timeout=4000)
            time.sleep(2.0)

            if _challenge_cleared_or_solved(page, bframe, wait_seconds=min(8.0, max(1.0, deadline - time.time()))):
                return True
            time.sleep(1.0)
        except Exception as e:
            print(f"[CaptchaAudio] attempt {attempt + 1} failed: {str(e)[:140]}")
            try:
                if get_bframe(page) is not None and is_challenge_open(page):
                    bframe.locator("#recaptcha-audio-button").first.click(timeout=2000)
            except Exception:
                pass
            time.sleep(2.0)
    return bool(read_token(page))


def ncai_grid_solver_enabled() -> bool:
    return _env_flag("NOCAPTCHAAI_GRID_SOLVER", True) and bool(solver_providers.nc_api_key())


def _clean_grid_question(raw: str) -> str:
    lines = (raw or "").splitlines()
    kept = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith("if there are none") or low.startswith("click verify") or low.startswith("click skip"):
            continue
        kept.append(s)
    q = " ".join(kept).strip()
    return q or (raw or "").strip()[:200]


def _extract_grid_tile_b64(bframe, urls: list) -> list:
    """Fetch each unique tile URL inside the reCAPTCHA bframe (same session/cookies)
    and return pure base64 strings (no data: prefix)."""
    uniq = list(dict.fromkeys(u for u in urls if u))
    fetched = bframe.evaluate(
        """
        async (srcs) => {
          const out = {};
          for (const u of srcs) {
            try {
              if (u.startsWith('data:image/')) {
                out[u] = u.split(',')[1] || '';
                continue;
              }
              const r = await fetch(u, { credentials: 'include' });
              if (!r.ok) { out[u] = null; continue; }
              const buf = await r.arrayBuffer();
              const bytes = new Uint8Array(buf);
              let bin = '';
              const chunk = 0x8000;
              for (let i = 0; i < bytes.length; i += chunk) {
                bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
              }
              out[u] = btoa(bin);
            } catch (e) { out[u] = null; }
          }
          return out;
        }
        """,
        uniq,
    )
    mapping = fetched if isinstance(fetched, dict) else {}
    ordered = [mapping.get(u) for u in urls]
    if any(not b for b in ordered):
        raise RuntimeError("failed to fetch one or more reCAPTCHA tile images")
    return ordered


def solve_recaptcha_grid_ncai(page, timeout: Optional[float] = None, max_rounds: Optional[int] = None) -> bool:
    """Solve an open reCAPTCHA v2 image grid via NoCaptcha AI classification.

    Clicks returned tile indexes in the live browser and presses Verify/Skip. Does
    NOT download audio, so Google's 'automated queries' audio refusal does not block
    this path. Never raises.
    """
    if not ncai_grid_solver_enabled():
        return False
    try:
        budget = float(timeout) if timeout is not None else float(os.getenv("NOCAPTCHAAI_GRID_TIMEOUT", "90"))
    except ValueError:
        budget = 90.0
    if max_rounds is None:
        try:
            max_rounds = int(os.getenv("NOCAPTCHAAI_GRID_ROUNDS", "4"))
        except ValueError:
            max_rounds = 4

    deadline = time.time() + max(20.0, budget)
    for rnd in range(max(1, max_rounds)):
        if time.time() >= deadline:
            break
        if read_token(page):
            return True
        bframe = get_bframe(page)
        if bframe is None:
            return bool(read_token(page)) or not is_challenge_open(page)
        try:
            meta = bframe.evaluate(
                """
                () => {
                  const tds = Array.from(document.querySelectorAll('td.rc-imageselect-tile'));
                  const instr = document.querySelector('.rc-imageselect-instructions')
                    || document.querySelector('.rc-imageselect-desc');
                  const imgs = tds.map(td => {
                    const im = td.querySelector('img');
                    return im ? (im.currentSrc || im.src || '') : '';
                  });
                  return { count: tds.length, question: instr ? (instr.innerText || '') : '', urls: imgs };
                }
                """
            )
            if not isinstance(meta, dict) or not meta.get("count"):
                if not is_challenge_open(page):
                    return bool(read_token(page)) or not is_challenge_open(page)
                time.sleep(1.5)
                continue

            count = int(meta["count"])
            if count not in (9, 16):
                print(f"[CaptchaGrid] Unexpected tile count {count}; cannot solve grid shape.")
                time.sleep(2.0)
                continue
            question = _clean_grid_question(meta.get("question") or "")
            qtype = "44" if count == 16 else "33"

            # Check all tiles share one URL (legacy CSS sprite) -> split_33
            urls = meta.get("urls") or []
            if count == 9 and len(set(urls)) == 1 and urls[0]:
                uniq_b64 = _extract_grid_tile_b64(bframe, urls[:1])
                images_arg = uniq_b64
                qtype = "split_33"
            else:
                images_arg = _extract_grid_tile_b64(bframe, urls)

            remaining = max(10.0, min(60.0, deadline - time.time()))
            indexes = solver_providers.solve_nocaptchaai_grid(
                images_arg, question, qtype, getattr(page, "url", "") or "", timeout=remaining
            )

            if indexes:
                tiles = bframe.locator("td.rc-imageselect-tile")
                for idx in indexes:
                    try:
                        tiles.nth(idx).click(timeout=4000)
                        time.sleep(0.45)
                    except Exception:
                        pass
                time.sleep(2.2)  # allow dynamic replacement tiles to load
                if read_token(page):
                    return True
                if not is_challenge_open(page):
                    return True

            # Submit current selection (or Skip/Verify when zero tiles selected)
            verify_clicked = False
            for sel in ("#recaptcha-verify-button", "#recaptcha-skip-button"):
                try:
                    loc = bframe.locator(sel).first
                    if loc.count() and loc.is_visible():
                        loc.click(timeout=4000)
                        verify_clicked = True
                        break
                except Exception:
                    continue
            if not verify_clicked:
                time.sleep(2.0)

            if _challenge_cleared_or_solved(
                page, bframe, wait_seconds=min(10.0, max(1.0, deadline - time.time()))
            ):
                return True
            time.sleep(1.0)
        except Exception as e:
            print(f"[CaptchaGrid] Round {rnd + 1} error: {str(e)[:130]}")
            time.sleep(2.0)

    return bool(read_token(page))


# ---------------------------------------------------------------------------
# Paid path: 2captcha
# ---------------------------------------------------------------------------

def _make_two_captcha(api_key: str, timeout: float):
    # 2captcha-python: recaptcha() uses recaptchaTimeout, hcaptcha/turnstile use defaultTimeout.
    return _TwoCaptcha(api_key, defaultTimeout=int(timeout), recaptchaTimeout=int(timeout))


def solve_recaptcha(
    sitekey: str,
    page_url: str,
    version: str = "v2",
    invisible: bool = False,
    action: Optional[str] = None,
    timeout: Optional[float] = None,
) -> str:
    """Solve a reCAPTCHA through the configured paid provider and return the token."""
    provider = solver_providers.resolve_provider("recaptcha")
    if provider == "nocaptchaai":
        raise RuntimeError(
            "NoCaptcha AI does not provide reCAPTCHA token tasks "
            "(v2 uses NOCAPTCHAAI_GRID_SOLVER image-grid solving + NCAI audio transcription; v3 unsupported)"
        )
    if provider == "capsolver":
        token = solver_providers.solve_capsolver_recaptcha(
            sitekey, page_url, version=version, invisible=invisible,
            action=action, timeout=_default_timeout(timeout),
        )
        _LAST_PAID.label = "capsolver"
        return token

    api_key = captcha_api_key()
    if not api_key:
        raise RuntimeError("TWOCAPTCHA_API_KEY not configured")
    if _TwoCaptcha is None:
        raise RuntimeError("2captcha-python is not installed")
    solver = _make_two_captcha(api_key, _default_timeout(timeout))
    kwargs: Dict[str, Any] = {}
    if version == "v3":
        kwargs["action"] = action or "verify"
    elif invisible:
        kwargs["invisible"] = 1
    result = solver.recaptcha(sitekey, page_url, version=version, **kwargs)
    token = result.get("code") if isinstance(result, dict) else (str(result) if result else "")
    if not token:
        raise RuntimeError("2captcha returned no reCAPTCHA token")
    _LAST_PAID.label = "2captcha"
    return token


def solve_hcaptcha(sitekey: str, page_url: str, timeout: Optional[float] = None) -> str:
    """Solve an hCaptcha through 2captcha (or configured fallback) and return the token."""
    provider = solver_providers.resolve_provider("hcaptcha")
    if provider in ("capsolver", "nocaptchaai"):
        # Neither CapSolver's public list nor NoCaptcha AI offers an hCaptcha token task;
        # fall back to 2captcha when keyed.
        if not captcha_api_key() or _TwoCaptcha is None:
            raise RuntimeError(
                f"{provider} does not support hCaptcha; set TWOCAPTCHA_API_KEY for hCaptcha"
            )
        print(f"[Captcha] Provider {provider} selected for hCaptcha; falling back to 2captcha.")

    api_key = captcha_api_key()
    if not api_key:
        raise RuntimeError("TWOCAPTCHA_API_KEY not configured")
    if _TwoCaptcha is None:
        raise RuntimeError("2captcha-python is not installed")
    solver = _make_two_captcha(api_key, _default_timeout(timeout))
    result = solver.hcaptcha(sitekey, page_url)
    token = result.get("code") if isinstance(result, dict) else (str(result) if result else "")
    if not token:
        raise RuntimeError("2captcha returned no hCaptcha token")
    _LAST_PAID.label = "2captcha"
    return token


def _solve_with_provider(info: Dict[str, Any], timeout: Optional[float] = None) -> str:
    """Dispatch a detection descriptor to the matching 2captcha method."""
    kind = info.get("type") or ""
    if kind == "hcaptcha":
        return solve_hcaptcha(info["sitekey"], info["pageurl"], timeout=timeout)
    version = "v3" if kind == "recaptcha_v3" else "v2"
    return solve_recaptcha(
        info["sitekey"],
        info["pageurl"],
        version=version,
        invisible=bool(info.get("invisible")),
        action=info.get("action"),
        timeout=timeout,
    )


def inject_token(page, token: str, kind: str, sitekey: Optional[str] = None, scope=None) -> Dict[str, Any]:
    """Write ``token`` into existing response fields and invoke the site callback.

    Tries the main frame first, then child frames (cross-origin ATS embeds). Stops
    at the first document where a response field or matching widget callback accepted it.
    """
    last_err = ""
    for sc in _eval_scopes(page, scope):
        try:
            res = sc.evaluate(INJECT_JS, [token, kind, sitekey])
        except Exception as e:
            last_err = str(e)[:160]
            continue
        if isinstance(res, dict) and (res.get("injected") or res.get("callbackCalled")):
            return res
    out: Dict[str, Any] = {"injected": False, "callbackCalled": False}
    if last_err:
        out["error"] = last_err
    return out


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def solve_captcha_on_page(
    page,
    timeout: Optional[float] = None,
    click_first: Optional[bool] = None,
    force: bool = False,
    solver_fn: Optional[Callable[[Dict[str, Any], Optional[float]], str]] = None,
) -> Dict[str, Any]:
    """Detect and solve a CAPTCHA on ``page``. Never raises.

    ``force=True`` (post-submit or blocking-text evidence) allows paid solving
    and v3 detection. ``force=False`` (routine pre-submit pass) runs free paths
    and only calls paid 2captcha for a visible widget / open challenge.

    Returns ``{"success": bool, "type": str|None, "solver": str|None, "reason": str}``.
    """
    install_hooks(page)
    out: Dict[str, Any] = {"success": False, "type": None, "solver": None, "reason": ""}

    # Already solved? Never touch it again.
    existing = read_token(page)
    if existing:
        info = detect_captcha(page, allow_v3=force)
        out.update(
            success=True,
            solver="already_solved",
            reason="token_present",
            type=(info or {}).get("type"),
        )
        return out

    info = detect_captcha(page, allow_v3=force)
    bframe_open = bool((info or {}).get("bframeOpen")) or is_challenge_open(page)
    if info is None and not bframe_open:
        out["reason"] = "no_captcha"
        return out
    if info is None:
        info = {"type": "recaptcha_v2", "sitekey": None, "pageurl": getattr(page, "url", "")}

    out["type"] = info.get("type")

    if click_first is None:
        click_first = _env_flag("CAPTCHA_CLICK_FIRST", True)

    # Free path 1: click visible v2 checkbox, poll until token appears or a
    # challenge opens. 10s tolerates slow networks/test keys (the poll returns
    # immediately if a bframe challenge opens, so a longer window costs nothing
    # when the click actually triggers an image challenge).
    if click_first and info.get("type") == "recaptcha_v2" and not info.get("invisible"):
        try:
            if click_recaptcha_checkbox(page):
                token = _poll_for_token_or_challenge(page, timeout=10.0)
                if token:
                    out.update(success=True, solver="human_click", reason="solved_by_click")
                    return out
        except Exception:
            pass

    # Free path 2: audio challenge when challenge UI is open (works without sitekey).
    if info.get("type") == "recaptcha_v2" and audio_solver_enabled():
        try:
            if (get_bframe(page) is not None or bframe_open) and solve_recaptcha_audio(
                page, timeout=min(75.0, _default_timeout(timeout))
            ):
                out.update(success=True, solver="audio_speech", reason="solved_by_audio")
                return out
        except Exception:
            pass

    # Image-grid solver via NoCaptcha AI (free plan credits; never downloads audio,
    # so Google's datacenter-IP 'automated queries' audio refusal does not block it).
    if (
        info.get("type") == "recaptcha_v2"
        and ncai_grid_solver_enabled()
        and (force or bframe_open or is_challenge_open(page) or info.get("visible"))
    ):
        try:
            if solve_recaptcha_grid_ncai(page, timeout=min(95.0, _default_timeout(timeout))):
                out.update(success=True, solver="nocaptchaai_grid", reason="solved_by_ncai_grid")
                return out
        except Exception as _grid_err:
            print(f"[Captcha] NoCaptcha AI grid solver note: {str(_grid_err)[:120]}")

    if not info.get("sitekey"):
        out["reason"] = "no_sitekey_found"
        return out

    # Paid path gate: require evidence that this CAPTCHA is actually blocking.
    paid_allowed = force or info.get("visible") or bframe_open or page_says_blocked(page)
    if info.get("type") == "recaptcha_v3" and not force and not page_says_blocked(page):
        paid_allowed = False

    if not paid_allowed:
        out["reason"] = "captcha_not_blocking_paid_skipped"
        return out

    if solver_fn is None and not solver_enabled():
        out["reason"] = "solver_disabled_or_no_api_key"
        return out

    try:
        token = solver_fn(info, timeout) if solver_fn else _solve_with_provider(info, timeout)
    except Exception as e:
        out["reason"] = f"solver_error: {str(e)[:160]}"
        return out
    if not token:
        out["reason"] = "empty_token"
        return out

    inject = inject_token(page, token, info.get("type") or "", info.get("sitekey"))
    if inject.get("injected") or inject.get("callbackCalled"):
        used_label = last_paid_provider_label() if solver_fn is None else getattr(
            solver_fn, "provider_label", "2captcha"
        )
        out.update(success=True, solver=used_label, reason="token_injected")
        return out

    out["reason"] = f"inject_failed: {inject.get('error', 'no response field or callback')}"
    return out
