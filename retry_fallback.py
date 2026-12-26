"""
Retry queue, checkpoint cleanup, and cold-email dedupe for job applications.

Pure helper module — does NOT import ``main`` so it can be tested offline and
imported from anywhere without circular-import risk.

Storage formats (all backward compatible):
- ``retry_queue.json``: ``{job_url: {"attempts", "reason", "timestamp",
  "next_attempt_at", "last_failure_ts", "title", "company", "job_description"}}``
  Legacy entries with only ``timestamp`` remain readable (due when older than
  ``RETRY_MIN_AGE_SECONDS``, default 1800s).
- ``checkpoints.json``: ``{job_url: step}`` (legacy file; entries are removed so
  a fresh browser session never skips steps on page 1).
- ``cold_email_log.json``: ``{job_key: {"at", "email"}}`` dedupe so retries never
  send duplicate cold emails for the same job.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

_LOCK = threading.RLock()
COOLDOWN_UNTIL = 0.0
COOLDOWN_LOCK = threading.Lock()
NO_RETRY_URLS = set()  # Permanent failures (e.g. HTTP 404 deleted job) — never auto-retry

RETRY_QUEUE_FILE = "retry_queue.json"
CHECKPOINTS_FILE = "checkpoints.json"
COLD_EMAIL_LOG_FILE = "cold_email_log.json"


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _queue_path(path: Optional[str] = None) -> str:
    return path or os.getenv("RETRY_QUEUE_FILE", RETRY_QUEUE_FILE)


def _load_dict(path: str) -> Dict[str, Any]:
    import json
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"[RetryFallback] Failed reading {path}: {str(e)[:80]}")
    return {}


def _save_dict(path: str, data: Dict[str, Any]) -> None:
    import json
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[RetryFallback] Failed writing {path}: {str(e)[:80]}")


# ---------------------------------------------------------------------------
# Global cooldown (rate-limit backpressure shared by worker & retry loop)
# ---------------------------------------------------------------------------
def set_global_cooldown(seconds: float) -> float:
    global COOLDOWN_UNTIL
    deadline = time.time() + max(0.0, float(seconds))
    with COOLDOWN_LOCK:
        if deadline > COOLDOWN_UNTIL:
            COOLDOWN_UNTIL = deadline
        return max(0.0, COOLDOWN_UNTIL - time.time())


def cooldown_remaining() -> float:
    with COOLDOWN_LOCK:
        return max(0.0, COOLDOWN_UNTIL - time.time())


# ---------------------------------------------------------------------------
# Retry queue CRUD
# ---------------------------------------------------------------------------
def backoff_for_attempt(attempts: int) -> int:
    """Backoff in seconds after N failed attempts: 30m -> 1h -> 2h."""
    schedule = _env_int("RETRY_FIRST_DELAY", 1800, 1), 3600, 7200
    idx = min(max(0, int(attempts) - 1), len(schedule) - 1)
    return int(schedule[idx])


def enqueue_retry(
    job_url: str,
    reason: str = "",
    title: str = "",
    company: str = "",
    job_description: str = "",
    delay_seconds: Optional[float] = None,
    next_attempt_at: Optional[float] = None,
    path: Optional[str] = None,
) -> bool:
    """
    Insert or update a failed job in the retry queue.

    - Preserves ``attempts`` across updates; increments once per failure event
      (merges duplicate failure notifications within a 10-second window).
    - Returns False (and removes/skips storing) once ``MAX_RETRY_ATTEMPTS``
      (default 4) failures have been reached, so hopeless jobs stop burning API calls.
    - Never raises on I/O or bad input.
    """
    if not job_url or not isinstance(job_url, str) or job_url in NO_RETRY_URLS:
        return False
    max_attempts = _env_int("MAX_RETRY_ATTEMPTS", 4, 1)
    now = time.time()
    qpath = _queue_path(path)
    with _LOCK:
        q = _load_dict(qpath)
        prev = q.get(job_url) if isinstance(q.get(job_url), dict) else None
        if prev is None:
            attempts = 1
        else:
            last_ts = float(prev.get("last_failure_ts") or 0)
            if now - last_ts < 10.0:
                attempts = int(prev.get("attempts", 1))
            else:
                attempts = int(prev.get("attempts", 0)) + 1

        if attempts > max_attempts:
            if prev is not None:
                q.pop(job_url, None)
                _save_dict(qpath, q)
            print(f"[Retry] Giving up on {job_url[:80]} after {max_attempts} failed attempts ({reason[:80]})")
            return False

        delay = float(delay_seconds) if delay_seconds is not None else float(backoff_for_attempt(attempts))
        computed_next = next_attempt_at if next_attempt_at is not None else (now + delay)
        if prev is not None and now - float(prev.get("last_failure_ts") or 0) < 10.0:
            # Keep the earlier scheduled time on duplicate notifications.
            computed_next = min(float(prev.get("next_attempt_at", computed_next)), computed_next)

        entry = dict(prev) if prev else {}
        entry.update({
            "attempts": attempts,
            "reason": (reason or entry.get("reason") or "unspecified")[:200],
            "timestamp": float(entry.get("timestamp") or now),
            "last_failure_ts": now,
            "next_attempt_at": float(computed_next),
        })
        if title:
            entry["title"] = str(title)[:200]
        if company:
            entry["company"] = str(company)[:200]
        if job_description:
            # Never overwrite real JD text with generic placeholders like "Retried".
            jd = str(job_description)
            if jd.strip().lower() not in ("retried", "retry", "manual application"):
                entry["job_description"] = jd[:6000]
        entry.setdefault("job_description", "")
        entry.setdefault("title", "")
        entry.setdefault("company", "")
        q[job_url] = entry
        _save_dict(qpath, q)
        return True


def mark_no_retry(job_url: str) -> None:
    """Mark a URL as permanently unretryable for this process (e.g. 404)."""
    if job_url:
        NO_RETRY_URLS.add(job_url)
        clear_retry(job_url)


def needs_retry_enqueue(job_url: str, window_seconds: float = 10.0, path: Optional[str] = None) -> bool:
    """True when no fresh failure was already recorded for ``job_url`` recently."""
    if not job_url or job_url in NO_RETRY_URLS:
        return False
    qpath = _queue_path(path)
    with _LOCK:
        entry = _load_dict(qpath).get(job_url)
    if not isinstance(entry, dict):
        return True
    return (time.time() - float(entry.get("last_failure_ts") or 0)) >= window_seconds


def clear_retry(job_url: str, path: Optional[str] = None) -> bool:
    """Remove a job from the retry queue (e.g. after confirmed submission)."""
    if not job_url:
        return False
    qpath = _queue_path(path)
    with _LOCK:
        q = _load_dict(qpath)
        if job_url in q:
            q.pop(job_url, None)
            _save_dict(qpath, q)
            return True
    return False


def is_due(entry: Dict[str, Any], now_ts: float) -> bool:
    if "next_attempt_at" in entry:
        try:
            return now_ts >= float(entry["next_attempt_at"])
        except (TypeError, ValueError):
            return True
    min_age = _env_int("RETRY_MIN_AGE_SECONDS", 1800, 1)
    try:
        return now_ts - float(entry.get("timestamp", 0)) >= min_age
    except (TypeError, ValueError):
        return True


# ---------------------------------------------------------------------------
# Checkpoint cleanup (fresh browser sessions must start at step 0)
# ---------------------------------------------------------------------------
def clear_checkpoint(job_url: str, path: Optional[str] = None) -> bool:
    """Remove any persisted step checkpoint for ``job_url``. Never raises."""
    cpath = path or os.getenv("CHECKPOINTS_FILE", CHECKPOINTS_FILE)
    with _LOCK:
        try:
            import json
            if not os.path.exists(cpath):
                return False
            with open(cpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or job_url not in data:
                return False
            data.pop(job_url, None)
            if data:
                _save_dict(cpath, data)
            else:
                os.remove(cpath)
            return True
        except Exception as e:
            print(f"[Checkpoint] Cleanup failed for {job_url[:60]}: {str(e)[:60]}")
            return False


# ---------------------------------------------------------------------------
# Cold email dedupe (never send the same job 4 cold emails across retries)
# ---------------------------------------------------------------------------
def _cold_key(job_url: str) -> str:
    try:
        from application_tracker import canonical_job_key
        return canonical_job_key(job_url) or job_url
    except Exception:
        return job_url


def was_cold_email_sent(job_url: str, path: Optional[str] = None) -> bool:
    ppath = path or os.getenv("COLD_EMAIL_LOG_FILE", COLD_EMAIL_LOG_FILE)
    with _LOCK:
        return _cold_key(job_url) in _load_dict(ppath)


def mark_cold_email_sent(job_url: str, email: str = "", path: Optional[str] = None) -> None:
    ppath = path or os.getenv("COLD_EMAIL_LOG_FILE", COLD_EMAIL_LOG_FILE)
    with _LOCK:
        data = _load_dict(ppath)
        data[_cold_key(job_url)] = {"at": time.time(), "email": email}
        _save_dict(ppath, data)


# ---------------------------------------------------------------------------
# Retry queue processor (decoupled from Telegram scraping)
# ---------------------------------------------------------------------------
def process_retry_queue(
    apply_fn: Callable[..., Any],
    log_fn: Optional[Callable[..., Any]] = None,
    on_rate_limit: Optional[Callable[[str], None]] = None,
    is_busy: Optional[Callable[[], bool]] = None,
    max_per_cycle: int = 3,
    path: Optional[str] = None,
    outcome_fn: Optional[Callable[[], Any]] = None,
) -> Dict[str, int]:
    """
    Run due retries with strategy escalation and clean metadata logging.

    - ``apply_fn(job_url, job_description=..., prefer_paid_captcha=...)``
    - Escalates: attempts>=2 → ``prefer_paid_captcha=True`` (paid solver before
      free click loop).
    - Global cooldown from ``set_global_cooldown`` pauses new retries without
      aborting any caller's job scraping.
    - ``GEMINI_RATE_LIMIT`` sets a 15-minute cooldown, breaks this retry cycle
      (does NOT touch the channel scraper), and leaves the entry in the queue.
    - Logging preserves the real job description / title (never the string
      ``"Retried"`` as ``job_text``).
    """
    summary = {"ran": 0, "succeeded": 0, "failed": 0, "skipped_busy": 0}
    if cooldown_remaining() > 0:
        return summary
    now_ts = time.time()
    qpath = _queue_path(path)
    with _LOCK:
        q = _load_dict(qpath)
        due_urls = [u for u, d in q.items() if isinstance(d, dict) and is_due(d, now_ts)]

    for job_url in due_urls[: max(0, int(max_per_cycle))]:
        if cooldown_remaining() > 0:
            break
        if is_busy is not None and is_busy():
            summary["skipped_busy"] += 1
            continue
        with _LOCK:
            entry = dict(_load_dict(qpath).get(job_url) or {})
        if not entry:
            continue

        prev_next = entry.get("next_attempt_at")
        jd = entry.get("job_description") or entry.get("title") or ""
        attempts = int(entry.get("attempts", 1))
        prefer_paid = attempts >= 2
        summary["ran"] += 1
        try:
            ok = bool(apply_fn(job_url, job_description=jd, prefer_paid_captcha=prefer_paid))
        except Exception as e:
            msg = str(e)
            if "GEMINI_RATE_LIMIT" in msg:
                set_global_cooldown(900)
                # Ensure job stays queued for after cooldown without bumping attempts repeatedly.
                enqueue_retry(job_url, reason="gemini_rate_limit", job_description=jd,
                              title=entry.get("title", ""), company=entry.get("company", ""),
                              delay_seconds=900, path=qpath)
                if on_rate_limit is not None:
                    try:
                        on_rate_limit(job_url)
                    except Exception:
                        pass
                summary["failed"] += 1
                break
            ok = False
            if not ok:
                # If apply_fn did not record this failure itself, record it here.
                with _LOCK:
                    cur = _load_dict(qpath).get(job_url)
                if not cur or cur.get("next_attempt_at") == prev_next:
                    enqueue_retry(job_url, reason=f"retry_exception: {msg[:100]}", job_description=jd,
                                  title=entry.get("title", ""), company=entry.get("company", ""), path=qpath)
                summary["failed"] += 1
                continue

        if ok:
            clear_retry(job_url, path=qpath)
            summary["succeeded"] += 1
            if log_fn is not None:
                try:
                    log_text = entry.get("job_description") or entry.get("title") or f"Job at {job_url}"
                    log_fn(job_url, log_text, True, "Auto applied on retry", company=entry.get("company") or None)
                except Exception as le:
                    print(f"[Retry] log_fn failed: {str(le)[:80]}")
        else:
            # F1/F2: an approval-skipped or cap-blocked job was intentionally not
            # submitted. Never re-enqueue it (the user said no / the quota is
            # full) and record a Skipped row instead of burning retry attempts.
            _outcome = {}
            if outcome_fn is not None:
                try:
                    _outcome = outcome_fn() or {}
                except Exception:
                    _outcome = {}
            if not isinstance(_outcome, dict):
                _outcome = {"outcome": str(_outcome)}
            _kind = str(_outcome.get("outcome") or "")
            if _kind in ("approval_skipped", "blocked_by_cap"):
                clear_retry(job_url, path=qpath)
                if log_fn is not None:
                    try:
                        log_text = entry.get("job_description") or entry.get("title") or f"Job at {job_url}"
                        _reason = str(_outcome.get("reason") or (
                            "Approval not granted" if _kind == "approval_skipped"
                            else "Company cap reached"))
                        log_fn(job_url, log_text, False,
                               f"Skipped (retry): {_reason}"[:180],
                               company=entry.get("company") or None)
                    except Exception:
                        pass
                continue
            summary["failed"] += 1
            with _LOCK:
                cur = _load_dict(qpath).get(job_url)
            # If apply_fn returned False without recording a new attempt, reschedule here.
            if not cur or cur.get("next_attempt_at") == prev_next:
                enqueue_retry(job_url, reason="retry_returned_false", job_description=jd,
                              title=entry.get("title", ""), company=entry.get("company", ""), path=qpath)
            else:
                # Also log failed retry attempts for visibility.
                if log_fn is not None:
                    try:
                        log_text = entry.get("job_description") or entry.get("title") or f"Job at {job_url}"
                        log_fn(job_url, log_text, False, "Retry still blocked/unsuccessful", is_failed=True,
                               company=entry.get("company") or None)
                    except Exception:
                        pass
    return summary
