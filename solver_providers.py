# -*- coding: utf-8 -*-
"""Paid CAPTCHA provider selection + CapSolver HTTP client (shared).

Used by ``captcha_solver.py`` (reCAPTCHA v2/v3, hCaptcha) and
``botasaurus_applier.py`` (Cloudflare Turnstile bridge) so both support either
2captcha or CapSolver without duplicating API logic.

Environment:
- ``CAPTCHA_PROVIDER``      ``auto`` (default) | ``2captcha`` | ``capsolver``
- ``CAPSOLVER_API_KEY``     CapSolver client key
- ``TWOCAPTCHA_API_KEY``    2captcha key (also ``APIKEY_2CAPTCHA``)

Notes verified against CapSolver's official API docs:
- Task creation: ``POST https://api.capsolver.com/createTask``
  body ``{"clientKey": ..., "task": {...}}`` -> ``taskId``.
- Poll ``POST https://api.capsolver.com/getTaskResult`` until ``status == "ready"``.
- reCAPTCHA v2 task: ``ReCaptchaV2TaskProxyLess`` (``isInvisible`` optional).
- reCAPTCHA v3 task: ``ReCaptchaV3TaskProxyLess`` (``pageAction``).
- Turnstile task:   ``AntiTurnstileTaskProxyLess`` (``metadata.action``,
  ``metadata.cdata`` optional; CapSolver ignores custom ``userAgent``).
- Solution token key: ``gRecaptchaResponse`` (reCAPTCHA/hCaptcha) or ``token``
  (Turnstile).
- Never log or include ``clientKey`` in exception strings.
"""
from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional, Tuple

import requests

CAPSOLVER_BASE_URL = "https://api.capsolver.com"


class SolverProviderError(RuntimeError):
    """Raised for CapSolver/2captcha API errors with secrets redacted."""


def _redact(text: Any, secret: str = "") -> str:
    s = str(text or "")
    if secret:
        s = s.replace(secret, "***REDACTED***")
    return s[:240]


def tc_api_key() -> str:
    return (os.getenv("TWOCAPTCHA_API_KEY") or os.getenv("APIKEY_2CAPTCHA") or "").strip()


def cs_api_key() -> str:
    return (os.getenv("CAPSOLVER_API_KEY") or "").strip()


def nc_api_key() -> str:
    return (os.getenv("NOCAPTCHAAI_API_KEY") or os.getenv("NOCAPTCHAAI_KEY") or "").strip()


def requested_provider() -> str:
    raw = (os.getenv("CAPTCHA_PROVIDER") or "auto").strip().lower()
    if raw in ("2captcha", "twocaptcha", "2cap"):
        return "2captcha"
    if raw in ("capsolver", "cap", "cs"):
        return "capsolver"
    if raw in ("nocaptchaai", "nocaptcha", "no_captcha_ai", "ncai", "nc"):
        return "nocaptchaai"
    return "auto"


def resolve_provider(kind: str = "") -> str:
    """Resolve which paid provider to use: '2captcha', 'capsolver' or 'nocaptchaai'.

    ``auto``: prefers 2captcha (reCAPTCHA/hCaptcha/Turnstile), then CapSolver,
    then NoCaptcha AI when only ``NOCAPTCHAAI_API_KEY`` is present. Existing
    2captcha/CapSolver priority is unchanged when their keys are set.
    """
    pref = requested_provider()
    if pref == "2captcha":
        return "2captcha"
    if pref == "capsolver":
        return "capsolver"
    if pref == "nocaptchaai":
        return "nocaptchaai"
    if tc_api_key():
        return "2captcha"
    if cs_api_key():
        return "capsolver"
    if nc_api_key():
        return "nocaptchaai"
    return "2captcha"  # deterministic default; caller raises missing-key error


def capsolver_configured() -> bool:
    return requested_provider() in ("auto", "capsolver") and bool(cs_api_key())


