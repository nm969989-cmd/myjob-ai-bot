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
    ("https://acme.greenhouse.io/jobs/7", "gh_sub:acme"),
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
    called = []
    monkeypatch.setattr(bu.BrowserUseJobApplier, "apply_sync", lambda *a, **kw: called.append(1))
    res = main.run_ai_agent_apply("https://example.com/ai/approval", "Dev", "Example", dry_run=False)
    assert res["status"] == "skipped"
    assert res["submitted"] is False
    assert called == []
