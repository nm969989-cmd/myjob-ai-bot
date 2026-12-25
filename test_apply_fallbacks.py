"""
Offline regression tests for the 8 retry / checkpoint / adapter / cold-email fixes.

All files written by retry_fallback are redirected to pytest's tmp_path via env vars
so repo-level JSON state is never touched.
"""
from __future__ import annotations

import inspect
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import retry_fallback as rf
import bot_features as bf
import enterprise_adapters as ea


@pytest.fixture(autouse=True)
def isolate_state(tmp_path, monkeypatch):
    monkeypatch.setenv("RETRY_QUEUE_FILE", str(tmp_path / "retry_queue.json"))
    monkeypatch.setenv("CHECKPOINTS_FILE", str(tmp_path / "checkpoints.json"))
    monkeypatch.setenv("COLD_EMAIL_LOG_FILE", str(tmp_path / "cold_email_log.json"))
    monkeypatch.delenv("COLD_EMAIL_AFTER_APPLY", raising=False)
    monkeypatch.delenv("COLD_EMAIL_ON_FAILURE", raising=False)
    monkeypatch.delenv("MAX_RETRY_ATTEMPTS", raising=False)
    rf.COOLDOWN_UNTIL = 0.0
    rf.NO_RETRY_URLS.clear()
    yield tmp_path
    rf.COOLDOWN_UNTIL = 0.0
    rf.NO_RETRY_URLS.clear()


def read_queue():
    p = os.environ["RETRY_QUEUE_FILE"]
    return json.load(open(p)) if os.path.exists(p) else {}


# ---------------------------------------------------------------------------
# Issue 1: Retry queue is actually populated & deduped; wrapper safety net
# ---------------------------------------------------------------------------
class TestRetryQueueWrites:
    def test_enqueue_and_clear(self):
        assert rf.enqueue_retry("https://jobs.example/1", reason="captcha", job_description="Python JD")
        q = read_queue()
        assert "https://jobs.example/1" in q
        assert q["https://jobs.example/1"]["attempts"] == 1
        assert rf.clear_retry("https://jobs.example/1")
        assert read_queue() == {}

    def test_duplicate_failure_notifications_do_not_double_increment(self):
        assert rf.enqueue_retry("https://jobs.example/1", reason="first")
        assert rf.enqueue_retry("https://jobs.example/1", reason="second")
        e = read_queue()["https://jobs.example/1"]
        assert e["attempts"] == 1

    def test_max_attempts_eventually_stops_retrying(self):
        url = "https://jobs.example/max"
        for expected_attempt in (1, 2, 3, 4):
            assert rf.enqueue_retry(url, reason="blocked") is True
            assert read_queue()[url]["attempts"] == expected_attempt
            # Simulate backoff elapsed by aging last_failure_ts beyond 10s merge window
            q = read_queue()
            q[url]["last_failure_ts"] = time.time() - 60
            json.dump(q, open(os.environ["RETRY_QUEUE_FILE"], "w"))
        # 5th failure exceeds default MAX_RETRY_ATTEMPTS=4 -> dropped from queue
        assert rf.enqueue_retry(url, reason="blocked_again") is False
        assert url not in read_queue()

    def test_wrapper_enqueues_on_early_false_and_clears_on_true(self, monkeypatch):
        import main
        url = "https://boards.greenhouse.io/acme/jobs/123"
        monkeypatch.setattr(main, "_run_playwright_apply_impl", lambda *a, **kw: False)
        assert main.run_playwright_apply(url) is False
        assert url in read_queue()  # Early CF block False return now queued!

        # Confirmed success clears any previously queued failure
        monkeypatch.setattr(main, "_run_playwright_apply_impl", lambda *a, **kw: True)
        assert main.run_playwright_apply(url) is True
        assert url not in read_queue()

    def test_wrapper_preserves_specific_reason_on_double_enqueue(self, monkeypatch):
        import main

        def fake_impl(job_url, job_description="", prefer_paid_captcha=False):
            rf.enqueue_retry(job_url, reason="no_form_or_waf_blocked", job_description="JD body here long enough")
            return False

        url = "https://jobs.example/specific"
        monkeypatch.setattr(main, "_run_playwright_apply_impl", fake_impl)
        main.run_playwright_apply(url)
        e = read_queue()[url]
        assert e["reason"] == "no_form_or_waf_blocked"
        assert e["attempts"] == 1
        assert e["job_description"] == "JD body here long enough"

    def test_404_marked_no_retry_is_never_queued(self):
        url = "https://jobs.example/deleted"
        rf.mark_no_retry(url)
        assert rf.enqueue_retry(url, reason="404") is False
        assert url not in read_queue()

    def test_error_message_only_claims_queue_when_enqueued(self):
        import main
        src = inspect.getsource(main._run_playwright_apply_impl)
        assert "Don't worry, the job has been sent to the Retry Queue" not in src
        assert "queue_note" in src


