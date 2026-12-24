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


def requested_provider() -> str:
    raw = (os.getenv("CAPTCHA_PROVIDER") or "auto").strip().lower()
    if raw in ("2captcha", "twocaptcha", "2cap"):
        return "2captcha"
    if raw in ("capsolver", "cap", "cs"):
        return "capsolver"
    return "auto"


def resolve_provider(kind: str = "") -> str:
    """Resolve which paid provider to use: '2captcha' or 'capsolver'.

    ``auto``: prefers 2captcha when its key is present (supports reCAPTCHA,
    hCaptcha and Turnstile), otherwise CapSolver when its key is present.
    """
    pref = requested_provider()
    if pref == "2captcha":
        return "2captcha"
    if pref == "capsolver":
        return "capsolver"
    if tc_api_key():
        return "2captcha"
    if cs_api_key():
        return "capsolver"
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
    return tc_ok or cs_ok


def active_label(twocaptcha_lib_available: bool = True) -> str:
    prov = resolve_provider()
    if prov == "2captcha" and twocaptcha_lib_available and tc_api_key():
        return "2captcha"
    if prov == "capsolver" and cs_api_key():
        return "capsolver"
    if cs_api_key():
        return "capsolver"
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