def paid_provider_configured(twocaptcha_lib_available: bool = True) -> bool:
    """True when at least one usable paid provider is enabled and keyed."""
    pref = requested_provider()
    tc_ok = (
        pref in ("auto", "2captcha")
        and bool(tc_api_key())
        and bool(twocaptcha_lib_available)
    )
    cs_ok = pref in ("auto", "capsolver") and bool(cs_api_key())
    nc_ok = pref in ("auto", "nocaptchaai") and bool(nc_api_key())
    return tc_ok or cs_ok or nc_ok


def active_label(twocaptcha_lib_available: bool = True) -> str:
    prov = resolve_provider()
    if prov == "2captcha" and twocaptcha_lib_available and tc_api_key():
        return "2captcha"
    if prov == "capsolver" and cs_api_key():
        return "capsolver"
    if prov == "nocaptchaai" and nc_api_key():
        return "nocaptchaai"
    if cs_api_key():
        return "capsolver"
    if nc_api_key() and not tc_api_key():
        return "nocaptchaai"
    return "2captcha"


# ---------------------------------------------------------------------------
# CapSolver REST client
# ---------------------------------------------------------------------------

def _post_json(endpoint: str, payload: Dict[str, Any], secret: str) -> Dict[str, Any]:
    url = f"{CAPSOLVER_BASE_URL}/{endpoint.lstrip('/')}"
    try:
        resp = requests.post(url, json=payload, timeout=30)
        data = resp.json()
    except requests.RequestException as e:
        raise SolverProviderError(f"CapSolver network error: {_redact(e, secret)}") from None
    except ValueError:
        raise SolverProviderError(f"CapSolver returned non-JSON response (HTTP {getattr(resp, 'status_code', '?')})") from None
    if not isinstance(data, dict):
        raise SolverProviderError("CapSolver returned an unexpected response shape")
    if data.get("errorId"):
        code = data.get("errorCode") or "UNKNOWN_ERROR"
        desc = _redact(data.get("errorDescription"), secret)
        raise SolverProviderError(f"CapSolver {code}: {desc}")
    return data


def solve_capsolver_task(task: Dict[str, Any], timeout: float = 120.0) -> Dict[str, Any]:
    """Create a CapSolver task and poll until ready. Returns ``solution`` dict."""
    key = cs_api_key()
    if not key:
        raise SolverProviderError("CAPSOLVER_API_KEY not configured")
    budget = max(20.0, float(timeout))
    created = _post_json("createTask", {"clientKey": key, "task": task}, key)
    task_id = created.get("taskId")
    if not task_id:
        raise SolverProviderError("CapSolver createTask returned no taskId")

    deadline = time.time() + budget
    first_poll_delay = min(3.0, max(1.0, budget * 0.05))
    time.sleep(first_poll_delay)
    while time.time() < deadline:
        result = _post_json("getTaskResult", {"clientKey": key, "taskId": task_id}, key)
        status = result.get("status")
        if status == "ready":
            solution = result.get("solution")
            if isinstance(solution, dict):
                return solution
            raise SolverProviderError("CapSolver task ready but solution payload missing")
        if status == "failed":
            code = result.get("errorCode") or "TASK_FAILED"
            desc = _redact(result.get("errorDescription"), key)
            raise SolverProviderError(f"CapSolver task failed ({code}): {desc}")
        # status == 'processing' (or transient unknown non-failed) -> keep waiting
        time.sleep(min(3.0, max(0.5, deadline - time.time())))
    raise SolverProviderError(f"CapSolver task timed out after {int(budget)}s")


def _extract_token(solution: Dict[str, Any], what: str) -> str:
    token = (
        solution.get("gRecaptchaResponse")
        or solution.get("token")
        or solution.get("response")
        or ""
    )
    if not token or not isinstance(token, str):
        raise SolverProviderError(f"CapSolver returned no token for {what}")
    return token