# ---------------------------------------------------------------------------
# Issue 2: Retries decoupled from channel scraping; cooldown, not abort
# ---------------------------------------------------------------------------
class TestRetryDecouplingAndCooldown:
    def test_scrape_channel_no_longer_contains_retry_loop(self):
        import main
        src = inspect.getsource(main.scrape_telegram_channel)
        assert "load_retry_queue()" not in src
        assert "Auto-Retry Failed Applications" not in src
        assert "time.sleep(15)" not in src

    def test_rate_limit_in_retry_sets_cooldown_and_breaks_cycle_without_dropping_jobs(self):
        due = time.time() - 10
        rf.enqueue_retry("https://jobs.example/a", reason="blocked", delay_seconds=0, next_attempt_at=due,
                         job_description="JD A")
        rf.enqueue_retry("https://jobs.example/b", reason="blocked", delay_seconds=0, next_attempt_at=due,
                         job_description="JD B")
        calls = []
        notices = []

        def fake_apply(url, job_description="", prefer_paid_captcha=False):
            calls.append(url)
            raise RuntimeError("GEMINI_RATE_LIMIT: quota exceeded")

        out = rf.process_retry_queue(fake_apply, on_rate_limit=notices.append)
        assert out["ran"] == 1  # Second due item NOT attempted once rate-limited
        assert calls == ["https://jobs.example/a"]
        assert len(notices) == 1
        assert rf.cooldown_remaining() > 850
        # Both jobs still queued for after cooldown
        q = read_queue()
        assert "https://jobs.example/a" in q and "https://jobs.example/b" in q
        # Immediate second invocation does nothing because cooldown is active
        out2 = rf.process_retry_queue(fake_apply)
        assert out2["ran"] == 0


# ---------------------------------------------------------------------------
# Issue 3: Checkpoints never poison fresh browser sessions
# ---------------------------------------------------------------------------
class TestCheckpoints:
    def test_clear_checkpoint_removes_only_target_url(self):
        cp = os.environ["CHECKPOINTS_FILE"]
        json.dump({"https://a.com": 5, "https://b.com": 2}, open(cp, "w"))
        assert rf.clear_checkpoint("https://a.com") is True
        assert json.load(open(cp)) == {"https://b.com": 2}

    def test_fresh_session_ignores_legacy_checkpoint_of_5(self, monkeypatch):
        import main
        cp = os.environ["CHECKPOINTS_FILE"]
        url = "https://jobs.example/stale"
        json.dump({url: 5}, open(cp, "w"))

        seen = {}

        def fake_impl(job_url, job_description="", prefer_paid_captcha=False):
            seen["checkpoint_exists_during_impl"] = os.path.exists(cp) and url in json.load(open(cp))
            return False

        monkeypatch.setattr(main, "_run_playwright_apply_impl", fake_impl)
        main.run_playwright_apply(url)
        # Wrapper finally must remove the poisoned checkpoint entry.
        assert not os.path.exists(cp) or url not in json.load(open(cp))

    def test_impl_hardcodes_start_step_zero_and_clears_in_finally(self):
        import main
        src = inspect.getsource(main._run_playwright_apply_impl)
        assert "start_step = 0" in src
        assert "start_step = checkpoints.get(job_url, 0)" not in src
        assert "checkpoints[job_url] = step + 1\n                    try:" not in src


