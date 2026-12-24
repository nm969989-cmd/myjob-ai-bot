# -*- coding: utf-8 -*-
"""Offline tests for captcha_solver (no browser, network, or API key needed)."""

import unittest
from unittest.mock import MagicMock, patch

import captcha_solver as cs


class FakePage:
    """Minimal Playwright page stand-in driven by scripted evaluate() results."""

    def __init__(
        self,
        detect=None,
        token="",
        inject=None,
        challenge_open=False,
        body_text="",
        url="https://jobs.example.com/apply",
        frames=None,
    ):
        self.url = url
        self._detect = detect
        self._token = token
        self._inject = inject if inject is not None else {"injected": True, "callbackCalled": True}
        self._challenge_open = challenge_open
        self._body_text = body_text
        self.frames = frames or []
        self.context = MagicMock()
        self.evaluate_calls = []
        self.frame_locator_calls = 0

    def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        if script == cs.INIT_HOOK_JS:
            return None
        if script == cs.DETECT_JS:
            if isinstance(self._detect, Exception):
                raise self._detect
            return self._detect
        if script == cs.WAIT_TOKEN_JS:
            return self._token() if callable(self._token) else self._token
        if script == cs.CHALLENGE_OPEN_JS:
            return self._challenge_open() if callable(self._challenge_open) else self._challenge_open
        if script == cs.INJECT_JS:
            if isinstance(self._inject, Exception):
                raise self._inject
            return self._inject
        return None

    def locator(self, sel):
        loc = MagicMock()
        loc.inner_text.return_value = self._body_text
        return loc

    def frame_locator(self, sel):
        self.frame_locator_calls += 1
        raise RuntimeError("no iframe in fake page")


def _v2_descriptor(**kw):
    base = {"type": "recaptcha_v2", "sitekey": "SITEKEY", "pageurl": "https://a/apply", "invisible": False, "visible": True}
    base.update(kw)
    return base


class DetectTests(unittest.TestCase):
    def test_returns_none_when_no_captcha(self):
        page = FakePage(detect={"type": None, "sitekey": None, "pageurl": ""})
        self.assertIsNone(cs.detect_captcha(page))

    def test_returns_none_when_evaluate_fails(self):
        page = FakePage(detect=RuntimeError("page closed"))
        self.assertIsNone(cs.detect_captcha(page))

    def test_passes_allow_v3_flag_to_js(self):
        page = FakePage(detect=_v2_descriptor())
        cs.detect_captcha(page, allow_v3=True)
        det_calls = [a for s, a in page.evaluate_calls if s == cs.DETECT_JS]
        self.assertEqual(det_calls, [{"allowV3": True}])

    def test_detect_js_only_reports_v3_when_allow_v3(self):
        # Static contract: v3 branch is guarded by allowV3 and grecaptcha presence.
        self.assertIn("if (allowV3 && typeof window.grecaptcha !== 'undefined')", cs.DETECT_JS)

    def test_inject_js_never_creates_dom_elements(self):
        self.assertNotIn("createElement", cs.INJECT_JS)
        self.assertNotIn("appendChild", cs.INJECT_JS)

    def test_inject_js_scoped_callback(self):
        self.assertIn("__recaptchaRenders", cs.INJECT_JS)
        self.assertNotIn("___grecaptcha_cfg", cs.INJECT_JS)


class SolverGateTests(unittest.TestCase):
    def test_disabled_without_api_key(self):
        with patch.dict("os.environ", {"TWOCAPTCHA_API_KEY": "", "APIKEY_2CAPTCHA": ""}, clear=False):
            self.assertFalse(cs.solver_enabled())

    def test_generic_captcha_api_key_alias_removed(self):
        with patch.dict(
            "os.environ",
            {"TWOCAPTCHA_API_KEY": "", "APIKEY_2CAPTCHA": "", "CAPTCHA_API_KEY": "other-provider-key"},
            clear=False,
        ):
            self.assertEqual(cs.captcha_api_key(), "")

    def test_alt_2captcha_alias_still_accepted(self):
        with patch.dict("os.environ", {"TWOCAPTCHA_API_KEY": "", "APIKEY_2CAPTCHA": "alt-key"}, clear=False):
            self.assertEqual(cs.captcha_api_key(), "alt-key")

    def test_disabled_when_switch_off(self):
        with patch.dict("os.environ", {"TWOCAPTCHA_API_KEY": "k", "CAPTCHA_SOLVER": "0"}, clear=False):
            self.assertFalse(cs.solver_enabled())


