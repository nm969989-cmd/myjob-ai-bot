"""Offline regression tests for the audit hardening pass.

Covers: frame-aware CAPTCHA solver, frame-aware non-overwriting prefill,
non-destructive honeypot filtering contract, single-flight apply lock,
safe orphan-only cleanup, password PRNG / vault perms, and Workday guards.
"""
from __future__ import annotations

import os
import stat
from unittest.mock import MagicMock

import pytest

import captcha_solver as cs
import bot_optimizer as bo
import enterprise_adapters as ea
import main as m


class FakeFrame:
    def __init__(self, url, eval_map=None):
        self.url = url
        self._eval = dict(eval_map or {})
        self.eval_calls = []
        self._locators = {}
        self.locator_return = None

    def evaluate(self, script, arg=None):
        self.eval_calls.append((script, arg))
        val = self._eval.get(script)
        return val(arg) if callable(val) else val

    def locator(self, sel):
        return self._locators.get(sel, MagicMock(count=MagicMock(return_value=0)))


class FakePage(FakeFrame):
    def __init__(self, frames, eval_map=None):
        super().__init__("https://outer.example/jobs/1", eval_map=eval_map)
        main_sentinel = FakeFrame(self.url)
        self.main_frame = main_sentinel
        self.frames = [main_sentinel] + list(frames)


# ---------------------------------------------------------------------------
# Frame-aware CAPTCHA solver
# ---------------------------------------------------------------------------
class TestFrameAwareCaptcha:
    def test_detect_captcha_finds_widget_inside_child_frame(self):
        child = FakeFrame(
            "https://job-boards.greenhouse.io/embed/job_app?for=x&token=1",
            eval_map={
                cs.DETECT_JS: lambda a: {
                    "type": "recaptcha_v2", "sitekey": "sk123", "visible": True,
                    "invisible": False, "pageurl": "https://job-boards.greenhouse.io/embed/job_app?for=x&token=1",
                }
            },
        )
        page = FakePage([child], eval_map={cs.DETECT_JS: {"type": None}})
        info = cs.detect_captcha(page)
        assert info is not None and info["type"] == "recaptcha_v2" and info["sitekey"] == "sk123"
        # pageurl is the frame URL where the widget actually lives (required by solver providers)
        assert "greenhouse.io/embed" in info["pageurl"]

    def test_inject_token_falls_through_to_child_frame(self):
        calls = []
        child = FakeFrame("https://gh.example/embed")
        child._eval[cs.INJECT_JS] = lambda arg: (calls.append("child") or {"injected": True, "callbackCalled": True})
        page = FakePage([child], eval_map={cs.INJECT_JS: {"injected": False, "callbackCalled": False}})

        res = cs.inject_token(page, "tok-" + "x" * 40, "recaptcha_v2", "sk123")
        assert res["injected"] is True
        assert calls == ["child"]
        # Main page tried first, then stopped at child without touching further scopes
        assert any(s is cs.INJECT_JS for s, _ in page.eval_calls)

    def test_read_token_and_challenge_open_inside_child_frame(self):
        child = FakeFrame(
            "https://gh.example/embed",
            eval_map={cs.WAIT_TOKEN_JS: "t" * 60, cs.CHALLENGE_OPEN_JS: True},
        )
        page = FakePage([child], eval_map={cs.WAIT_TOKEN_JS: "", cs.CHALLENGE_OPEN_JS: False})
        assert cs.read_token(page) == "t" * 60
        assert cs.is_challenge_open(page) is True

    def test_solve_captcha_already_solved_token_in_iframe_short_circuits(self, monkeypatch):
        child = FakeFrame(
            "https://gh.example/embed",
            eval_map={cs.WAIT_TOKEN_JS: "y" * 80, cs.DETECT_JS: lambda a: {"type": "recaptcha_v2", "sitekey": "sk"}},
        )
        page = FakePage([child], eval_map={cs.WAIT_TOKEN_JS: ""})
        monkeypatch.setattr(cs, "install_hooks", lambda p: None)
        out = cs.solve_captcha_on_page(page, solver_fn=lambda i, t: (_ for _ in ()).throw(AssertionError("must not pay")))
        assert out["success"] is True and out["solver"] == "already_solved"