# ---------------------------------------------------------------------------
# Issue 4 & 5: Adapter contract + no fake Submitted + profile fields
# ---------------------------------------------------------------------------
class _FakeLoc:
    def __init__(self, selector, visible, events):
        self.selector = selector
        self._visible = visible
        self.events = events

    @property
    def first(self):
        return self

    def nth(self, i):
        return self

    def count(self):
        return 1 if self._visible else 0

    def is_visible(self, timeout=None):
        return self._visible

    def click(self, **kw):
        self.events.append(("click", self.selector))

    def fill(self, value):
        self.events.append(("fill", self.selector, str(value)))

    def select_option(self, *a, **kw):
        self.events.append(("select_option", self.selector, a, kw))

    def check(self, **kw):
        self.events.append(("check", self.selector))

    def scroll_into_view_if_needed(self):
        pass

    def set_input_files(self, path):
        self.events.append(("upload", self.selector, path))

    def evaluate(self, script):
        return "input"


class _FakePage:
    def __init__(self, visible_predicate):
        self.visible_predicate = visible_predicate
        self.events = []
        self.evaluate_calls = []
        self.url = "https://example.com/apply"

    def locator(self, sel):
        return _FakeLoc(sel, bool(self.visible_predicate(sel)), self.events)

    def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        return True


class TestAdapterContractAndFields:
    def test_normalize_adapter_result_never_upgrades_bool_true_to_submitted(self):
        assert ea.normalize_adapter_result(True)["status"] == "filled_handoff"
        assert ea.normalize_adapter_result(False)["status"] == "failed"
        assert ea.normalize_adapter_result({"status": "weird"})["status"] == "failed"

    def test_greenhouse_prefills_from_profile_location_and_hands_off(self, monkeypatch):
        monkeypatch.setattr(ea.time, "sleep", lambda *_: None)
        monkeypatch.setattr(ea, "resolve_resume_path", lambda profile=None: None)
        visible = lambda s: s in ("#first_name", "#last_name", "#email", "#phone", "input[name*='location']")
        page = _FakePage(visible)
        res = ea.execute_greenhouse_adapter(
            page, {"full_name": "Asha Rao", "email": "a@x.com", "location": "Pune, India"}
        )
        assert res["status"] == "filled_handoff"
        fills = [e for e in page.events if e[0] == "fill"]
        assert any("Pune, India" in e[2] for e in fills)
        assert not any("Bengaluru" in str(e) for e in page.events)
        # Never clicked a Submit button inside the adapter
        assert not any(e[0] == "click" and ("Submit" in e[1] or "button" in e[1]) for e in page.events)
        # EEO handled via label-matching JS helper, never index=1 select_option
        assert not any(e[0] == "select_option" and e[3].get("index") == 1 for e in page.events)
        assert any("prefer not" in str(script).lower() for script, _ in page.evaluate_calls)

    def test_greenhouse_skips_location_when_profile_has_none(self, monkeypatch):
        monkeypatch.setattr(ea.time, "sleep", lambda *_: None)
        monkeypatch.setattr(ea, "resolve_resume_path", lambda profile=None: None)
        page = _FakePage(lambda s: s == "input[name*='location']")
        res = ea.execute_greenhouse_adapter(page, {"full_name": "Asha Rao", "email": "a@x.com"})
        # Only a location selector existed and profile has no location -> 0 fields filled,
        # so adapter must honestly report failure (hands off to generic AI flow).
        assert res["status"] == "failed"
        assert not [e for e in page.events if e[0] == "fill"]

    def test_lever_comment_not_hardcoded_fresher(self):
        txt = ea._neutral_lever_comment({"experience_years": "6", "skills": "Python, AWS"})
        assert "fresher" not in txt.lower()
        assert "6" in txt and "Python" in txt

    def test_smartrecruiters_uses_profile_location_not_chennai(self, monkeypatch):
        monkeypatch.setattr(ea.time, "sleep", lambda *_: None)
        monkeypatch.setattr(ea, "resolve_resume_path", lambda profile=None: None)
        page = _FakePage(lambda s: "location" in s)
        res = ea.execute_smartrecruiters_adapter(page, {"full_name": "Ravi Kumar", "location": "Delhi"})
        assert res["status"] == "filled_handoff"
        assert any("Delhi" in str(e) for e in page.events)
        assert not any("Chennai" in str(e) for e in page.events)

    def test_main_has_no_unconditional_adapter_submitted_telegram_claim(self):
        import main
        src = inspect.getsource(main._run_playwright_apply_impl)
        assert "Greenhouse Application Submitted!" not in src
        assert "SmartRecruiters Application Submitted!" not in src
        assert "Freshworks / Bosch / Enterprise" not in src

    def test_eo_dropdown_selects_prefer_not_to_say_in_real_chromium(self):
        from playwright.sync_api import sync_playwright
        html = """<select id="gender">
          <option value="">Please select</option>
          <option value="M">Male</option>
          <option value="D">Decline to self identify</option>
        </select>"""
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            pg = b.new_page()
            pg.set_content(html)
            ok = ea._select_prefer_not_to_say(pg, ["#gender"])
            val = pg.locator("#gender").input_value()
            b.close()
        assert ok is True
        assert val == "D"  # index=1 would have wrongly picked Male (value 'M')