class OrchestratorTests(unittest.TestCase):
    def test_already_solved_token_is_not_touched(self):
        page = FakePage(detect=_v2_descriptor(), token="x" * 40)
        solver_fn = MagicMock(return_value="PAID")
        res = cs.solve_captcha_on_page(page, solver_fn=solver_fn)
        self.assertTrue(res["success"])
        self.assertEqual(res["solver"], "already_solved")
        solver_fn.assert_not_called()
        self.assertEqual(page.frame_locator_calls, 0)

    def test_no_captcha_is_not_an_error(self):
        page = FakePage(detect={"type": None})
        res = cs.solve_captcha_on_page(page, click_first=False)
        self.assertFalse(res["success"])
        self.assertEqual(res["reason"], "no_captcha")

    def test_false_positive_grecaptcha_only_never_pays_without_force(self):
        # DETECT_JS returns None for a script-only grecaptcha page when allowV3=False
        page = FakePage(detect={"type": None})
        solver_fn = MagicMock(return_value="PAID")
        with patch.object(cs, "solver_enabled", return_value=True), patch.object(cs, "page_says_blocked", return_value=False):
            res = cs.solve_captcha_on_page(page, click_first=False, force=False, solver_fn=solver_fn)
        self.assertEqual(res["reason"], "no_captcha")
        solver_fn.assert_not_called()

    def test_v3_paid_skipped_pre_submit_when_not_blocking(self):
        page = FakePage(detect=_v2_descriptor(type="recaptcha_v3"), body_text="Apply for this job")
        solver_fn = MagicMock(return_value="PAID")
        with patch.object(cs, "solver_enabled", return_value=True):
            res = cs.solve_captcha_on_page(page, click_first=False, force=False, solver_fn=solver_fn)
        self.assertFalse(res["success"])
        self.assertEqual(res["reason"], "captcha_not_blocking_paid_skipped")
        solver_fn.assert_not_called()

    def test_paid_path_allowed_on_visible_widget_and_injects(self):
        page = FakePage(detect=_v2_descriptor(), token="")
        with patch.object(cs, "solver_enabled", return_value=True), patch.object(cs, "audio_solver_enabled", return_value=False):
            res = cs.solve_captcha_on_page(
                page, click_first=False, solver_fn=lambda info, t: "TOKEN-XYZ"
            )
        self.assertTrue(res["success"])
        self.assertEqual(res["solver"], "2captcha")
        inject_args = [a for s, a in page.evaluate_calls if s == cs.INJECT_JS]
        self.assertEqual(inject_args, [["TOKEN-XYZ", "recaptcha_v2", "SITEKEY"]])

    def test_audio_path_preferred_over_paid(self):
        page = FakePage(detect=_v2_descriptor(), token="")
        solver_fn = MagicMock(return_value="PAID")
        with patch.object(cs, "audio_solver_enabled", return_value=True), patch.object(
            cs, "get_bframe", return_value=object()
        ), patch.object(cs, "solve_recaptcha_audio", return_value=True) as audio:
            res = cs.solve_captcha_on_page(
                page, click_first=False, force=True, solver_fn=solver_fn
            )
        self.assertTrue(res["success"])
        self.assertEqual(res["solver"], "audio_speech")
        audio.assert_called_once()
        solver_fn.assert_not_called()

    def test_paid_solver_exception_contained(self):
        page = FakePage(detect=_v2_descriptor())

        def boom(info, t):
            raise RuntimeError("2captcha: ERROR_ZERO_BALANCE")

        with patch.object(cs, "solver_enabled", return_value=True):
            res = cs.solve_captcha_on_page(page, click_first=False, force=True, solver_fn=boom)
        self.assertFalse(res["success"])
        self.assertIn("ERROR_ZERO_BALANCE", res["reason"])

    def test_inject_failure_reported(self):
        page = FakePage(
            detect=_v2_descriptor(),
            inject={"injected": False, "callbackCalled": False, "error": "no field"},
        )
        with patch.object(cs, "solver_enabled", return_value=True):
            res = cs.solve_captcha_on_page(
                page, click_first=False, force=True, solver_fn=lambda info, t: "T"
            )
        self.assertFalse(res["success"])
        self.assertIn("inject_failed", res["reason"])


class ProviderTests(unittest.TestCase):
    def test_timeout_passed_to_both_timeout_params(self):
        fake = MagicMock()
        fake.recaptcha.return_value = {"code": "tok"}
        with patch.object(cs, "_TwoCaptcha", return_value=fake) as cls, patch.dict(
            "os.environ", {"TWOCAPTCHA_API_KEY": "key"}, clear=False
        ):
            tok = cs.solve_recaptcha("SITE", "https://a", version="v2", invisible=False, timeout=30)
        self.assertEqual(tok, "tok")
        cls.assert_called_once_with("key", defaultTimeout=30, recaptchaTimeout=30)
        fake.recaptcha.assert_called_once_with("SITE", "https://a", version="v2")

    def test_invisible_flag_and_v3_action(self):
        fake = MagicMock()
        fake.recaptcha.return_value = {"code": "tok"}
        with patch.object(cs, "_TwoCaptcha", return_value=fake), patch.dict(
            "os.environ", {"TWOCAPTCHA_API_KEY": "key"}, clear=False
        ):
            cs.solve_recaptcha("SITE", "https://a", version="v2", invisible=True, timeout=30)
            cs.solve_recaptcha("SITE", "https://a", version="v3", action="apply", timeout=30)
        self.assertEqual(fake.recaptcha.call_args_list[0].kwargs["invisible"], 1)
        self.assertEqual(fake.recaptcha.call_args_list[1].kwargs["action"], "apply")

    def test_hcaptcha_uses_both_timeouts(self):
        fake = MagicMock()
        fake.hcaptcha.return_value = {"code": "tok"}
        with patch.object(cs, "_TwoCaptcha", return_value=fake) as cls, patch.dict(
            "os.environ", {"TWOCAPTCHA_API_KEY": "key"}, clear=False
        ):
            tok = cs.solve_hcaptcha("H", "https://a", timeout=45)
        self.assertEqual(tok, "tok")
        cls.assert_called_once_with("key", defaultTimeout=45, recaptchaTimeout=45)
        fake.hcaptcha.assert_called_once_with("H", "https://a")


