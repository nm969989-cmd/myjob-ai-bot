# -*- coding: utf-8 -*-
"""Offline tests for CapSolver support, per-proxy profiles, and Telegram HITL."""

import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import botasaurus_applier as ba
import captcha_solver as cs
import human_captcha as hc
import proxy_rotator as pr
import solver_providers as sp


CLEAN_ENV = {
    "TWOCAPTCHA_API_KEY": "",
    "APIKEY_2CAPTCHA": "",
    "CAPSOLVER_API_KEY": "",
    "CAPTCHA_PROVIDER": "auto",
    "CAPTCHA_SOLVER": "1",
    "CAPTCHA_HITL": "1",
}


def _fake_resp(payload):
    r = MagicMock()
    r.json.return_value = payload
    r.status_code = 200
    return r


class SolverProviderTests(unittest.TestCase):
    def test_auto_prefers_2captcha_when_key_set_then_capsolver(self):
        with patch.dict(os.environ, {**CLEAN_ENV, "TWOCAPTCHA_API_KEY": "tc", "CAPSOLVER_API_KEY": "cs"}, clear=True):
            self.assertEqual(sp.resolve_provider(), "2captcha")
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs"}, clear=True):
            self.assertEqual(sp.resolve_provider(), "capsolver")

    def test_explicit_provider_overrides_key_priority(self):
        with patch.dict(os.environ, {**CLEAN_ENV, "TWOCAPTCHA_API_KEY": "tc", "CAPTCHA_PROVIDER": "capsolver"}, clear=True):
            self.assertEqual(sp.resolve_provider(), "capsolver")

    def test_solver_enabled_with_capsolver_only(self):
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs-key"}, clear=True):
            self.assertTrue(cs.solver_enabled())
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs-key", "CAPTCHA_SOLVER": "0"}, clear=True):
            self.assertFalse(cs.solver_enabled())

    def test_capsolver_recaptcha_task_fields_and_token(self):
        posts = []

        def fake_post(url, json=None, timeout=None):
            posts.append((url, json))
            if url.endswith("createTask"):
                return _fake_resp({"errorId": 0, "taskId": "task-1"})
            return _fake_resp({"errorId": 0, "status": "ready", "solution": {"gRecaptchaResponse": "G" * 40}})

        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs-secret-key"}, clear=True), \
             patch.object(sp.requests, "post", side_effect=fake_post), \
             patch.object(sp.time, "sleep", return_value=None):
            token = sp.solve_capsolver_recaptcha(
                "SITEKEY", "https://jobs.example/apply", version="v2", invisible=True, timeout=30
            )
        self.assertEqual(token, "G" * 40)
        create_task = posts[0][1]["task"]
        self.assertEqual(create_task["type"], "ReCaptchaV2TaskProxyLess")
        self.assertEqual(create_task["websiteKey"], "SITEKEY")
        self.assertTrue(create_task["isInvisible"])

    def test_capsolver_turnstile_task_metadata_and_token_key(self):
        captured = {}

        def fake_post(url, json=None, timeout=None):
            if url.endswith("createTask"):
                captured["task"] = json["task"]
                return _fake_resp({"errorId": 0, "taskId": "t-2"})
            return _fake_resp({"errorId": 0, "status": "ready", "solution": {"token": "TS_" + "Z" * 30}})

        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs-key"}, clear=True), \
             patch.object(sp.requests, "post", side_effect=fake_post), \
             patch.object(sp.time, "sleep", return_value=None):
            token = sp.solve_capsolver_turnstile(
                {"sitekey": "0x4AAAA", "pageurl": "https://example.com", "action": "managed",
                 "data": "cdata-123", "userAgent": "Mozilla/5.0 UA"},
                timeout=30,
            )
        self.assertTrue(token.startswith("TS_"))
        t = captured["task"]
        self.assertEqual(t["type"], "AntiTurnstileTaskProxyLess")
        self.assertEqual(t["metadata"], {"action": "managed", "cdata": "cdata-123"})
        self.assertNotIn("userAgent", t)  # CapSolver docs: userAgent ignored for Turnstile

    def test_capsolver_errors_redact_api_key(self):
        def bad_post(url, json=None, timeout=None):
            raise RuntimeError("boom clientKey=cs-super-secret-key")

        # Simulate CapSolver API error payload containing the key in errorDescription
        def api_err(url, json=None, timeout=None):
            return _fake_resp({
                "errorId": 1, "errorCode": "ERROR_KEY_DOES_NOT_EXIST",
                "errorDescription": "invalid key cs-super-secret-key",
            })

        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs-super-secret-key"}, clear=True), \
             patch.object(sp.requests, "post", side_effect=api_err):
            with self.assertRaises(sp.SolverProviderError) as ctx:
                sp.solve_capsolver_task({"type": "x"}, timeout=30)
        self.assertNotIn("cs-super-secret-key", str(ctx.exception))
        self.assertIn("ERROR_KEY_DOES_NOT_EXIST", str(ctx.exception))

    def test_capsolver_timeout_uses_deadline(self):
        clock = [1000.0]

        def fake_sleep(dt):
            clock[0] += max(float(dt), 3.0)

        def fake_post(url, json=None, timeout=None):
            if url.endswith("createTask"):
                return _fake_resp({"errorId": 0, "taskId": "t3"})
            return _fake_resp({"errorId": 0, "status": "processing"})

        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs"}, clear=True), \
             patch.object(sp.requests, "post", side_effect=fake_post), \
             patch.object(sp.time, "sleep", side_effect=fake_sleep), \
             patch.object(sp.time, "time", side_effect=lambda: clock[0]):
            with self.assertRaises(sp.SolverProviderError) as ctx:
                sp.solve_capsolver_task({"type": "x"}, timeout=25)
        self.assertIn("timed out", str(ctx.exception))

    def test_captcha_solver_dispatches_to_capsolver_and_reports_label(self):
        page = MagicMock()
        v2_info = {"type": "recaptcha_v2", "sitekey": "SK", "pageurl": "https://jobs.example/a",
                   "invisible": False, "visible": True, "bframeOpen": False}
        page.evaluate.side_effect = lambda script, arg=None: (
            None if script == cs.INIT_HOOK_JS else
            "" if script == cs.WAIT_TOKEN_JS else
            False if script == cs.CHALLENGE_OPEN_JS else
            v2_info if script == cs.DETECT_JS else
            {"injected": True, "callbackCalled": True} if script == cs.INJECT_JS else None
        )
        page.locator.return_value.inner_text.return_value = "Apply now"
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs-key"}, clear=True), \
             patch.object(sp.requests, "post", side_effect=[
                 _fake_resp({"errorId": 0, "taskId": "tx"}),
                 _fake_resp({"errorId": 0, "status": "ready", "solution": {"gRecaptchaResponse": "T" * 50}}),
             ]), \
             patch.object(sp.time, "sleep", return_value=None):
            out = cs.solve_captcha_on_page(page, click_first=False, timeout=30)
        self.assertTrue(out["success"])
        self.assertEqual(out["solver"], "capsolver")

    def test_hcaptcha_capsolver_without_2captcha_key_gives_clear_error(self):
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs", "CAPTCHA_PROVIDER": "capsolver"}, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                cs.solve_hcaptcha("SK", "https://x.example")
        self.assertIn("hCaptcha", str(ctx.exception))

    def test_hcaptcha_capsolver_falls_back_to_2captcha_when_tc_keyed(self):
        fake_tc = MagicMock()
        fake_tc.hcaptcha.return_value = {"code": "HC_" + "a" * 30}
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs", "TWOCAPTCHA_API_KEY": "tc",
                                     "CAPTCHA_PROVIDER": "capsolver"}, clear=True), \
             patch.object(cs, "_TwoCaptcha", return_value=fake_tc):
            token = cs.solve_hcaptcha("SK", "https://x.example")
            self.assertTrue(token.startswith("HC_"))
            self.assertEqual(cs.last_paid_provider_label(), "2captcha")