# ---------------------------------------------------------------------------
# Issue 6: Cold email filtering, recipient scoring, failure dedupe
# ---------------------------------------------------------------------------
class TestColdEmailFallback:
    def test_filters_noreply_privacy_example_and_self(self):
        jd = """
        Contact hr@acme.com or privacy@acme.com or noreply@acme.com.
        Example: jobs@example.com. Sender test: candidate@me.com. Legal: legal@acme.com.
        Real recruiter: priya.nair@acme.com
        """
        em, _ = bf.extract_best_recipient_email(
            jd, profile={"email": "candidate@me.com"}, company="Acme"
        )
        assert em in ("priya.nair@acme.com", "hr@acme.com")
        assert em not in ("privacy@acme.com", "noreply@acme.com", "jobs@example.com", "legal@acme.com")

    def test_only_bad_addresses_returns_none_not_noreply(self):
        em, msg = bf.extract_best_recipient_email(
            "Write to noreply@acme.com or privacy@acme.com", profile={"email": "me@x.com"}
        )
        assert em is None
        assert "filtered" in msg.lower()

    def test_send_cold_email_uses_selected_recipient_reason_and_real_filename(self, tmp_path):
        pdf = tmp_path / "Asha_Rao_CV_2026.pdf"
        pdf.write_bytes(b"%PDF-1.4\nfake")
        prompts = []
        fake_gem = MagicMock()
        fake_gem.models.generate_content.side_effect = lambda model, contents: (
            prompts.append(contents) or SimpleNamespace(text='```json\n{"subject":"Apply","body":"Hello"}\n```')
        )
        sent_msgs = []
        mock_smtp = MagicMock()
        smtp_ctx = mock_smtp.return_value.__enter__.return_value

        def fake_send(msg):
            sent_msgs.append(msg)

        smtp_ctx.send_message.side_effect = fake_send
        jd = "Contact noreply@acme.com or priya.sharma@acme.com for AI Engineer roles."
        with patch.object(bf.smtplib, "SMTP_SSL", mock_smtp):
            ok, info = bf.send_cold_email_if_found(
                jd, {"full_name": "Asha Rao", "email": "me@x.com"}, str(pdf),
                "bot@gmail.com", "pw", fake_gem, company="Acme",
                reason_context="Portal blocked by CAPTCHA",
            )
        assert ok is True, info
        assert len(sent_msgs) == 1
        m = sent_msgs[0]
        assert m["To"] == "priya.sharma@acme.com"
        atts = list(m.iter_attachments())
        assert len(atts) == 1
        assert atts[0].get_filename() == "Asha_Rao_CV_2026.pdf"
        assert "CAPTCHA" in prompts[0]

    def test_cold_email_dedupe_flags_work(self):
        assert not rf.was_cold_email_sent("https://jobs.lever.co/acme/123")
        rf.mark_cold_email_sent("https://jobs.lever.co/acme/123", "hr@acme.com")
        assert rf.was_cold_email_sent("https://jobs.lever.co/acme/123")

    def test_env_defaults(self):
        assert rf.env_flag("COLD_EMAIL_AFTER_APPLY", False) is False
        assert rf.env_flag("COLD_EMAIL_ON_FAILURE", True) is True