# ---------------------------------------------------------------------------
# Frame-aware, non-overwriting pre-fill
# ---------------------------------------------------------------------------
def _make_loc(value=""):
    loc = MagicMock()
    loc.first = loc
    loc.count.return_value = 1
    loc.is_visible.return_value = True
    loc.is_disabled.return_value = False
    loc._value = value
    loc.fill.side_effect = lambda v: setattr(loc, "_value", v)
    loc.get_attribute.side_effect = lambda k: "1" if k == "data-myjob-prefilled" and loc._marked else None
    loc._marked = False
    return loc


class TestFrameAwarePrefill:
    def test_regex_fallback_fills_inside_child_frame_and_marks_elements(self, monkeypatch):
        monkeypatch.setattr(bo.time, "sleep", lambda s: None)
        monkeypatch.setattr(bo, "STANDARD_FIELD_MAP", [{"selectors": ["#first_name"], "profile_key": "first_name"}])
        loc = _make_loc()
        marked = {}
        loc.evaluate.side_effect = lambda js, arg=None: marked.setdefault("mark", True)

        child_scope = MagicMock()
        child_scope.locator.return_value = loc
        page = MagicMock()
        page.frames = [page.main_frame, child_scope]
        # page itself has no match (count 0) -> should fall through to child frame
        main_loc = _make_loc()
        main_loc.count.return_value = 0
        page.locator.return_value = main_loc

        filled = bo.apply_regex_fallback(page, {"full_name": "Asha Rao"})
        assert filled == [("#first_name", "Asha")]
        assert loc._value == "Asha"
        assert loc.evaluate.called

    def test_rag_fallback_skips_elements_already_prefilled_by_regex(self, monkeypatch):
        monkeypatch.setattr(bo.time, "sleep", lambda s: None)
        page = MagicMock()
        page.frames = []
        loc = _make_loc("Asha")
        loc.get_attribute.side_effect = lambda k: "1"  # already filled by regex pass
        page.locator.return_value = loc
        page.evaluate.return_value = [
            {"question": "Notice period in days", "selector": "#notice", "tag": "input", "type": "text"}
        ]
        page.locator.side_effect = lambda sel: loc
        out = bo.apply_rag_memory_fallback(page, {"Notice period": "30"}, {})
        assert out == []  # did not overwrite regex result
        loc.fill.assert_not_called()


# ---------------------------------------------------------------------------
# Vault permissions, secrets PRNG, Workday None guard
# ---------------------------------------------------------------------------
class TestVaultAndWorkday:
    def test_password_uses_secrets_and_has_complexity(self, monkeypatch):
        calls = []
        real_choice = ea.secrets.choice

        def spy(seq):
            calls.append(1)
            return real_choice(seq)

        monkeypatch.setattr(ea.secrets, "choice", spy)
        pwd = ea.generate_secure_password()
        assert len(pwd) == 16 and calls  # secrets.choice, not random.choice

    def test_vault_file_owner_only_permissions(self, tmp_path, monkeypatch):
        vault = tmp_path / "enterprise_vault.txt"
        monkeypatch.setattr(ea, "VAULT_FILE", str(vault))
        ea.save_to_vault("Workday", "https://wd.example", "a@b.com", "Secret#123")
        mode = stat.S_IMODE(os.stat(vault).st_mode)
        assert mode == 0o600
        assert "Secret#123" in vault.read_text()

    def test_workday_missing_credentials_returns_failed_without_fill_none(self):
        page = MagicMock()
        email_loc = MagicMock()
        email_loc.first = email_loc
        email_loc.is_visible.return_value = True
        # First locator calls: apply button (False), then email field (True)
        apply_loc = MagicMock(); apply_loc.first = apply_loc; apply_loc.is_visible.return_value = False
        page.locator.side_effect = [apply_loc, email_loc]
        res = ea.execute_workday_adapter(page, {}, bot_email=None, bot_password=None)
        assert res["status"] == "failed"
        assert res["detail"] == "workday_credentials_missing"
        email_loc.fill.assert_not_called()