def solve_capsolver_recaptcha(
    sitekey: str,
    page_url: str,
    version: str = "v2",
    invisible: bool = False,
    action: Optional[str] = None,
    timeout: float = 120.0,
) -> str:
    task: Dict[str, Any] = {
        "type": "ReCaptchaV3TaskProxyLess" if version == "v3" else "ReCaptchaV2TaskProxyLess",
        "websiteURL": page_url,
        "websiteKey": sitekey,
    }
    if version == "v3":
        task["pageAction"] = action or "verify"
    elif invisible:
        task["isInvisible"] = True
    solution = solve_capsolver_task(task, timeout=timeout)
    return _extract_token(solution, "reCAPTCHA")


def solve_capsolver_turnstile(params: Dict[str, Any], timeout: float = 90.0) -> str:
    task: Dict[str, Any] = {
        "type": "AntiTurnstileTaskProxyLess",
        "websiteURL": params.get("pageurl") or params.get("url"),
        "websiteKey": params.get("sitekey") or params.get("websiteKey"),
    }
    if not task["websiteURL"] or not task["websiteKey"]:
        raise SolverProviderError("Turnstile task missing websiteURL or websiteKey")
    metadata: Dict[str, str] = {}
    if params.get("action"):
        metadata["action"] = str(params["action"])
    cdata = params.get("data") or params.get("cdata")
    if cdata:
        metadata["cdata"] = str(cdata)
    if metadata:
        task["metadata"] = metadata
    solution = solve_capsolver_task(task, timeout=timeout)
    return _extract_token(solution, "Turnstile")


# ---------------------------------------------------------------------------
# NoCaptcha AI REST client (verified against https://docs.nocaptchaai.com)
# ---------------------------------------------------------------------------
# Endpoints & auth:
#   POST /createTask      {"clientKey": KEY, "task": {...}}   -> taskId
#   POST /getTaskResult   {"clientKey": KEY, "taskId": ID}    -> status/solution
#   POST /solve           header "apikey: KEY"               -> sync solution
#                         multipart data={"method": "rcaudio"}, files={"audio": ...}
# Task types (documented):
#   TurnstileTaskProxyLess / CloudflareTurnstileTaskProxyLess -> solution.token
#   ReCaptchaV2Classification (questionType "33"/"44"/"split_33", cell base64s,
#   question) -> solution.objects (0-based indexes) or solution.hasObject (bools)
#   reCAPTCHA audio transcription -> POST /solve method=rcaudio -> solution str
#   reCAPTCHA v3 / hCaptcha token tasks: NOT supported by NoCaptcha AI.
# Error envelopes handled:
#   legacy: {"errorId": N, "errorCode": ..., "errorDescription": ...}
#   v2:     {"code": N, "msg": "...", "retryAfterSec": S}   (0/absent = success)

NOCAPTCHAAI_DEFAULT_BASE = "https://api.nocaptchaai.com"
_NC_TRANSIENT_CODES = {2, 16, 17, 18, 21}  # NO_SLOT_AVAILABLE, RATE_LIMITED, quota/service transient


def _nc_base_url() -> str:
    return (os.getenv("NOCAPTCHAAI_BASE_URL") or NOCAPTCHAAI_DEFAULT_BASE).rstrip("/")


def _nc_raise_error(code_int: int, msg: Any, retry_after: Any, secret: str):
    safe_msg = _redact(msg, secret)
    err = SolverProviderError(f"NoCaptcha AI {code_int}: {safe_msg}")
    err.code = code_int
    err.retry_after = retry_after
    raise err


def _parse_nc_response(resp: Any, secret: str) -> Dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        raise SolverProviderError(
            f"NoCaptcha AI non-JSON response (HTTP {getattr(resp, 'status_code', '?')})"
        ) from None
    if not isinstance(data, dict):
        raise SolverProviderError("NoCaptcha AI returned an unexpected response shape")

    raw_code = data.get("code")
    if raw_code is None:
        raw_code = data.get("errorId")
    try:
        code_int = int(raw_code or 0)
    except (TypeError, ValueError):
        code_int = 1 if raw_code else 0
    if code_int:
        label = data.get("msg") or data.get("errorCode") or data.get("errorDescription") or "ERROR"
        _nc_raise_error(code_int, label, data.get("retryAfterSec"), secret)
    return data