# ---------------------------------------------------------------------------
# Issue 7 & 8: Worker rate-limit policy, JD-preserving retry logs, escalation
# ---------------------------------------------------------------------------
class TestWorkerAndRetryMetadata:
    def test_worker_rate_limit_skips_gemini_bugfixer_and_queues(self, monkeypatch):
        import main
        bug_fixer = MagicMock()
        monkeypatch.setattr(main, "auto_bug_fixer", bug_fixer)
        monkeypatch.setattr(main, "bot", None)
        result = main._handle_worker_exception("https://jobs.example/rl", RuntimeError("GEMINI_RATE_LIMIT hit"))
        assert result == "rate_limit_queued"
        bug_fixer.assert_not_called()
        assert rf.cooldown_remaining() > 850
        q = read_queue()
        assert "https://jobs.example/rl" in q
        entry = q["https://jobs.example/rl"]
        assert 850 < (entry["next_attempt_at"] - time.time()) <= 905

    def test_worker_non_rate_limit_queues_and_runs_bugfixer(self, monkeypatch):
        import main
        bug_fixer = MagicMock()
        monkeypatch.setattr(main, "auto_bug_fixer", bug_fixer)
        result = main._handle_worker_exception("https://jobs.example/bug", RuntimeError("Element detached"))
        assert result == "exception_queued"
        bug_fixer.assert_called_once()
        assert "https://jobs.example/bug" in read_queue()

    def test_retry_preserves_real_jd_in_apply_and_log(self):
        real_jd = "Senior Python Engineer — build backend APIs at Acme Corp. Required: Python, FastAPI."
        rf.enqueue_retry("https://jobs.example/due1", reason="blocked", job_description=real_jd,
                         company="Acme", next_attempt_at=time.time() - 1)
        apply_calls = []
        log_calls = []

        def apply_fn(url, job_description="", prefer_paid_captcha=False):
            apply_calls.append((url, job_description, prefer_paid_captcha))
            return True

        def log_fn(url, job_text, success, reason="", is_failed=False, company=None):
            log_calls.append((url, job_text, success, company))

        out = rf.process_retry_queue(apply_fn, log_fn=log_fn)
        assert out == {"ran": 1, "succeeded": 1, "failed": 0, "skipped_busy": 0}
        assert apply_calls[0][1] == real_jd
        assert apply_calls[0][2] is False  # attempt 1: normal click-first strategy
        assert log_calls[0][1] == real_jd and log_calls[0][1] != "Retried"
        assert log_calls[0][3] == "Acme"
        assert "https://jobs.example/due1" not in read_queue()

    def test_retry_escalates_to_paid_first_on_attempt_2_plus(self):
        # Seed an entry that already failed once (>10s ago) and fails again -> attempts=2.
        url = "https://jobs.example/escalate"
        rf.enqueue_retry(url, reason="blocked", job_description="Python JD", next_attempt_at=time.time() - 5)
        # Age last_failure_ts so re-enqueue counts as attempt 2, keep due time in past.
        q = read_queue()
        q[url]["last_failure_ts"] = time.time() - 60
        q[url]["next_attempt_at"] = time.time() - 1
        json.dump(q, open(os.environ["RETRY_QUEUE_FILE"], "w"))
        rf.enqueue_retry(url, reason="blocked_again")
        q = read_queue()
        q[url]["next_attempt_at"] = time.time() - 1  # make due now
        json.dump(q, open(os.environ["RETRY_QUEUE_FILE"], "w"))

        seen = []

        def apply_fn(u, job_description="", prefer_paid_captcha=False):
            seen.append(prefer_paid_captcha)
            return True

        rf.process_retry_queue(apply_fn)
        assert seen == [True]  # attempt 2 escalates to paid-first solver

    def test_run_playwright_apply_forwards_prefer_paid_captcha_flag(self, monkeypatch):
        import main
        seen = {}

        def fake_impl(url, jd="", prefer_paid_captcha=False):
            seen["prefer_paid"] = prefer_paid_captcha
            return True

        monkeypatch.setattr(main, "_run_playwright_apply_impl", fake_impl)
        assert main.run_playwright_apply("https://jobs.example/x", prefer_paid_captcha=True) is True
        assert seen["prefer_paid"] is True