# ---------------------------------------------------------------------------
# Single-flight apply lock + orphan-only cleanup
# ---------------------------------------------------------------------------
class TestApplyConcurrencyAndCleanup:
    def test_concurrent_run_is_rejected_and_queued_without_launching_browser(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RETRY_QUEUE_FILE", str(tmp_path / "rq.json"))
        monkeypatch.setenv("CHECKPOINTS_FILE", str(tmp_path / "cp.json"))
        called = []
        monkeypatch.setattr(m, "_run_playwright_apply_impl", lambda *a, **k: called.append(1) or True)
        monkeypatch.setattr(m, "resolve_ats_url", lambda u: u) if hasattr(m, "resolve_ats_url") else None

        assert m._APPLY_LOCK.acquire(blocking=False)
        try:
            ok = m.run_playwright_apply("https://example.com/job", "x" * 200)
            assert ok is False
            assert called == []  # browser impl never ran
            assert m._APPLY_LOCK.locked()  # still owned by the active run
        finally:
            m._APPLY_LOCK.release()

    def test_cleanup_kills_only_reparented_orphans_and_preserves_active_browsers(self, monkeypatch):
        orphan = MagicMock()
        orphan.pid = 4242
        orphan.ppid.return_value = 1
        orphan.status.return_value = "running"
        active = MagicMock()
        active.pid = 4243
        active.ppid.return_value = 1234  # living parent -> active browser
        active.status.return_value = "running"

        fake_psutil = MagicMock()
        fake_psutil.STATUS_ZOMBIE = "zombie"
        fake_psutil.process_iter.return_value = [
            MagicMock(pid=4242, info={"name": "chrome"}),
            MagicMock(pid=4243, info={"name": "chrome"}),
        ]
        # Map process_iter MagicMocks to our configured ones
        p1 = fake_psutil.process_iter.return_value[0]
        p1.pid = 4242; p1.info = {"name": "chrome"}; p1.ppid.return_value = 1; p1.status.return_value = "running"
        p2 = fake_psutil.process_iter.return_value[1]
        p2.pid = 4243; p2.info = {"name": "chrome"}; p2.ppid.return_value = 1234; p2.status.return_value = "running"

        monkeypatch.setitem(__import__("sys").modules, "psutil", fake_psutil)
        monkeypatch.setattr(m, "playwright_active", False)
        m.cleanup_system_resources()
        p1.terminate.assert_called_once()
        p2.terminate.assert_not_called()


# ---------------------------------------------------------------------------
# Scope preference: <form> match beats loose page widget
# ---------------------------------------------------------------------------
class TestScopePreference:
    def test_resolve_scope_locator_prefers_form_in_iframe_over_nonform_main_widget(self):
        main_widget = MagicMock()
        main_widget.first = main_widget
        main_widget.count.return_value = 1
        main_widget.is_visible.return_value = True
        main_widget.evaluate.return_value = False  # NOT inside a <form>

        form_field = MagicMock()
        form_field.first = form_field
        form_field.count.return_value = 1
        form_field.is_visible.return_value = True
        form_field.evaluate.return_value = True  # inside a <form>

        main_scope = MagicMock()
        main_scope.locator.return_value = main_widget
        child_frame = MagicMock()
        child_frame.locator.return_value = form_field

        page = MagicMock()
        page.locator.return_value = main_widget
        page.main_frame = main_scope
        page.frames = [main_scope, child_frame]

        # candidate_scopes uses [page] + non-main frames -> page.locator returns main_widget
        scope, loc = m._resolve_scope_locator(page, "#email")
        assert scope is child_frame and loc is form_field


def test_background_workers_start_after_apply_defined(monkeypatch):
    import importlib, threading
    import main as m
    started = []
    class FakeThread:
        def __init__(self, target=None, daemon=None, name=None, **kw):
            self.target = target
            self.name = name
            started.append((self.name, target.__name__, "run_playwright_apply" in m.__dict__))
        def start(self):
            pass
    monkeypatch.setattr(m.threading, "Thread", FakeThread)
    monkeypatch.setattr(m, "_BG_WORKERS_STARTED", False)
    m._start_background_workers()
    assert started
    assert all(has_apply for _, _, has_apply in started)
    names = {n for n, _, _ in started}
    assert {"Application Worker", "Retry Worker", "ATS Feed Worker"}.issubset(names)
    # Idempotent second call
    started.clear()
    m._start_background_workers()
    assert started == []


def test_public_live_takeover_url_includes_token_and_space_host(monkeypatch):
    import main as m
    import human_captcha as hc
    monkeypatch.delenv("LIVE_HANDOFF_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("SPACE_HOST", "alice-myjob-bot.hf.space")
    monkeypatch.setenv("DASHBOARD_TOKEN", "tok abc/123")
    u1 = m.public_live_takeover_url()
    u2 = hc._public_live_takeover_url()
    assert u1 == u2
    assert u1.startswith("https://alice-myjob-bot.hf.space/live?token=")
    assert "tok+abc%2F123" in u1 or "tok%20abc%2F123" in u1


def test_live_page_propagates_token_and_escapes_handoff_url(monkeypatch):
    import main as m
    monkeypatch.setenv("DASHBOARD_TOKEN", "tok123")
    monkeypatch.setattr(m, "DASHBOARD_TOKEN", "tok123")
    monkeypatch.setattr(m, "HANDOFF_ACTIVE", True)
    monkeypatch.setattr(m, "HANDOFF_URL", "https://example.com/<script>alert(1)</script>")
    c = m.app.test_client()
    assert c.get("/live").status_code == 401
    r = c.get("/live?token=tok123")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert 'LIVE_TOKEN = "tok123"' in body
    assert "withToken('/api/live_screenshot')" in body
    assert "withToken('/api/live_action')" in body
    assert "withToken('/api/live_resume')" in body

    # Unauthenticated /api/live_action blocked; token query allowed
    monkeypatch.setattr(m, "HANDOFF_PAGE", None)
    assert c.post("/api/live_action", json={"action": "type", "text": "x"}).status_code == 401


def test_human_captcha_live_url_used_in_caption(monkeypatch):
    import human_captcha as hc
    monkeypatch.delenv("LIVE_HANDOFF_URL", raising=False)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://bot.example.com")
    monkeypatch.setenv("DASHBOARD_TOKEN", "t0k")
    u = hc._public_live_takeover_url()
    assert u == "https://bot.example.com/live?token=t0k"


def test_alert_logging_does_not_count_as_applied_or_block_dedup(tmp_path, monkeypatch):
    import main as m
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m, 'STATE_FILE', str(tmp_path / 'applied_jobs.json'))
    monkeypatch.setattr(m, '_APPLIED_JOBS_CACHE', None)
    url = 'https://boards.greenhouse.io/acme/jobs/12345'
    m.log_job(url, 'Software Engineer', False, 'Alerted to user (Direct apply)',
              company='Acme', status_label='Alerted')
    import csv as _csv
    rows = list(_csv.reader((tmp_path / 'applied_jobs_log.csv').read_text(encoding='utf-8').splitlines()))
    assert rows[0] == ['Date', 'Job Title', 'URL', 'Status', 'Notes']
    assert rows[1][3] == 'Alerted'
    st = m.load_stats()
    assert st.get('applied', 0) == 0 and st.get('skipped', 0) == 0
    assert st['alerted'] == 1
    assert m.app_tracker.get_status(url) is None
    assert not m.app_tracker.is_duplicate(url)
    # ATS feed must not treat an alerted/seen URL as already applied
    assert not m._ats_feed_is_seen_url(url)
    m.log_job(url, 'Software Engineer', True, 'Manual apply')
    assert m.app_tracker.get_status(url) == 'applied'
    assert url in m.load_applied_jobs()
    assert m._ats_feed_is_seen_url(url)


def test_alert_normalize_status_and_cloud_runtime(monkeypatch):
    import application_tracker as tracker
    import main as m
    assert tracker.normalize_status('Alerted') == 'alerted'
    assert tracker.normalize_status('Alerted to user (Direct apply)') == 'alerted'
    assert tracker.normalize_status('Applied') == 'applied'
    for k in ('SPACE_ID', 'INVOCATION_ID', 'MYJOB_CLOUD'):
        monkeypatch.delenv(k, raising=False)
    assert m._is_cloud_runtime() is False
    monkeypatch.setenv('INVOCATION_ID', 'abc123')
    assert m._is_cloud_runtime() is True


def test_scrape_single_channel_never_runs_without_telegram(monkeypatch):
    import main as m
    monkeypatch.setattr(m, 'bot', None)
    monkeypatch.setattr(m, 'load_chat_id', lambda: '')
    monkeypatch.setattr(m, 'get_channel_session', lambda: (_ for _ in ()).throw(AssertionError('network called')))
    assert m.scrape_single_channel('JobSkull', set(), '', max_jobs=2) == (0, 0)


def test_save_applied_job_concurrent_updates_not_lost(tmp_path, monkeypatch):
    import threading
    import main as m
    monkeypatch.setattr(m, 'STATE_FILE', str(tmp_path / 'applied_jobs.json'))
    monkeypatch.setattr(m, '_APPLIED_JOBS_CACHE', None)

    def worker(n):
        for i in range(40):
            m.save_applied_job(f'https://example.com/job/{n}-{i}')

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    got = m.load_applied_jobs()
    assert len(got) == 320


def test_run_playwright_apply_marks_deferred_busy_flag(tmp_path, monkeypatch):
    import main as m
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('ATS_URL_RESOLVE', '0')
    monkeypatch.setattr(m, 'get_cached_jd' if hasattr(m, 'get_cached_jd') else 'RESUME_FILE', m.RESUME_FILE)
    queued = []
    monkeypatch.setattr(m.retry_fallback, 'enqueue_retry', lambda url, **kw: queued.append(url) or True)
    assert m._APPLY_LOCK.acquire(blocking=False)
    try:
        ok = m.run_playwright_apply('https://example.com/deferred-test')
    finally:
        m._APPLY_LOCK.release()
    assert ok is False
    assert getattr(m._APPLY_LOCAL, 'deferred_busy', False) is True
    assert queued == ['https://example.com/deferred-test']


def test_browser_use_recorded_row_matches_dashboard_csv_schema(tmp_path, monkeypatch):
    import csv as _csv
    import main as m
    from browser_use_applier import BrowserUseJobApplier
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m, 'STATE_FILE', str(tmp_path / 'applied_jobs.json'))
    monkeypatch.setattr(m, '_APPLIED_JOBS_CACHE', None)
    applier = BrowserUseJobApplier.__new__(BrowserUseJobApplier)
    applier._record_applied_job('https://example.com/job/bu1', 'Dev', 'Acme', 'Applied via BU')
    rows = list(_csv.reader((tmp_path / 'applied_jobs_log.csv').read_text(encoding='utf-8').splitlines()))
    assert rows[0] == ['Date', 'Job Title', 'URL', 'Status', 'Notes']
    assert rows[1][1] == 'Dev' and rows[1][2] == 'https://example.com/job/bu1' and rows[1][3] == 'Applied'
    assert m.app_tracker.get_status('https://example.com/job/bu1') == 'applied'