class TurnstileChainTests(unittest.TestCase):
    def test_paid_turnstile_provider_selects_capsolver(self):
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs"}, clear=True):
            self.assertEqual(ba._paid_turnstile_provider(), "capsolver")
            self.assertTrue(ba._twocaptcha_api_key() == "")

    def test_cf_engine_chain_runs_capsolver_in_twocaptcha_slot(self):
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPSOLVER_API_KEY": "cs", "CF_ENGINE_ORDER": "capsolver",
                                     "PROXY_TRY_DIRECT_FIRST": "1"}, clear=True), \
             patch.object(ba, "_bypass_with_twocaptcha",
                          return_value={"success": True, "engine": "capsolver", "cookies": [], "user_agent": "UA"}) as m_tc:
            res = ba.bypass_cloudflare_for_playwright("https://jobs.example/1", timeout=10)
        self.assertTrue(res["success"])
        self.assertEqual(res["engine"], "capsolver")
        m_tc.assert_called_once()


class PerProxyProfileTests(unittest.TestCase):
    def test_direct_connection_returns_base_dir(self):
        with patch.dict(os.environ, {"PER_PROXY_PROFILE": "1"}, clear=True):
            self.assertEqual(pr.profile_dir_for_proxy("/tmp/x/chrome_profile", ""), "/tmp/x/chrome_profile")

    def test_disabled_flag_returns_base_dir(self):
        with patch.dict(os.environ, {"PER_PROXY_PROFILE": "0"}, clear=True):
            self.assertEqual(
                pr.profile_dir_for_proxy("/tmp/x/chrome_profile", "http://u:p@host:8000"),
                "/tmp/x/chrome_profile",
            )

    def test_distinct_sticky_sessions_get_distinct_dirs_without_creds(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "chrome_profile_patchright")
            p1 = pr.profile_dir_for_proxy(base, "http://user-sess1:pass1@gate.example:7000")
            p1_pw2 = pr.profile_dir_for_proxy(base, "http://user-sess1:NEWPASS@gate.example:7000")
            p2 = pr.profile_dir_for_proxy(base, "http://user-sess2:pass1@gate.example:7000")
            for path in (p1, p2):
                self.assertTrue(os.path.isdir(path))
                self.assertTrue(path.startswith(os.path.join(tmp, "profiles") + os.sep))
                self.assertNotIn("pass", os.path.basename(path))
                self.assertNotIn("user-sess", os.path.basename(path))
        self.assertEqual(p1, p1_pw2)
        self.assertNotEqual(p1, p2)

    def test_botasaurus_default_profile_uses_per_proxy_subdir(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"BOTASAURUS_PROFILE_DIR": os.path.join(tmp, "bprof"), "PER_PROXY_PROFILE": "1"}, clear=True):
            d1 = ba._default_profile_dir(proxy="http://u1:p@h:8001")
            d2 = ba._default_profile_dir(proxy="http://u2:p@h:8001")
            d_direct = ba._default_profile_dir(proxy="")
        self.assertNotEqual(d1, d2)
        self.assertTrue(d_direct.endswith("bprof"))

    def test_create_botasaurus_driver_explicit_direct_proxy_not_overridden(self):
        captured = {}

        class FakeTab:
            def send(self, *a, **k):
                return None

        class FakeDriver:
            def __init__(self, **kwargs):
                captured.update(kwargs)
                self._tab = FakeTab()

            def enable_human_mode(self):
                pass

        with patch.dict(os.environ, {**CLEAN_ENV, "PER_PROXY_PROFILE": "0"}, clear=True), \
             patch.object(ba, "Driver", FakeDriver, create=True), \
             patch.object(ba, "BOTASAURUS_AVAILABLE", True), \
             patch("proxy_rotator.get_configured_proxies", return_value=["http://other:pass@host:9000"]):
            ba.create_botasaurus_driver(headless=True, profile_dir=tempfile.mkdtemp(), proxy="")
        args = captured.get("arguments", [])
        self.assertFalse(any(a.startswith("--proxy-server=") for a in args))


