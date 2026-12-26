"""Regression tests for the Round-2 deep audit fixes (high + medium severity)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# 1. F2 — aggregator/shared-host company keys
# ---------------------------------------------------------------------------

def test_aggregator_urls_do_not_collapse_companies():
    import application_tracker as tracker
    for url in (
        "https://www.linkedin.com/jobs/view/111",
        "https://www.naukri.com/job/222",
        "https://www.instahyre.com/opportunity/333",
        "https://wellfound.com/jobs/444",
        "https://cutshort.io/job/555",
        "https://remoteok.com/remote-jobs/666",
    ):
        assert tracker.canonical_company_key(url) == "", url
    # Explicit company restores a stable per-employer key.
    assert tracker.canonical_company_key("https://www.linkedin.com/jobs/view/1", "Acme Corp") == "c:acmecorp"


def test_company_scoped_icims_and_eu_lever_hosts():
    import application_tracker as tracker
    assert tracker.canonical_company_key("https://careers-acme.icims.com/jobs/1") == "icims:acme"
    assert tracker.canonical_company_key("https://jobs-other.icims.com/jobs/2") == "icims:other"
    assert tracker.canonical_company_key("https://jobs.eu.lever.co/acme/abc") == "lever:acme"


def test_third_linkedin_job_from_other_company_not_cap_blocked(tmp_path):
    import application_tracker as tracker
    csv_file = tmp_path / "applied_jobs_log.csv"
    with open(csv_file, "w", encoding="utf-8") as f:
        f.write("Date,Job Title,URL,Status,Notes\n")
        f.write("2026-12-25 10:00:00,Dev,https://www.linkedin.com/jobs/view/1,Applied,ok\n")
        f.write("2026-12-25 10:00:00,Dev,https://www.linkedin.com/jobs/view/2,Applied,ok\n")
    ok, reason = tracker.check_company_cap(
        "https://www.linkedin.com/jobs/view/3", csv_path=str(csv_file))
    assert ok is True, reason


def test_cap_check_checks_canonical_before_raw_aggregator(monkeypatch):
    import main
    import application_tracker as tracker
    calls = []
    canonical = "https://job-boards.greenhouse.io/acme/jobs/1"
    monkeypatch.setattr(main, "_canonical_ats_url", lambda url: canonical)

    def fake_check(url, company=""):
        calls.append((url, company))
        if url == canonical:
            return False, "Company cap reached (2 applications in last 7 days)"
        return True, ""

    monkeypatch.setattr(tracker, "check_company_cap", fake_check)
    ok, reason = main._cap_check_url_and_canonical(
        "https://wellfound.com/jobs/aggregator-9", company="Acme")
    assert ok is False and "Company cap" in reason
    assert calls[0] == (canonical, "Acme")


# ---------------------------------------------------------------------------
# 2. F4 — cap-blocked ATS jobs are not marked seen / counted / alerted
# ---------------------------------------------------------------------------

def test_poll_and_enqueue_respects_cap_block(tmp_path, monkeypatch):
    import ats_board_feed as feed
    job = {
        "key": "greenhouse:acme:1", "ats_type": "greenhouse", "company": "Acme",
        "title": "Software Engineer", "url": "https://job-boards.greenhouse.io/acme/jobs/1",
        "location": "India", "description": "jd", "posted_ts": time.time(),
    }
    monkeypatch.setattr(feed, "is_enabled", lambda: True)
    monkeypatch.setattr(feed, "load_boards", lambda: [{"type": "greenhouse", "slug": "acme", "name": "Acme"}])
    monkeypatch.setattr(feed, "fetch_board", lambda b, timeout=10.0, session=None: [job])
    monkeypatch.setattr(feed, "matches_filters", lambda j, now_ts=None: True)
    notes = []
    state_path = str(tmp_path / "state.json")
    st = feed.poll_and_enqueue(
        enqueue_fn=lambda url: False,
        notify_fn=notes.append,
        session=object(),
        state_path=state_path,
    )
    assert st["enqueued"] == 0
    assert st["cap_skipped"] == 1
    assert notes == []
    state = json.loads(open(state_path).read())
    assert job["key"] not in state["seen_keys"]


def test_poll_and_enqueue_still_accepts_none_returning_enqueue(tmp_path, monkeypatch):
    """Backward compatibility: legacy enqueue_fn returning None still counts."""
    import ats_board_feed as feed
    job = {
        "key": "greenhouse:acme:2", "ats_type": "greenhouse", "company": "Acme",
        "title": "Software Engineer", "url": "https://job-boards.greenhouse.io/acme/jobs/2",
        "location": "India", "description": "jd", "posted_ts": time.time(),
    }
    monkeypatch.setattr(feed, "is_enabled", lambda: True)
    monkeypatch.setattr(feed, "load_boards", lambda: [{"type": "greenhouse", "slug": "acme", "name": "Acme"}])
    monkeypatch.setattr(feed, "fetch_board", lambda b, timeout=10.0, session=None: [job])
    monkeypatch.setattr(feed, "matches_filters", lambda j, now_ts=None: True)
    notes = []
    st = feed.poll_and_enqueue(
        enqueue_fn=lambda url: None,
        notify_fn=notes.append,
        session=object(),
        state_path=str(tmp_path / "state.json"),
    )
    assert st["enqueued"] == 1 and len(notes) == 1


# ---------------------------------------------------------------------------
# 3. F5 — negated submission wording must not count as confirmed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "The application could not be submitted because of a CAPTCHA.",
    "I was unable to get the application submitted.",
    "The form was not fully submitted.",
    "Application submission failed; sign in required.",
])
def test_negated_submission_is_not_confirmed(text):
    import browser_use_applier as bu
    assert bu._is_submission_failure(text) is True
    assert bu._has_submission_confirmation(text) is False


def test_positive_submission_confirmation():
    import browser_use_applier as bu
    assert bu._has_submission_confirmation(
        "Application submitted successfully. Thank you for applying.") is True
    assert bu._has_submission_confirmation("I have applied successfully.") is True


def test_browser_use_step_callback_reads_thinking_and_rotates_on_result_error(tmp_path, monkeypatch):
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)
    (tmp_path / "profile.json").write_text(json.dumps(
        {"full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    tried = []
    thoughts = []

    def fake_chat_google(**kw):
        tried.append(kw["api_key"])
        return object()

    class FakeHistory:
        def __init__(self, text):
            self._text = text

        def is_done(self): return True
        def final_result(self): return self._text
        def screenshot_paths(self, **kw): return []
        def screenshots(self, **kw): return []

    class FakeAgent:
        def __init__(self, **kwargs):
            self._cb = kwargs.get("register_new_step_callback")

        async def run(self, **kwargs):
            if self._cb:
                await self._cb(SimpleNamespace(), SimpleNamespace(thinking="fill the form"), 0)
            if tried[-1] == "bad-key":
                return FakeHistory("API key not valid — could not run")
            return FakeHistory("Application submitted successfully")

    async def step_cb(n, thought):
        thoughts.append(thought)

    monkeypatch.setattr(bu, "ChatGoogle", fake_chat_google, raising=False)
    monkeypatch.setattr(bu, "Agent", FakeAgent, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "bad-key,good-key")
    applier = bu.BrowserUseJobApplier(dry_run=False)
    monkeypatch.setattr(applier, "_record_applied_job", lambda *a: None)
    res = asyncio.run(applier.apply_async("https://example.com/j/1", "Dev", "Acme", step_callback=step_cb))
    assert tried == ["bad-key", "good-key"]
    assert res["status"] == "success" and res["submitted"] is True
    assert "fill the form" in thoughts


def test_prompt_does_not_render_missing_fields_as_none(tmp_path, monkeypatch):
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    (tmp_path / "profile.json").write_text(json.dumps(
        {"full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    prompt = bu.BrowserUseJobApplier(dry_run=False)._build_task_prompt(
        "https://example.com/j/1", "Dev", "Acme")
    assert ": None" not in prompt
    assert "No resume file available" in prompt


def test_browser_profile_uses_proxy_persistent_profile_and_turnstile(tmp_path, monkeypatch):
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    (tmp_path / "profile.json").write_text(json.dumps(
        {"full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    monkeypatch.setenv("PLAYWRIGHT_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("BROWSER_USE_USER_DATA_DIR", str(tmp_path / "bu_profile"))
    kw = bu.BrowserUseJobApplier(dry_run=False)._browser_profile_kwargs()
    assert kw["user_data_dir"] == str(tmp_path / "bu_profile")
    assert kw["proxy"] == {"server": "http://127.0.0.1:8080"} or getattr(kw["proxy"], "server", "") == "http://127.0.0.1:8080"
    assert any(str(a).startswith("--load-extension=") for a in kw["args"])
    assert "DryRunGuard" in bu._DRY_RUN_GUARD_JS


# ---------------------------------------------------------------------------
# 4. Instahyre — no hardcoded email, cap guard, accounting, Markdown escaping
# ---------------------------------------------------------------------------

def test_instahyre_requires_configured_email(monkeypatch):
    import instahyre_engine as ie
    monkeypatch.delenv("INSTAHYRE_EMAIL", raising=False)
    ok, msg, jobs = ie.run_instahyre_mass_apply(email=None, password="secret")
    assert ok is False and jobs == []
    assert "email" in msg.lower()


def test_instahyre_guard_blocks_cap(monkeypatch):
    import instahyre_engine as ie
    import application_tracker as tracker
    monkeypatch.setattr(tracker, "check_company_cap", lambda url, company="": (False, "Company cap reached"))
    allowed, reason = ie._default_instahyre_guard(
        "https://www.instahyre.com/opportunity/1", "Dev", "Acme")
    assert allowed is False and "cap" in reason.lower()


def test_instahyre_guard_requires_approval(monkeypatch):
    import instahyre_engine as ie
    import application_tracker as tracker
    import apply_approval
    monkeypatch.setattr(tracker, "check_company_cap", lambda url, company="": (True, ""))
    monkeypatch.setattr(apply_approval, "approval_required", lambda: True)
    created = {}

    class FakeReq:
        id = "r1"
        remaining_sec = 10

    monkeypatch.setattr(apply_approval, "create_request",
                        lambda *a, **k: created.setdefault("req", FakeReq()))
    monkeypatch.setattr(apply_approval, "wait_for_decision", lambda req, keep_alive=None: "skip")
    allowed, reason = ie._default_instahyre_guard(
        "https://www.instahyre.com/opportunity/2", "Dev", "Acme")
    assert allowed is False and "approval" in reason.lower()


def test_instahyre_accounting_and_markdown_escape(monkeypatch):
    import instahyre_engine as ie
    captured = {}
    fake_main = SimpleNamespace(log_job=lambda *a, **k: captured.update(args=a, kwargs=k))
    monkeypatch.setitem(sys.modules, "main", fake_main)
    ie._default_record_applied({"url": "https://www.instahyre.com/o/1", "title": "Dev", "company": "Acme_Inc"})
    assert captured["args"][0] == "https://www.instahyre.com/o/1"
    assert captured["kwargs"]["company"] == "Acme_Inc"
    assert captured["kwargs"]["source"] == "instahyre"
    assert ie._md_escape("Acme_Inc *Now*") == "Acme\\_Inc \\*Now\\*"


# ---------------------------------------------------------------------------
# 5. F5 — dashboard AI retry honors BROWSER_USE_DRY_RUN
# ---------------------------------------------------------------------------

def test_api_ai_retry_honors_env_dry_run(tmp_path, monkeypatch):
    import main
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("BROWSER_USE_DRY_RUN", "1")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    fake_py = tmp_path / "fake_applier_python"
    fake_py.write_text("#!/bin/sh\n")
    fake_py.chmod(0o755)
    monkeypatch.setenv("APPLIER_PYTHON", str(fake_py))
    seen = {}

    def fake_run(url, title=None, company=None, dry_run=True, **kw):
        seen["dry_run"] = dry_run
        return {"status": "dry_run", "submitted": False, "message": "preview"}

    monkeypatch.setattr(main, "run_ai_agent_apply", fake_run)
    monkeypatch.setattr(main, "DASHBOARD_TOKEN", "offline-admin")
    with main.app.test_client() as client:
        client.post("/api/ai_retry", json={"url": "https://example.com/ai/dry"},
                    headers={"X-Admin-Token": "offline-admin"})
        for _ in range(30):
            if seen:
                break
            time.sleep(0.05)
    assert seen.get("dry_run") is True


# ---------------------------------------------------------------------------
# 6. F3 — proof only on confirmed submission, aliases, AI guard
# ---------------------------------------------------------------------------

def test_proof_alias_maps_original_and_canonical(tmp_path, monkeypatch):
    import proof_store
    monkeypatch.chdir(tmp_path)
    shots = tmp_path / "screenshots"
    shots.mkdir()
    src = shots / "shot.png"
    src.write_bytes(b"\x89PNG\r\n\x1a\n")
    original = "https://www.linkedin.com/jobs/view/123"
    canonical = "https://job-boards.greenhouse.io/acme/jobs/9"
    fname = proof_store.record_screenshot(
        canonical, str(src), "applied", alias_urls=[original])
    assert fname
    assert proof_store.get_screenshot_filename(canonical) == fname
    assert proof_store.get_screenshot_filename(original) == fname


def test_ai_proof_not_recorded_for_unsubmitted_run(tmp_path, monkeypatch):
    import main
    import proof_store
    monkeypatch.chdir(tmp_path)
    shot = tmp_path / "s.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n")

    class FakeApplier:
        def __init__(self, dry_run=False):
            self.dry_run = dry_run

        def apply_sync(self, *a, **k):
            if self.dry_run:
                return {"status": "dry_run", "dry_run": True, "submitted": False,
                        "screenshot": str(shot), "message": "preview"}
            return {"status": "incomplete", "submitted": False,
                    "screenshot": str(shot), "message": "could not be submitted"}

    res = main._run_ai_agent_once(
        "https://example.com/j/fail", "Dev", "Acme", False, True, FakeApplier)
    assert "proof_file" not in res
    assert proof_store.get_screenshot_filename("https://example.com/j/fail") is None

    res2 = main._run_ai_agent_once(
        "https://example.com/j/preview", "Dev", "Acme", True, True, FakeApplier)
    assert res2["proof_file"].startswith("preview_")


# ---------------------------------------------------------------------------
# 7. F1/F2 — retry worker clears approval-skipped and cap-blocked entries
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("outcome,reason", [
    ("approval_skipped", "Approval skipped by user"),
    ("blocked_by_cap", "Company cap reached"),
])
def test_retry_worker_clears_intentional_skips(tmp_path, monkeypatch, outcome, reason):
    import retry_fallback as rf
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RETRY_QUEUE_FILE", str(tmp_path / "retry_queue.json"))
    rf.COOLDOWN_UNTIL = 0.0
    url = "https://example.com/j/retry-skip"
    rf.enqueue_retry(url, reason="blocked", job_description="Python JD",
                     next_attempt_at=time.time() - 1)
    logs = []

    def apply_fn(u, job_description="", prefer_paid_captcha=False):
        return False

    def log_fn(*a, **k):
        logs.append((a, k))

    out = rf.process_retry_queue(
        apply_fn, log_fn=log_fn,
        outcome_fn=lambda: {"outcome": outcome, "reason": reason})
    assert out == {"ran": 1, "succeeded": 0, "failed": 0, "skipped_busy": 0}
    assert json.loads(open(tmp_path / "retry_queue.json").read()) == {}
    assert logs and logs[0][0][2] is False
    assert "Skipped" in logs[0][0][3]


# ---------------------------------------------------------------------------
# 8. F4 — location filter, greenhouse age, alert URL/row
# ---------------------------------------------------------------------------

def test_location_filter_does_not_match_substrings_or_title_with_location():
    import ats_board_feed as feed
    assert feed.matches_filters(
        {"title": "Software Engineer", "location": "Indianapolis, IN", "posted_ts": 0},
        keywords="*", locations="india,remote", max_age_days=0) is False
    assert feed.matches_filters(
        {"title": "India Sales Manager", "location": "New York, NY", "posted_ts": 0},
        keywords="*", locations="india,remote", max_age_days=0) is False
    assert feed.matches_filters(
        {"title": "Software Engineer", "location": "Bengaluru, India", "posted_ts": 0},
        keywords="*", locations="india,remote", max_age_days=0) is True


def test_greenhouse_age_uses_first_published(monkeypatch):
    import ats_board_feed as feed
    payload = {"jobs": [{
        "id": 1, "title": "Dev", "location": {"name": "India"}, "content": "x",
        "updated_at": "2026-12-20T00:00:00Z",
        "first_published": "2025-01-01T00:00:00Z",
    }]}
    monkeypatch.setattr(feed, "_get_json", lambda url, timeout=10.0, session=None: payload)
    jobs = feed.fetch_board({"type": "greenhouse", "slug": "acme", "name": "Acme"})
    assert jobs[0]["posted_ts"] < time.time() - 200 * 86400


def test_ats_alert_includes_url_and_logs_alerted(monkeypatch):
    import main
    sent = []
    logged = []

    class FakeBot:
        def send_message(self, chat, text, **kw):
            sent.append(text)

    monkeypatch.setattr(main, "bot", FakeBot())
    monkeypatch.setattr(main, "load_chat_id", lambda: "123")
    monkeypatch.setattr(main, "log_job", lambda *a, **k: logged.append((a, k)))
    job = {"url": "https://job-boards.greenhouse.io/acme/jobs/7",
           "title": "Software Engineer", "company": "Acme", "ats_type": "greenhouse",
           "location": "India"}
    main._ats_feed_notify(job)
    assert sent and "https://job-boards.greenhouse.io/acme/jobs/7" in sent[0]
    assert logged and logged[0][1].get("status_label") == "Alerted"
