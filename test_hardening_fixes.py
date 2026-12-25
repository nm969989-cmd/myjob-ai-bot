"""Regression tests for the deep-check hardening fixes (F1-F5, Turnstile, filters)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

import application_tracker as tracker
import ats_board_feed as feed
import proof_store
import turnstile_patch


# ---------------------------------------------------------------------------
# F2 — canonical company keys for shared ATS hosts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://careers.smartrecruiters.com/AcmeCorp/jobs/1", "sr:acmecorp"),
    ("https://jobs.icims.com/jobs/123/job", "icims:jobs"),
    ("https://acme.teamtailor.com/jobs/42", "tt:acme"),
    ("https://acme.recruitee.com/o/engineer", "recruitee:acme"),
    ("https://acme.successfactors.eu/careers/job/1", "sf:acme"),
    ("https://acme.greenhouse.io/jobs/7", "gh:acme"),
    ("https://jobs.lever.co/paytm/123", "lever:paytm"),
])
def test_canonical_company_key_extended_ats_hosts(url, expected):
    assert tracker.canonical_company_key(url) == expected


def test_extended_ats_hosts_separate_distinct_companies():
    assert tracker.canonical_company_key("https://careers.smartrecruiters.com/A/jobs/1") != \
           tracker.canonical_company_key("https://careers.smartrecruiters.com/B/jobs/2")


# ---------------------------------------------------------------------------
# F3 — pending approval preview PNGs survive pruning
# ---------------------------------------------------------------------------

def test_prune_protects_pending_approval_preview(tmp_path, monkeypatch):
    import apply_approval
    monkeypatch.setattr(apply_approval, "_PENDING_FILE", str(tmp_path / "pending_approvals.json"))
    shots = tmp_path / "screenshots"
    shots.mkdir()
    map_file = tmp_path / "proof_screenshots.json"
    monkeypatch.setattr(proof_store, "SCREENSHOT_DIR", str(shots))
    monkeypatch.setattr(proof_store, "MAP_FILE", str(map_file))
    monkeypatch.setattr(proof_store, "_write_map", lambda data: None)

    preview = shots / "preview_deadbeef1234.png"
    preview.write_bytes(b"\x89PNG\r\n\x1a\n")
    current = shots / "applied_abcdef123456.png"
    current.write_bytes(b"\x89PNG\r\n\x1a\n")

    req = apply_approval.create_request("https://example.com/j/1")
    req.proof_file = "preview_deadbeef1234.png"
    try:
        proof_store._prune_map_unlocked({
            "https://example.com/j/1": {"file": "applied_abcdef123456.png", "ts": 1.0},
        })
        assert preview.exists(), "pending approval preview must not be pruned"
        assert current.exists()
    finally:
        apply_approval._REQUESTS.pop(req.id, None)


# ---------------------------------------------------------------------------
# F4 — India-focused remote filter and higher feed caps
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("title,expected", [
    ("Associate Forward Deployed Engineer (Remote - Brazil; Sao Paulo, Brazil)", False),
    ("Software Engineer (Remote - India)", True),
    ("Backend Engineer, Bengaluru", True),
    ("Software Engineer (Remote)", False),
])
def test_matches_filters_remote_requires_india(title, expected):
    job = {"title": title, "location": ""}
    assert feed.matches_filters(job, keywords="*", locations=feed.DEFAULT_LOCATIONS) is expected


def test_matches_filters_empty_locations_allows_any_remote():
    job = {"title": "Engineer (Remote - Brazil)", "location": ""}
    assert feed.matches_filters(job, keywords="*", locations="") is True


def test_feed_defaults_raised():
    assert feed.DEFAULT_MAX_PER_CYCLE >= 10
    assert feed.DEFAULT_MAX_PER_BOARD >= 5
    assert feed.DEFAULT_POLL_MINUTES <= 20


def test_verify_ats_boards_pipe_syntax():
    from scripts.verify_ats_boards import parse_boards_arg
    parsed = parse_boards_arg("greenhouse:databricks|anthropic,lever:paytm")
    assert [(b["type"], b["slug"]) for b in parsed] == [
        ("greenhouse", "databricks"), ("greenhouse", "anthropic"), ("lever", "paytm")
    ]


# ---------------------------------------------------------------------------
# Turnstile — safe launch fallback when full Chromium is absent
# ---------------------------------------------------------------------------

class _FakeChromium:
    def __init__(self, fail_channel=None):
        self.fail_channel = fail_channel
        self.calls = []

    def launch_persistent_context(self, udd, **kwargs):
        self.calls.append(dict(kwargs))
        if kwargs.get("channel") == self.fail_channel:
            raise RuntimeError("Executable doesn't exist at chromium-1248/chrome")
        return SimpleNamespace(ok=True)

    def launch(self, **kwargs):
        self.calls.append(dict(kwargs))
        if kwargs.get("channel") == self.fail_channel:
            raise RuntimeError("Executable doesn't exist at chromium-1248/chrome")
        return SimpleNamespace(ok=True)


def test_persistent_launch_falls_back_to_headless_shell(monkeypatch):
    monkeypatch.setenv("TURNSTILE_PATCHER_EXT", "1")
    fake = _FakeChromium(fail_channel="chromium")
    pw = SimpleNamespace(chromium=fake)
    ctx = turnstile_patch.launch_persistent_context_with_extension(
        pw, "/tmp/prof", launch_kwargs={"headless": True}, headless=True)
    assert ctx.ok is True
    assert fake.calls[0].get("channel") == "chromium"
    assert "channel" not in fake.calls[1]


def test_non_persistent_launch_falls_back_to_headless_shell(monkeypatch):
    monkeypatch.setenv("TURNSTILE_PATCHER_EXT", "1")
    fake = _FakeChromium(fail_channel="chromium")
    pw = SimpleNamespace(chromium=fake)
    browser = turnstile_patch.launch_with_extension_fallback(pw, headless=True)
    assert browser.ok is True
    assert fake.calls[0].get("channel") == "chromium"
    assert "channel" not in fake.calls[1]


# ---------------------------------------------------------------------------
# F5 — subprocess bridge + receipt-based single accounting
# ---------------------------------------------------------------------------

def test_applier_python_detection(tmp_path, monkeypatch):
    import main
    fake_py = tmp_path / "python"
    fake_py.write_text("#!/bin/sh\n")
    fake_py.chmod(0o755)
    monkeypatch.setenv("APPLIER_PYTHON", str(fake_py))
    assert main._applier_python_path() == str(fake_py)
    monkeypatch.delenv("APPLIER_PYTHON", raising=False)
    monkeypatch.setattr(main, "__file__", str(tmp_path / "main.py"))
    (tmp_path / ".venv-applier" / "bin").mkdir(parents=True)
    local_py = tmp_path / ".venv-applier" / "bin" / "python"
    local_py.write_text("#!/bin/sh\n")
    local_py.chmod(0o755)
    assert main._applier_python_path() == str(local_py)


def test_standalone_receipt_written_and_drained_once(tmp_path, monkeypatch):
    import main
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APPLIER_PYTHON", raising=False)
    logged = []
    monkeypatch.setattr(main, "log_job", lambda *a, **kw: logged.append((a, kw)))

    # Simulate standalone .venv-applier process where main is not importable.
    monkeypatch.delitem(sys.modules, "main", raising=False)
    applier = object.__new__(bu.BrowserUseJobApplier)
    applier._record_applied_job("https://example.com/j/1", "Dev", "ExampleCorp", "AI applied")
    assert json.loads((tmp_path / bu.RECEIPT_FILE).read_text())[0]["url"] == "https://example.com/j/1"
    assert logged == []
    assert main.drain_applier_receipts() == 1
    assert len(logged) == 1
    assert logged[0][0][2] is True
    assert not (tmp_path / bu.RECEIPT_FILE).exists()
    assert main.drain_applier_receipts() == 0


def test_subprocess_bridge_runs_applier_and_logs_once(tmp_path, monkeypatch):
    import main
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    monkeypatch.setenv("APPLY_APPROVAL_REQUIRED", "0")

    fake_py = tmp_path / "fake_applier_python"
    fake_py.write_text("#!/bin/sh\n")
    fake_py.chmod(0o755)
    monkeypatch.setenv("APPLIER_PYTHON", str(fake_py))

    logged = []
    monkeypatch.setattr(main, "log_job", lambda *a, **kw: logged.append((a, kw)))
    monkeypatch.setattr(main.app_tracker, "get_status", lambda u: None)

    def fake_run(cmd, **kwargs):
        result_file = cmd[cmd.index("--result-file") + 1]
        with open(result_file, "w", encoding="utf-8") as f:
            json.dump({"status": "success", "submitted": True, "message": "ok"}, f)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", False)
    res = main.run_ai_agent_apply("https://example.com/ai/bridge", "Dev", "Example", dry_run=False)
    assert res["submitted"] is True
    assert len(logged) == 1, "submission must be logged exactly once (no double count)"


def test_apply_async_does_not_false_positive_on_failed_agent(tmp_path, monkeypatch):
    import asyncio
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)

    class _FakeHistory:
        def is_done(self): return True
        def final_result(self): return None

    class _FakeAgent:
        def __init__(self, **kwargs): pass
        async def run(self, **kwargs): return _FakeHistory()

    monkeypatch.setattr(bu, "ChatGoogle", lambda **kw: object(), raising=False)
    monkeypatch.setattr(bu, "Agent", _FakeAgent, raising=False)
    (tmp_path / "profile.json").write_text(json.dumps(
        {"full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    recorded = []
    applier = bu.BrowserUseJobApplier(dry_run=False)
    applier.gemini_key = "dummy"
    monkeypatch.setattr(applier, "_record_applied_job", lambda *a: recorded.append(a))
    res = asyncio.run(applier.apply_async("https://example.com/j/1", "Dev", "Acme"))
    assert res["status"] == "incomplete"
    assert res["submitted"] is False
    assert recorded == []


def test_ai_retry_honors_global_approval_gate(tmp_path, monkeypatch):
    import main
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    monkeypatch.setenv("APPLY_APPROVAL_REQUIRED", "1")
    monkeypatch.setenv("APPLY_APPROVAL_TIMEOUT", "2")
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)
    (tmp_path / "profile.json").write_text(json.dumps({
        "full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    called = []
    monkeypatch.setattr(bu.BrowserUseJobApplier, "apply_sync", lambda *a, **kw: called.append(1))
    res = main.run_ai_agent_apply("https://example.com/ai/approval", "Dev", "Example", dry_run=False)
    assert res["status"] == "skipped"
    assert res["submitted"] is False
    assert res.get("approval_skipped") is True
    # One dry-run preview pass (never submits), then no live pass after skip.
    assert called == [1]


# ---------------------------------------------------------------------------
# Second-pass audit fixes
# ---------------------------------------------------------------------------

def test_canonical_company_key_workable_bamboohr_jobvite():
    assert tracker.canonical_company_key("https://apply.workable.com/acme/jobs/1") == "workable:acme"
    assert tracker.canonical_company_key("https://apply.workable.com/othercorp/jobs/2") == "workable:othercorp"
    assert tracker.canonical_company_key("https://acme.bamboohr.com/careers/1") == "bamboohr:acme"
    assert tracker.canonical_company_key("https://other.bamboohr.com/careers/2") == "bamboohr:other"
    assert tracker.canonical_company_key("https://jobs.jobvite.com/acme/job/1") == "jobvite:acme"
    assert tracker.canonical_company_key("https://jobs.jobvite.com/othercorp/job/2") == "jobvite:othercorp"


def test_browser_use_prompt_is_profile_driven(tmp_path, monkeypatch):
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    (tmp_path / "profile.json").write_text(json.dumps({
        "full_name": "Real Candidate", "email": "real@example.com", "phone": "+91 9000000000",
        "notice_period": "30 Days", "experience_years": "3 Years",
        "current_salary": "₹4.5 LPA", "expected_salary": "₹8.0 LPA",
        "cgpa": "8.4", "degree": "B.Tech CS",
    }))
    applier = bu.BrowserUseJobApplier(dry_run=False)
    prompt = applier._build_task_prompt("https://jobs.lever.co/acme/1", "Backend Engineer", "Acme")
    assert "Immediate / 0 days" not in prompt
    assert "0 or 1 year (Fresher)" not in prompt
    assert "30 Days" in prompt
    assert "3 Years" in prompt
    assert "₹4.5 LPA" in prompt and "₹8.0 LPA" in prompt
    assert "8.4" in prompt and "B.Tech CS" in prompt


def test_browser_use_saves_history_screenshot(tmp_path):
    import base64
    import browser_use_applier as bu
    png = b"\x89PNG\r\n\x1a\n" + b"fake-image-bytes"
    dest = tmp_path / "screenshots" / "apply_test.png"

    class FakeHistory:
        def screenshot_paths(self, n_last=None, return_none_if_not_screenshot=True):
            return [None]

        def screenshots(self, n_last=None, return_none_if_not_screenshot=True):
            return [base64.b64encode(png).decode("ascii")]

    assert bu.BrowserUseJobApplier._save_history_screenshot(FakeHistory(), str(dest)) is True
    assert dest.read_bytes() == png
    assert bu.BrowserUseJobApplier._save_history_screenshot(None, str(tmp_path / "none.png")) is False


@pytest.mark.parametrize("final_result,expected_status", [
    ("Application submitted successfully. Thank you for applying.", "success"),
    ("I could not submit because a CAPTCHA blocked the form.", "incomplete"),
    ("Failed to submit: sign in required.", "incomplete"),
])
def test_browser_use_requires_submission_confirmation(tmp_path, monkeypatch, final_result, expected_status):
    import asyncio
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)

    class FakeHistory:
        def is_done(self): return True
        def final_result(self): return final_result
        def screenshot_paths(self, **kw): return []
        def screenshots(self, **kw): return []

    class FakeAgent:
        def __init__(self, **kwargs): pass
        async def run(self, **kwargs): return FakeHistory()

    monkeypatch.setattr(bu, "ChatGoogle", lambda **kw: object(), raising=False)
    monkeypatch.setattr(bu, "Agent", FakeAgent, raising=False)
    (tmp_path / "profile.json").write_text(json.dumps(
        {"full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    recorded = []
    applier = bu.BrowserUseJobApplier(dry_run=False)
    applier.gemini_key = "dummy"
    monkeypatch.setattr(applier, "_record_applied_job", lambda *a: recorded.append(a))
    res = asyncio.run(applier.apply_async("https://example.com/j/1", "Dev", "Acme"))
    assert res["status"] == expected_status
    assert bool(recorded) is (expected_status == "success")


def test_ai_approval_preview_and_lock_released_during_wait(tmp_path, monkeypatch):
    import main
    import apply_approval
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    monkeypatch.setenv("APPLY_APPROVAL_REQUIRED", "1")
    monkeypatch.setenv("APPLY_APPROVAL_AI_PREVIEW", "1")
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)
    png = b"\x89PNG\r\n\x1a\n" + b"preview"
    seen = {"proof_file": None, "lock_held": None}

    def fake_apply_sync(self, url, title=None, company=None):
        if self.dry_run:
            path = os.path.join("screenshots", "preview_fake.png")
            os.makedirs("screenshots", exist_ok=True)
            with open(path, "wb") as f:
                f.write(png)
            return {"status": "dry_run", "submitted": False, "screenshot": path}
        return {"status": "success", "submitted": True, "message": "Application submitted successfully"}

    monkeypatch.setattr(bu.BrowserUseJobApplier, "apply_sync", fake_apply_sync)
    monkeypatch.setattr(main, "load_chat_id", lambda: "")
    (tmp_path / "profile.json").write_text(json.dumps({
        "full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    orig_wait = apply_approval.wait_for_decision

    def spy_wait(req, keep_alive=None):
        seen["proof_file"] = req.proof_file
        seen["lock_held"] = main._APPLY_LOCK.locked()
        return "skip"

    monkeypatch.setattr(apply_approval, "wait_for_decision", spy_wait)
    res = main.run_ai_agent_apply("https://example.com/ai/preview", "Dev", "Example", dry_run=False)
    assert res["status"] == "skipped" and res["approval_skipped"] is True
    assert seen["proof_file"] and seen["proof_file"].startswith("preview_")
    assert seen["lock_held"] is False, "global apply lock must not be held while waiting for approval"


def test_ai_retry_logs_approval_skip(tmp_path, monkeypatch):
    import main
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    fake_py = tmp_path / "fake_applier_python"
    fake_py.write_text("#!/bin/sh\n")
    fake_py.chmod(0o755)
    monkeypatch.setenv("APPLIER_PYTHON", str(fake_py))
    monkeypatch.setattr(main, "run_ai_agent_apply", lambda *a, **kw: {
        "status": "skipped", "submitted": False, "approval_skipped": True,
        "message": "Approval skipped by user"})
    logged = []
    monkeypatch.setattr(main, "log_job", lambda *a, **kw: logged.append(a))
    monkeypatch.setattr(main, "DASHBOARD_TOKEN", "offline-admin")
    with main.app.test_client() as client:
        client.post("/api/ai_retry", json={"url": "https://example.com/ai/skip"},
                    headers={"X-Admin-Token": "offline-admin"})
        for _ in range(30):
            if logged:
                break
            import time
            time.sleep(0.05)
    assert logged and logged[0][2] is False, "approval skip must be logged as Skipped"
    assert "Approval skipped" in str(logged[0][3])


# ---------------------------------------------------------------------------
# Third-pass deep audit fixes
# ---------------------------------------------------------------------------

def test_canonical_company_key_embed_and_shared_workday():
    # Greenhouse embed widgets carry the company in ?for= — must not collapse
    # all companies into one gh:job_board / gh:job_app cap key.
    assert tracker.canonical_company_key(
        "https://boards.greenhouse.io/embed/job_board?for=databricks") == "gh:databricks"
    assert tracker.canonical_company_key(
        "https://job-boards.greenhouse.io/embed/job_app?for=anthropic&gh_jid=456") == "gh:anthropic"
    assert tracker.canonical_company_key(
        "https://job-boards.greenhouse.io/databricks/jobs/123") == "gh:databricks"
    # Shared Workday aggregator host uses /en-US/<Company>/...
    assert tracker.canonical_company_key(
        "https://jobs.myworkdayjobs.com/en-US/AcmeCorp/job/Engineer_1") == "wd:acmecorp"
    assert tracker.canonical_company_key(
        "https://jobs.myworkdayjobs.com/en-US/OtherCorp/job/Engineer_2") == "wd:othercorp"


def test_company_cap_fails_closed_on_unreadable_csv(tmp_path):
    ok, reason = tracker.check_company_cap(
        "https://jobs.lever.co/acme/123", csv_path=str(tmp_path))
    assert ok is False
    assert "CSV unreadable" in reason


def test_matches_filters_remote_only_allows_remote():
    assert feed.matches_filters(
        {"title": "Software Engineer", "location": "Remote - India", "posted_ts": 0},
        locations="remote", max_age_days=0) is True
    assert feed.matches_filters(
        {"title": "Software Engineer", "location": "Remote - Brazil", "posted_ts": 0},
        locations="remote", max_age_days=0) is True
    assert feed.matches_filters(
        {"title": "Software Engineer", "location": "Bengaluru", "posted_ts": 0},
        locations="remote", max_age_days=0) is False


def test_approval_timeout_default_and_startup_reconciliation(tmp_path, monkeypatch):
    import apply_approval
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APPLY_APPROVAL_TIMEOUT", raising=False)
    assert apply_approval.approval_timeout_sec() == 180.0
    pfile = tmp_path / "pending_approvals.json"
    pfile.write_text(json.dumps([
        {"id": "abc", "job_url": "https://example.com/j/1"},
        {"id": "def", "job_url": "https://example.com/j/2"},
    ]))
    monkeypatch.setattr(apply_approval, "_PENDING_FILE", str(pfile))
    skipped = []
    count = apply_approval.reconcile_on_startup(
        skip_fn=lambda url, reason: skipped.append((url, reason)))
    assert count == 2
    assert [u for u, _ in skipped] == ["https://example.com/j/1", "https://example.com/j/2"]
    assert all("restart" in r for _, r in skipped)
    assert not pfile.exists()


def test_pending_approval_persisted_and_cleared(tmp_path, monkeypatch):
    import apply_approval
    monkeypatch.chdir(tmp_path)
    pfile = tmp_path / "pending_approvals.json"
    monkeypatch.setattr(apply_approval, "_PENDING_FILE", str(pfile))
    with apply_approval._REGISTRY_LOCK:
        apply_approval._REQUESTS.clear()
    req = apply_approval.create_request("https://example.com/j/9", title="Dev")
    assert pfile.exists()
    assert json.loads(pfile.read_text())[0]["job_url"] == "https://example.com/j/9"
    assert apply_approval.resolve_request(req.id, "approve") is True
    assert json.loads(pfile.read_text()) == []
    apply_approval._REQUESTS.pop(req.id, None)


def test_run_playwright_apply_sets_canonical_url_for_proof(tmp_path, monkeypatch):
    import main
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ATS_URL_RESOLVE", "1")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    canonical = "https://job-boards.greenhouse.io/databricks/jobs/999"
    monkeypatch.setattr(main, "_canonical_ats_url", lambda url: canonical)
    seen = {}

    def fake_impl(*args, **kwargs):
        seen["url"] = args[0]
        seen["canonical"] = getattr(main._APPLY_LOCAL, "canonical_apply_url", "")
        return True

    monkeypatch.setattr(main, "_run_playwright_apply_impl", fake_impl)
    assert main.run_playwright_apply("https://wellfound.com/jobs/999") is True
    assert seen["url"] == canonical
    assert seen["canonical"] == canonical, "impl must receive canonical URL for proof alias"


def test_cap_check_blocks_aggregator_url_targeting_capped_company(tmp_path, monkeypatch):
    import main
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ATS_URL_RESOLVE", "1")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "1")
    monkeypatch.setenv("COMPANY_CAP_MAX", "2")
    csv_file = tmp_path / "applied_jobs_log.csv"
    canonical = "https://job-boards.greenhouse.io/databricks/jobs/999"
    with open(csv_file, "w", encoding="utf-8") as f:
        f.write("Date,Job Title,URL,Status,Notes\n")
        for i in (1, 2):
            f.write(f"2026-12-25 10:00:00,Dev,{canonical.replace('999', str(i))},Applied,ok\n")
    monkeypatch.setattr(main, "_canonical_ats_url", lambda url: canonical)
    ok, reason = main._cap_check_url_and_canonical(
        "https://wellfound.com/jobs/aggregator-999", canonical=canonical)
    assert ok is False
    assert "Company cap reached" in reason


def test_ai_retry_busy_is_logged_as_skipped(tmp_path, monkeypatch):
    import main
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    fake_py = tmp_path / "fake_applier_python"
    fake_py.write_text("#!/bin/sh\n")
    fake_py.chmod(0o755)
    monkeypatch.setenv("APPLIER_PYTHON", str(fake_py))
    monkeypatch.setattr(main, "run_ai_agent_apply", lambda *a, **kw: {
        "status": "busy", "submitted": False,
        "message": "Another browser application is running"})
    logged = []
    monkeypatch.setattr(main, "log_job", lambda *a, **kw: logged.append(a))
    monkeypatch.setattr(main, "DASHBOARD_TOKEN", "offline-admin")
    with main.app.test_client() as client:
        client.post("/api/ai_retry", json={"url": "https://example.com/ai/busy"},
                    headers={"X-Admin-Token": "offline-admin"})
        for _ in range(30):
            if logged:
                break
            import time
            time.sleep(0.05)
    assert logged and logged[0][2] is False
    assert "busy" in str(logged[0][3]).lower()


def test_browser_use_rotates_gemini_keys_on_auth_error(tmp_path, monkeypatch):
    import asyncio
    import browser_use_applier as bu
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bu, "BROWSER_USE_AVAILABLE", True)
    (tmp_path / "profile.json").write_text(json.dumps(
        {"full_name": "Test Person", "email": "t@example.com", "phone": "+91 9000000000"}))
    tried = []

    def fake_chat_google(**kw):
        tried.append(kw["api_key"])
        if kw["api_key"] == "bad-key":
            raise RuntimeError("400 API key not valid")
        return object()

    class FakeHistory:
        def is_done(self): return True
        def final_result(self): return "Application submitted successfully"
        def screenshot_paths(self, **kw): return []
        def screenshots(self, **kw): return []

    class FakeAgent:
        def __init__(self, **kwargs): pass
        async def run(self, **kwargs): return FakeHistory()

    monkeypatch.setattr(bu, "ChatGoogle", fake_chat_google, raising=False)
    monkeypatch.setattr(bu, "Agent", FakeAgent, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "bad-key,good-key")
    applier = bu.BrowserUseJobApplier(dry_run=False)
    monkeypatch.setattr(applier, "_record_applied_job", lambda *a: None)
    res = asyncio.run(applier.apply_async("https://example.com/j/1", "Dev", "Acme"))
    assert tried == ["bad-key", "good-key"]
    assert res["status"] == "success" and res["submitted"] is True