class AudioSolverTests(unittest.TestCase):
    def test_audio_solver_submits_transcript_and_detects_token(self):
        bframe = MagicMock()
        page = FakePage(frames=[type("F", (), {"url": "https://www.google.com/recaptcha/api2/bframe?k=X"})()])
        # get_bframe filters page.frames — use a simple namespace with url
        class _Frame:
            url = "https://www.google.com/recaptcha/api2/bframe?k=X"

        page.frames = [_Frame()]
        tokens = iter(["", "A" * 50, "A" * 50, "A" * 50, "A" * 50, "A" * 50])
        orig_eval = page.evaluate

        def eval_side(script, arg=None):
            if script == cs.WAIT_TOKEN_JS:
                return next(tokens, "A" * 50)
            if script == cs.CHALLENGE_OPEN_JS:
                return False
            return None

        page.evaluate = eval_side
        loc = MagicMock()
        bframe.locator.return_value = loc

        with patch.object(cs, "audio_solver_enabled", return_value=True), patch.object(
            cs, "get_bframe", return_value=bframe
        ), patch.object(cs, "_locate_mp3_url", return_value="https://www.google.com/audio.mp3"), patch.object(
            cs, "_download_and_transcribe", return_value="seventeen blue"
        ) as dl, patch("time.sleep"):
            ok = cs.solve_recaptcha_audio(page, timeout=30, attempts=1)

        self.assertTrue(ok)
        dl.assert_called_once()
        loc.first.fill.assert_called_with("seventeen blue")
        requested = [c.args[0] for c in bframe.locator.call_args_list]
        self.assertIn("#recaptcha-audio-button", requested)
        self.assertIn("#recaptcha-verify-button", requested)
        self.assertGreaterEqual(loc.first.click.call_count, 3)

    def test_audio_solver_handles_transcription_failure(self):
        bframe = MagicMock()
        bframe.locator.return_value = MagicMock()
        with patch.object(cs, "audio_solver_enabled", return_value=True), patch.object(
            cs, "get_bframe", return_value=bframe
        ), patch.object(cs, "_locate_mp3_url", return_value="https://x/a.mp3"), patch.object(
            cs, "_download_and_transcribe", side_effect=RuntimeError("UnknownValueError")
        ), patch.object(cs, "read_token", return_value=""), patch("time.sleep"):
            ok = cs.solve_recaptcha_audio(FakePage(), timeout=30, attempts=2)
        self.assertFalse(ok)


class PageHelperTests(unittest.TestCase):
    def test_page_says_blocked_and_success(self):
        self.assertTrue(cs.page_says_blocked(FakePage(body_text="Error: Please complete the CAPTCHA before continuing")))
        self.assertFalse(cs.page_says_blocked(FakePage(body_text="Welcome to the careers page")))
        self.assertTrue(cs.page_says_success(FakePage(body_text="Thank you for applying! We will be in touch.")))
        self.assertFalse(cs.page_says_success(FakePage(body_text="Resume uploaded successfully")))

    def test_click_selector_falls_back_to_js(self):
        class _ClickPage(FakePage):
            def locator(self, sel):
                raise RuntimeError("not actionable")

        page = _ClickPage()
        page.evaluate = MagicMock(return_value=True)
        self.assertTrue(cs.click_selector(page, "button[type=submit]"))


class BotasaurusBridgeTests(unittest.TestCase):
    def test_botasaurus_no_captcha(self):
        import botasaurus_applier as ba

        driver = MagicMock()
        driver.run_js.return_value = None
        res = ba.solve_recaptcha_for_botasaurus(driver)
        self.assertFalse(res["solved"])
        self.assertEqual(res["reason"], "no_captcha")

    def test_botasaurus_inject_js_never_creates_fields(self):
        import botasaurus_applier as ba

        js = ba._botasaurus_inject_token_js('tok"; drop', "recaptcha_v2")
        self.assertNotIn("createElement", js)
        self.assertIn("g-recaptcha-response", js)


if __name__ == "__main__":
    unittest.main()