# ---------------------------------------------------------------------------
# Human-in-the-loop tests
# ---------------------------------------------------------------------------

class FakeBot:
    def __init__(self):
        self.sent = []
        self.edits = []
        self.answers = []
        self.callback_handlers = []
        self.on_send = None
        self._next_msg_id = 100

    def register_callback_query_handler(self, callback, func, **kwargs):
        self.callback_handlers.append((func, callback))

    def send_photo(self, chat_id, photo, caption=None, reply_markup=None, parse_mode=None):
        self._next_msg_id += 1
        self.sent.append(("photo", chat_id, caption, reply_markup))
        if self.on_send:
            self.on_send(reply_markup)
        return SimpleNamespace(message_id=self._next_msg_id)

    def send_message(self, chat_id, text, reply_markup=None):
        self._next_msg_id += 1
        self.sent.append(("text", chat_id, text, reply_markup))
        if self.on_send:
            self.on_send(reply_markup)
        return SimpleNamespace(message_id=self._next_msg_id)

    def answer_callback_query(self, cid, text=None):
        self.answers.append((cid, text))

    def edit_message_reply_markup(self, chat_id=None, message_id=None, reply_markup=None):
        self.edits.append((chat_id, message_id, reply_markup))

    def emit_callback(self, data, chat_id=555, call_id="cb1"):
        call = SimpleNamespace(
            id=call_id, data=data,
            message=SimpleNamespace(chat=SimpleNamespace(id=chat_id)),
        )
        for func, cb in self.callback_handlers:
            if func(call):
                cb(call)
                break