def _nc_post(endpoint: str, payload: Optional[Dict[str, Any]] = None, key: str = "", form=None, files=None, timeout: float = 30.0) -> Dict[str, Any]:
    url = f"{_nc_base_url()}/{endpoint.lstrip('/')}"
    try:
        resp = requests.post(
            url,
            json=payload if payload is not None and form is None else None,
            data=form,
            files=files,
            headers={"apikey": key} if (endpoint.strip("/") == "solve" or form is not None or files is not None) else None,
            timeout=max(5.0, float(timeout)),
        )
    except requests.RequestException as e:
        raise SolverProviderError(f"NoCaptcha AI network error: {_redact(e, key)}") from None
    return _parse_nc_response(resp, key)


def _nc_retry_sleep(err: Exception, deadline: float, default_wait: float = 3.0) -> bool:
    """Sleep for a transient error within remaining budget. Returns False if out of time."""
    remaining = deadline - time.time()
    if remaining <= 0.5:
        return False
    ra = getattr(err, "retry_after", None)
    try:
        wait = float(ra) if ra is not None else default_wait
    except (TypeError, ValueError):
        wait = default_wait
    time.sleep(max(0.5, min(wait, remaining - 0.2)))
    return time.time() < deadline


def solve_nocaptchaai_task(task: Dict[str, Any], timeout: float = 120.0) -> Dict[str, Any]:
    """Create a NoCaptcha AI async task and poll until ready. Returns ``solution``."""
    key = nc_api_key()
    if not key:
        raise SolverProviderError("NOCAPTCHAAI_API_KEY not configured")
    budget = max(15.0, float(timeout))
    deadline = time.time() + budget

    created = None
    for create_try in range(4):
        try:
            created = _nc_post("createTask", {"clientKey": key, "task": task}, key, timeout=30)
            break
        except SolverProviderError as e:
            if getattr(e, "code", None) in _NC_TRANSIENT_CODES and create_try < 3 and _nc_retry_sleep(e, deadline):
                continue
            raise
    if not created:
        raise SolverProviderError("NoCaptcha AI createTask failed (retry budget exhausted)")

    # Tolerate synchronous-ready create responses defensively
    if isinstance(created.get("solution"), dict) and created.get("status") == "ready":
        return created["solution"]

    task_id = created.get("taskId")
    if not task_id:
        raise SolverProviderError("NoCaptcha AI createTask returned no taskId")

    try:
        poll_interval = float(os.getenv("NOCAPTCHAAI_POLL_INTERVAL", "2.5"))
    except ValueError:
        poll_interval = 2.5
    poll_interval = max(1.0, poll_interval)
    time.sleep(min(poll_interval, max(0.5, deadline - time.time())))

    while time.time() < deadline:
        try:
            result = _nc_post("getTaskResult", {"clientKey": key, "taskId": task_id}, key, timeout=30)
        except SolverProviderError as e:
            if getattr(e, "code", None) in _NC_TRANSIENT_CODES and _nc_retry_sleep(e, deadline):
                continue
            raise

        status = result.get("status")
        if status == "ready":
            solution = result.get("solution")
            if isinstance(solution, dict):
                return solution
            raise SolverProviderError("NoCaptcha AI task ready but solution payload missing")
        if status == "failed":
            raise SolverProviderError(f"NoCaptcha AI task failed: {_redact(result, key)}")
        time.sleep(min(poll_interval, max(0.5, deadline - time.time())))
    raise SolverProviderError(f"NoCaptcha AI task timed out after {int(budget)}s")


