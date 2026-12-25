"""Shared python-jobspy wrapper with LinkedIn HTTP 429 cooldown protection.

Why this exists:
JobSpy's LinkedIn scraper catches HTTP 429 rate limits internally, logs them on
its own non-propagating logger (``JobSpy:Linkedin`` / ``JobSpy:LinkedIn``), and
returns a partial DataFrame. Callers therefore keep sending LinkedIn requests on
every query even while LinkedIn is actively rate-limiting the VM's IP address.

This module wraps ``jobspy.scrape_jobs``:
- temporarily attaches a logging handler to JobSpy loggers to detect LinkedIn 429
  errors reliably (without parsing stdout or monkeypatching JobSpy internals);
- persists an exponential-backoff cooldown in a small local JSON file
  (default: 30 min, doubling per consecutive 429 up to a 4h cap);
- removes ``linkedin`` from ``site_name`` while the cooldown is active, so Indeed
  and other boards keep running without wasted 10s timeouts and log spam;
- resets the failure counter as soon as a LinkedIn request completes without a
  429 error.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time

STATE_FILENAME = "jobspy_linkedin_cooldown.json"
BASE_COOLDOWN_SECONDS = 30 * 60
MAX_COOLDOWN_SECONDS = 4 * 60 * 60

_LOCK = threading.Lock()


def _state_path(state_path: str | None = None) -> str:
    return state_path or os.path.join(os.getcwd(), STATE_FILENAME)


def _load_state(state_path: str | None = None) -> dict:
    p = _state_path(state_path)
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict, state_path: str | None = None) -> None:
    p = _state_path(state_path)
    tmp = f"{p}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp, p)
    except Exception as exc:
        print(f"[JobSpyGuard] Could not persist cooldown state: {exc}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def linkedin_cooldown_remaining(state_path: str | None = None, now: float | None = None) -> float:
    """Seconds remaining on the LinkedIn cooldown (0.0 when LinkedIn is allowed)."""
    current = time.time() if now is None else now
    until = float(_load_state(state_path).get("cooldown_until", 0) or 0)
    return max(0.0, until - current)


def _site_key(site) -> str:
    """Normalize a site string or JobSpy Site enum to a lowercase key."""
    val = getattr(site, "value", site)
    return str(val or "").strip().lower()


def _is_linkedin(site) -> bool:
    return "linkedin" in _site_key(site)


def _jobspy_loggers() -> list[logging.Logger]:
    names = {"JobSpy:Linkedin", "JobSpy:LinkedIn"}
    for name in list(logging.root.manager.loggerDict):
        if isinstance(name, str) and name.lower().startswith("jobspy"):
            names.add(name)
    return [logging.getLogger(n) for n in sorted(names)]


class _LinkedIn429Handler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.rate_limited = False

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage().lower()
            origin = f"{record.name} {msg}".lower()
            if "linkedin" not in origin and "jobspy" not in record.name.lower():
                return
            if "429" in msg or "too many requests" in msg or "blocked by linkedin" in msg:
                self.rate_limited = True
        except Exception:
            pass


def scrape_jobs_with_guard(site_name=None, *args, state_path=None,
                           base_cooldown: int = BASE_COOLDOWN_SECONDS,
                           max_cooldown: int = MAX_COOLDOWN_SECONDS, **kwargs):
    """Drop-in wrapper around ``jobspy.scrape_jobs`` with LinkedIn 429 backoff.

    Supports ``site_name`` as a string, list of strings, or JobSpy ``Site`` enum.
    Returns a pandas DataFrame just like ``jobspy.scrape_jobs``.
    """
    import jobspy

    original_sites = site_name
    if isinstance(site_name, (list, tuple, set)):
        sites_list = list(site_name)
        had_linkedin = any(_is_linkedin(s) for s in sites_list)
        non_linkedin = [s for s in sites_list if not _is_linkedin(s)]
        all_string_sites = all(isinstance(s, str) for s in sites_list)
    elif site_name is None:
        sites_list, had_linkedin, non_linkedin, all_string_sites = None, False, None, True
    else:
        had_linkedin = _is_linkedin(site_name)
        sites_list = [site_name]
        non_linkedin = [] if had_linkedin else [site_name]
        all_string_sites = isinstance(site_name, str)

    remaining = linkedin_cooldown_remaining(state_path)
    skipped_linkedin = False
    effective_sites = original_sites

    if had_linkedin and remaining > 0:
        skipped_linkedin = True
        print(f"[JobSpyGuard] LinkedIn rate-limit cooldown active ({int(remaining)}s left); "
              f"querying remaining sites only.")
        if non_linkedin is None:
            # site_name was explicitly 'linkedin' (string) — nothing left to query.
            effective_sites = []
        else:
            effective_sites = non_linkedin if isinstance(original_sites, (list, tuple, set)) else (
                non_linkedin[0] if non_linkedin else []
            )
            if non_linkedin and all_string_sites:
                effective_sites = [str(s) for s in effective_sites]

    # If LinkedIn was the only requested site and it is cooling down, return an
    # empty DataFrame immediately instead of making a network request.
    linkedin_only_skipped = skipped_linkedin and (
        (isinstance(effective_sites, list) and not effective_sites)
        or (not isinstance(effective_sites, (list, tuple, set)) and not effective_sites)
    )
    if linkedin_only_skipped:
        import pandas as pd
        return pd.DataFrame()

    handler = _LinkedIn429Handler()
    loggers = _jobspy_loggers()
    root_logger = logging.getLogger()
    for lg in loggers:
        lg.addHandler(handler)
    root_logger.addHandler(handler)
    try:
        df = jobspy.scrape_jobs(site_name=effective_sites, *args, **kwargs)
    finally:
        for lg in loggers:
            lg.removeHandler(handler)
        root_logger.removeHandler(handler)

    with _LOCK:
        st = _load_state(state_path)
        if handler.rate_limited:
            failures = int(st.get("consecutive_429", 0) or 0) + 1
            delay = min(max_cooldown, base_cooldown * (2 ** min(failures - 1, 10)))
            st = {
                "cooldown_until": time.time() + delay,
                "consecutive_429": failures,
                "last_429_at": time.time(),
            }
            _save_state(st, state_path)
            print(f"[JobSpyGuard] LinkedIn returned HTTP 429 (#{failures}); cooling down for {int(delay // 60)} min.")
        elif had_linkedin and not skipped_linkedin:
            # A real LinkedIn request ran and did not hit 429 — clear failure history.
            if st.get("consecutive_429") or st.get("cooldown_until"):
                _save_state({"cooldown_until": 0, "consecutive_429": 0}, state_path)

    return df