def _markup_cb(markup):
    try:
        # telebot InlineKeyboardMarkup -> .keyboard rows of InlineKeyboardButton
        return markup.keyboard[0][0].callback_data
    except AttributeError:
        return markup["inline_keyboard"][0][0]["callback_data"]


def _all_cbs(markup):
    if hasattr(markup, "keyboard"):
        return [b.callback_data for row in markup.keyboard for b in row]
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row]


class HumanCaptchaTests(unittest.TestCase):
    def setUp(self):
        with hc._REGISTRY_LOCK:
            hc._REQUESTS.clear()

    def _page(self, state):
        page = MagicMock()
        page.url = "https://jobs.example/apply"

        def _eval(script, arg=None):
            if script == cs.WAIT_TOKEN_JS:
                return state.get("token", "")
            if script == hc.TURNSTILE_TOKEN_JS:
                return state.get("ts_token", "")
            return ""

        page.evaluate.side_effect = _eval
        page.locator.return_value.inner_text.return_value = state.get("body", "Apply for role")
        return page

    def test_disabled_or_missing_telegram_context(self):
        with patch.dict(os.environ, {**CLEAN_ENV, "CAPTCHA_HITL": "0"}, clear=True):
            out = hc.request_human_solve(MagicMock(), FakeBot(), 555, "https://j.example")
            self.assertFalse(out["solved"])
            self.assertEqual(out["reason"], "hitl_disabled")
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            out = hc.request_human_solve(MagicMock(), None, None, "https://j.example")
            self.assertFalse(out["solved"])
            self.assertEqual(out["reason"], "no_telegram_context")

    def test_auto_token_detection_clears_buttons_and_registry(self):
        state = {"token": ""}
        bot = FakeBot()

        def schedule_token(_markup):
            def _later():
                time.sleep(0.15)
                state["token"] = "SOLVED_TOKEN_" + "x" * 40
            threading.Thread(target=_later, daemon=True).start()

        bot.on_send = schedule_token
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            out = hc.request_human_solve(
                self._page(state), bot, 555, "https://j.example", timeout=3, poll_interval=0.05
            )
        self.assertTrue(out["solved"])
        self.assertEqual(out["action"], "solved_in_browser")
        self.assertEqual(out["reason"], "token_detected")
        self.assertEqual(hc._REQUESTS, {})
        self.assertTrue(any(e[2] is None for e in bot.edits))

    def test_telegram_done_button_resolves(self):
        state = {"token": ""}
        bot = FakeBot()

        def click_done(markup):
            cb_done = [d for d in _all_cbs(markup) if d.endswith(":done")][0]

            def _later():
                time.sleep(0.05)
                state["token"] = "TOKEN_" + "b" * 40
                bot.emit_callback(cb_done, chat_id=555)
            threading.Thread(target=_later, daemon=True).start()

        bot.on_send = click_done
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            out = hc.request_human_solve(
                self._page(state), bot, 555, "https://j.example", timeout=3, poll_interval=0.05
            )
        self.assertTrue(out["solved"])
        self.assertEqual(out["action"], "solved_in_browser")
        self.assertEqual(hc._REQUESTS, {})
        self.assertTrue(len(bot.answers) >= 1)

    def test_applied_manually_button(self):
        bot = FakeBot()

        def click_manual(markup):
            cb_m = [d for d in _all_cbs(markup) if d.endswith(":manual")][0]
            threading.Timer(0.05, lambda: bot.emit_callback(cb_m, chat_id=555)).start()

        bot.on_send = click_manual
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            out = hc.request_human_solve(
                self._page({"token": ""}), bot, 555, "https://j.example", timeout=3, poll_interval=0.05
            )
        self.assertTrue(out["solved"])
        self.assertEqual(out["action"], "manual_external")
        self.assertEqual(out["solver"], "human_manual_external")
        self.assertEqual(hc._REQUESTS, {})

    def test_skip_button_stops_immediately_unsubmitted(self):
        bot = FakeBot()

        def click_skip(markup):
            cb_s = [d for d in _all_cbs(markup) if d.endswith(":skip")][0]
            threading.Timer(0.05, lambda: bot.emit_callback(cb_s, chat_id=555)).start()

        bot.on_send = click_skip
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            out = hc.request_human_solve(
                self._page({"token": ""}), bot, 555, "https://j.example", timeout=3, poll_interval=0.05
            )
        self.assertFalse(out["solved"])
        self.assertEqual(out["action"], "skip")
        self.assertEqual(hc._REQUESTS, {})

    def test_unauthorized_chat_cannot_resolve_request(self):
        bot = FakeBot()
        captured = {}

        def store_markup(markup):
            captured["cb"] = [d for d in _all_cbs(markup) if d.endswith(":skip")][0]

        def store_and_attack(markup):
            store_markup(markup)
            bot.emit_callback(captured["cb"], chat_id=999)

        bot.on_send = store_and_attack
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            out = hc.request_human_solve(
                self._page({"token": ""}), bot, 555, "https://j.example", timeout=0.4, poll_interval=0.05
            )
        self.assertEqual(out["action"], "timeout")
        self.assertTrue(any("Unauthorized" in str(a[1]) for a in bot.answers))
        self.assertEqual(hc._REQUESTS, {})

    def test_timeout_cleans_up_and_notifies(self):
        bot = FakeBot()
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            out = hc.request_human_solve(
                self._page({"token": ""}), bot, 555, "https://j.example", timeout=0.3, poll_interval=0.05
            )
        self.assertFalse(out["solved"])
        self.assertEqual(out["reason"], "human_timeout")
        self.assertEqual(hc._REQUESTS, {})
        self.assertTrue(any(s[0] == "text" and "timed out" in str(s[2]) for s in bot.sent))

    def test_callback_handler_registered_once_and_non_matching_ignored(self):
        bot = FakeBot()
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            for _ in range(2):
                hc.request_human_solve(
                    self._page({"token": ""}), bot, 555, "https://j.example", timeout=0.15, poll_interval=0.05
                )
        self.assertEqual(len(bot.callback_handlers), 1)
        func = bot.callback_handlers[0][0]
        self.assertFalse(func(SimpleNamespace(data="apply:123")))
        self.assertTrue(func(SimpleNamespace(data="capdone:abcdef1234:done")))