def solve_nocaptchaai_turnstile(params: Dict[str, Any], timeout: float = 90.0) -> str:
    """Solve Turnstile via NoCaptcha AI ``TurnstileTaskProxyLess``.

    Note from official docs: Turnstile is billed $0.0005/solve from wallet balance
    (NOT subscription plan credits). Caller gates this with NOCAPTCHAAI_CF_BYPASS.
    Only documented task fields are sent to avoid ERROR_BAD_PARAMETERS (code 10).
    """
    url = params.get("pageurl") or params.get("url") or params.get("websiteURL")
    sitekey = params.get("sitekey") or params.get("websiteKey")
    if not url or not sitekey:
        raise SolverProviderError("Turnstile task missing websiteURL or websiteKey")
    task: Dict[str, Any] = {
        "type": params.get("task_type") or "TurnstileTaskProxyLess",
        "websiteURL": url,
        "websiteKey": sitekey,
    }
    solution = solve_nocaptchaai_task(task, timeout=timeout)
    token = solution.get("token") or solution.get("gRecaptchaResponse") or solution.get("response")
    if not token or not isinstance(token, str):
        raise SolverProviderError("NoCaptcha AI returned no Turnstile token")
    return token


def solve_nocaptchaai_audio(mp3_path: Optional[str] = None, mp3_bytes: Optional[bytes] = None, timeout: float = 60.0) -> str:
    """Transcribe reCAPTCHA audio MP3 via ``POST /solve`` multipart method=rcaudio.

    Uses ``apikey`` request header per official docs and returns digits/words string.
    """
    key = nc_api_key()
    if not key:
        raise SolverProviderError("NOCAPTCHAAI_API_KEY not configured")
    content = mp3_bytes
    if content is None:
        if not mp3_path:
            raise SolverProviderError("NoCaptcha AI audio solve needs mp3_path or mp3_bytes")
        with open(mp3_path, "rb") as f:
            content = f.read()
    if not content:
        raise SolverProviderError("Empty MP3 bytes for NoCaptcha AI audio solve")

    data = _nc_post(
        "solve",
        key=key,
        form={"method": "rcaudio"},
        files={"audio": ("challenge.mp3", content, "audio/mpeg")},
        timeout=min(60.0, max(15.0, float(timeout))),
    )
    sol = data.get("solution")
    if isinstance(sol, dict):
        sol = sol.get("text") or sol.get("transcript") or sol.get("solution")
    if sol and isinstance(sol, str) and sol.strip():
        return sol.strip()
    raise SolverProviderError("NoCaptcha AI audio solve returned an empty transcript")


def solve_nocaptchaai_grid(
    images_b64: list,
    question: str,
    question_type: str,
    website_url: str,
    timeout: float = 60.0,
) -> list[int]:
    """Solve a reCAPTCHA image grid via ``ReCaptchaV2Classification``.

    ``images_b64``: 9 (or 16 for '44', or 1 full image for 'split_33') base64 strings.
    Returns sorted unique 0-based tile indexes to click (empty list = skip/reload).
    """
    qt = str(question_type or "")
    if qt not in ("33", "44", "split_33"):
        raise SolverProviderError(f"Invalid reCAPTCHA questionType: {question_type}")
    expected = 16 if qt == "44" else 9
    imgs = list(images_b64 or [])
    if qt != "split_33" and len(imgs) != expected:
        raise SolverProviderError(f"Grid expects {expected} tile images, got {len(imgs)}")
    if qt == "split_33" and len(imgs) != 1:
        raise SolverProviderError("split_33 expects exactly 1 composite image")
    if not website_url:
        raise SolverProviderError("Grid solve missing websiteURL")

    task = {
        "type": "ReCaptchaV2Classification",
        "questionType": qt,
        "image": imgs,
        "question": (question or "Select all images matching the prompt").strip(),
        "websiteURL": website_url,
    }
    solution = solve_nocaptchaai_task(task, timeout=timeout)

    objects = solution.get("objects")
    has_object = solution.get("hasObject")
    indexes: list[int] = []
    if isinstance(objects, list):
        for v in objects:
            if isinstance(v, (int, float)) and int(v) == v:
                i = int(v)
                if 0 <= i < expected and i not in indexes:
                    indexes.append(i)
    elif isinstance(has_object, list):
        for i, flag in enumerate(has_object[:expected]):
            if flag and i not in indexes:
                indexes.append(i)
    return sorted(indexes)
