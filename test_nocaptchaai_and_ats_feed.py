"""Tests for NoCaptcha AI provider integration and the public ATS board job feeder.

All network calls are mocked here so the suite runs offline and deterministically.
"""

from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace

import pytest

import solver_providers as sp
import captcha_solver as cs
import ats_board_feed as feed


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for k in (
        "TWOCAPTCHA_API_KEY", "APIKEY_2CAPTCHA", "CAPSOLVER_API_KEY",
        "NOCAPTCHAAI_API_KEY", "NOCAPTCHAAI_KEY", "NOCAPTCHAAI_BASE_URL",
        "CAPTCHA_PROVIDER", "NOCAPTCHAAI_GRID_SOLVER", "NOCAPTCHAAI_CF_BYPASS",
        "CAPTCHA_AUDIO_NCAI_TRANSCRIBE", "ATS_BOARDS", "ATS_BOARDS_FILE",
        "ATS_FEED_KEYWORDS", "ATS_FEED_LOCATIONS", "ATS_FEED_EXCLUDE_KEYWORDS",
        "ATS_FEED_ENABLED", "ATS_FEED_STATE_FILE",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(sp.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setenv("ATS_BOARDS_FILE", str(tmp_path / "nonexistent_boards.json"))
    yield


class FakeHttpResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class RecorderPost:
    """Replaces requests.post for solver_providers tests with a script queue."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.responses.pop(0) if self.responses else {"errorId": 0, "status": "processing"}
        if isinstance(item, Exception):
            raise item
        return FakeHttpResponse(item)


# ---------------------------------------------------------------------------
# 1. NoCaptcha AI provider selection
# ---------------------------------------------------------------------------

def test_nc_provider_aliases_and_auto_order(monkeypatch):
    for alias in ("nocaptchaai", "nocaptcha", "ncai", "nc"):
        monkeypatch.setenv("CAPTCHA_PROVIDER", alias)
        assert sp.requested_provider() == "nocaptchaai"
        assert sp.resolve_provider("recaptcha") == "nocaptchaai"

    monkeypatch.setenv("CAPTCHA_PROVIDER", "auto")
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    assert sp.resolve_provider() == "nocaptchaai"  # only NCAI keyed
    monkeypatch.setenv("CAPSOLVER_API_KEY", "cs-key")
    assert sp.resolve_provider() == "capsolver"    # CapSolver preferred over NCAI
    monkeypatch.setenv("TWOCAPTCHA_API_KEY", "tc-key")
    assert sp.resolve_provider() == "2captcha"     # 2captcha preferred first


def test_nc_paid_provider_configured_and_label(monkeypatch):
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    assert sp.paid_provider_configured(True) is True
    assert sp.active_label(True) == "nocaptchaai"
    monkeypatch.setenv("CAPTCHA_PROVIDER", "2captcha")
    assert sp.paid_provider_configured(True) is False  # explicit 2captcha without TC key


# ---------------------------------------------------------------------------
# 2. NoCaptcha AI async task client (Turnstile + Grid)
# ---------------------------------------------------------------------------

def test_nc_turnstile_create_and_poll(monkeypatch):
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "secret_nc_key")
    rec = RecorderPost([
        {"errorId": 0, "status": "idle", "taskId": "TASK123"},
        {"errorId": 0, "status": "processing"},
        {"errorId": 0, "status": "ready", "solution": {"token": "turnstile-tok-xyz"}},
    ])
    monkeypatch.setattr(sp.requests, "post", rec)

    tok = sp.solve_nocaptchaai_turnstile(
        {"sitekey": "0xSITE", "pageurl": "https://jobs.example.com/apply"}, timeout=60
    )
    assert tok == "turnstile-tok-xyz"
    assert rec.calls[0][0] == "https://api.nocaptchaai.com/createTask"
    assert rec.calls[1][0] == "https://api.nocaptchaai.com/getTaskResult"
    assert rec.calls[0][1]["json"] == {
        "clientKey": "secret_nc_key",
        "task": {
            "type": "TurnstileTaskProxyLess",
            "websiteURL": "https://jobs.example.com/apply",
            "websiteKey": "0xSITE",
        },
    }
    assert rec.calls[1][1]["json"] == {"clientKey": "secret_nc_key", "taskId": "TASK123"}


def test_nc_permanent_error_fails_fast_and_redacts(monkeypatch):
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "topsecret123")
    rec = RecorderPost([
        {"code": 3, "msg": f"ZERO_BALANCE for topsecret123"},
        {"code": 16, "msg": "RATE_LIMITED", "retryAfterSec": 1},
    ])
    monkeypatch.setattr(sp.requests, "post", rec)
    with pytest.raises(sp.SolverProviderError) as ei:
        sp.solve_nocaptchaai_task({"type": "TurnstileTaskProxyLess"})
    assert len(rec.calls) == 1  # ZERO_BALANCE is non-retryable — no retry storm
    assert "topsecret123" not in str(ei.value)
    assert "***REDACTED***" in str(ei.value)


def test_nc_transient_error_backoff_then_success(monkeypatch):
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    rec = RecorderPost([
        {"code": 16, "msg": "RATE_LIMITED", "retryAfterSec": 0.5},  # transient create error
        {"taskId": "T2", "errorId": 0},
        {"status": "ready", "solution": {"token": "ok-token"}},
    ])
    monkeypatch.setattr(sp.requests, "post", rec)
    tok = sp.solve_nocaptchaai_turnstile({"sitekey": "k", "pageurl": "https://x.example"})
    assert tok == "ok-token"
    assert len(rec.calls) == 3  # retried createTask once, then polled once


def test_nc_audio_multipart_format(monkeypatch):
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-audio-key")
    rec = RecorderPost([{"solution": "1 9 4 0 3", "id": "req_1"}])
    monkeypatch.setattr(sp.requests, "post", rec)
    out = sp.solve_nocaptchaai_audio(mp3_bytes=b"\xff\xfbMP3BYTES")
    assert out == "1 9 4 0 3"
    _, kw = rec.calls[0]
    assert kw["headers"]["apikey"] == "nc-audio-key"
    assert kw["data"] == {"method": "rcaudio"}
    assert kw["files"]["audio"][1] == b"\xff\xfbMP3BYTES"
    assert kw["json"] is None  # must NOT JSON-encode multipart audio


def test_nc_grid_parsing_and_validation(monkeypatch):
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    rec = RecorderPost([
        {"taskId": "G1"},
        {"status": "ready", "solution": {"objects": [3, 0, 7, 3, 99]}},
        {"taskId": "G2"},
        {"status": "ready", "solution": {"hasObject": [True, False, True] + [False] * 13}},
    ])
    monkeypatch.setattr(sp.requests, "post", rec)

    imgs = [base64.b64encode(b"tile").decode()] * 9
    idx1 = sp.solve_nocaptchaai_grid(imgs, "traffic lights", "33", "https://example.com")
    assert idx1 == [0, 3, 7]  # deduped + out-of-range 99 dropped
    assert rec.calls[0][1]["json"]["task"]["questionType"] == "33"

    imgs16 = [base64.b64encode(b"t").decode()] * 16
    idx2 = sp.solve_nocaptchaai_grid(imgs16, "buses", "44", "https://example.com")
    assert idx2 == [0, 2]

    with pytest.raises(sp.SolverProviderError):
        sp.solve_nocaptchaai_grid(imgs[:5], "q", "33", "https://example.com")  # 5 != 9


# ---------------------------------------------------------------------------
# 3. captcha_solver integration (grid clicker, audio fallback, orchestrator)
# ---------------------------------------------------------------------------

class FakeLoc:
    def __init__(self, root, sel, idx=None):
        self.root = root
        self.sel = sel
        self.idx = idx

    @property
    def first(self):
        return self

    def nth(self, i):
        return FakeLoc(self.root, self.sel, i)

    def click(self, timeout=4000):
        self.root.clicks.append((self.sel, self.idx))
        if self.sel == "#recaptcha-verify-button":
            self.root.verified = True
        return None

    def count(self):
        return 1

    def is_visible(self):
        return True

    def fill(self, val):
        pass


class FakeBframe:
    def __init__(self, meta, fetch_map=None, token_after_verify=True):
        self.meta = meta
        self.fetch_map = fetch_map or {}
        self.clicks = []
        self.verified = False
        self.token_after_verify = token_after_verify

    def evaluate(self, script, arg=None):
        if "const tds =" in script:
            return self.meta
        if "async (srcs)" in script:
            return {u: self.fetch_map.get(u, base64.b64encode(u.encode()).decode()) for u in arg}
        return None

    def locator(self, sel):
        return FakeLoc(self, sel)


class FakePageForGrid:
    def __init__(self, bframe):
        self.url = "https://jobs.example.com/apply"
        self._bframe = bframe
        self._solved = False

    def bring_to_front(self):
        pass


def test_solve_recaptcha_grid_ncai_clicks_tiles_and_verifies(monkeypatch):
    urls = [f"https://www.google.com/recaptcha/img/{i}.png" for i in range(9)]
    bframe = FakeBframe({
        "count": 9,
        "question": "Select all squares with\ntraffic lights\nIf there are none, click skip",
        "urls": urls,
    })
    page = FakePageForGrid(bframe)
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    monkeypatch.setattr(cs, "get_bframe", lambda p: bframe)
    monkeypatch.setattr(cs, "read_token", lambda p: "tok123" if page._solved else "")
    monkeypatch.setattr(cs, "is_challenge_open", lambda p: not page._solved)
    monkeypatch.setattr(cs.time, "sleep", lambda *_a, **_k: None)

    def fake_verify_check(pg, bf, wait_seconds=8.0):
        page._solved = True
        return True

    monkeypatch.setattr(cs, "_challenge_cleared_or_solved", fake_verify_check)
    captured = {}

    def fake_grid_call(images, question, qtype, url, timeout=60.0):
        captured.update(images=images, question=question, qtype=qtype)
        return [1, 4]

    monkeypatch.setattr(sp, "solve_nocaptchaai_grid", fake_grid_call)
    ok = cs.solve_recaptcha_grid_ncai(page, timeout=60)
    assert ok is True
    assert captured["question"] == "Select all squares with traffic lights"
    assert captured["qtype"] == "33"
    assert len(captured["images"]) == 9
    clicked_tiles = [c[1] for c in bframe.clicks if c[0] == "td.rc-imageselect-tile"]
    assert clicked_tiles == [1, 4]
    assert any(c[0] == "#recaptcha-verify-button" for c in bframe.clicks)


def test_solve_recaptcha_grid_ncai_split_33_and_empty_skip(monkeypatch):
    shared = "https://www.google.com/recaptcha/api2/payload?c=shared"
    bframe = FakeBframe({
        "count": 9,
        "question": "Select all crosswalks",
        "urls": [shared] * 9,  # all 9 cells share one composite URL
    })
    page = FakePageForGrid(bframe)
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    monkeypatch.setattr(cs, "get_bframe", lambda p: bframe)
    monkeypatch.setattr(cs, "read_token", lambda p: "")
    monkeypatch.setattr(cs, "is_challenge_open", lambda p: False)  # cleared after round 1
    monkeypatch.setattr(cs.time, "sleep", lambda *_a, **_k: None)

    seen = {}

    def fake_grid_call(images, question, qtype, url, timeout=60.0):
        seen.update(count=len(images), qtype=qtype)
        return []  # nothing matched -> click skip/verify

    monkeypatch.setattr(sp, "solve_nocaptchaai_grid", fake_grid_call)
    cs.solve_recaptcha_grid_ncai(page, timeout=40, max_rounds=1)
    assert seen == {"count": 1, "qtype": "split_33"}
    assert not [c for c in bframe.clicks if c[0] == "td.rc-imageselect-tile"]
    assert any(c[0] == "#recaptcha-verify-button" for c in bframe.clicks)


def test_solve_captcha_on_page_uses_ncai_grid_without_audio(monkeypatch):
    bframe = FakeBframe({"count": 9, "question": "buses", "urls": ["u"] * 9})
    page = FakePageForGrid(bframe)
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    monkeypatch.setenv("CAPTCHA_AUDIO_SOLVER", "0")
    monkeypatch.setattr(cs, "detect_captcha", lambda p, allow_v3=False: {
        "type": "recaptcha_v2", "sitekey": "sk", "visible": True, "bframeOpen": True,
        "pageurl": page.url, "invisible": False,
    })
    monkeypatch.setattr(cs, "get_bframe", lambda p: bframe)
    monkeypatch.setattr(cs, "is_challenge_open", lambda p: True)
    monkeypatch.setattr(cs, "solve_recaptcha_grid_ncai", lambda p, timeout=None: True)
    monkeypatch.setattr(cs, "solve_recaptcha", lambda *a, **k: (_ for _ in ()).throw(AssertionError("token path should not run")))

    res = cs.solve_captcha_on_page(page, click_first=False, timeout=60)
    assert res["success"] is True
    assert res["solver"] == "nocaptchaai_grid"


def test_download_and_transcribe_prefers_ncai_then_falls_back(monkeypatch):
    class Resp:
        content = b"fake-mp3-bytes"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(cs.requests, "get", lambda u, timeout=20: Resp())
    monkeypatch.setattr(sp, "nc_api_key", lambda: "nc-key")
    monkeypatch.setattr(sp, "solve_nocaptchaai_audio", lambda mp3_path=None, timeout=60: "7 3 9 2")
    # ffmpeg must NOT run when NCAI returns transcript
    monkeypatch.setattr(cs.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ffmpeg not expected")))
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        assert cs._download_and_transcribe("https://google.example/mp3", d) == "7 3 9 2"


# ---------------------------------------------------------------------------
# 4. CF Turnstile bridge provider wiring (opt-in wallet flag)
# ---------------------------------------------------------------------------

def test_cf_paid_slot_ncai_opt_in(monkeypatch):
    import botasaurus_applier as ba

    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    # Default OFF so free plan users aren't hit with wallet-billing errors
    assert ba._paid_turnstile_provider() is None

    monkeypatch.setenv("NOCAPTCHAAI_CF_BYPASS", "1")
    assert ba._paid_turnstile_provider() == "nocaptchaai"

    monkeypatch.setattr(sp, "solve_nocaptchaai_turnstile", lambda params, timeout=90.0: "nc-ts-token")
    tok = ba._solve_twocaptcha_turnstile({"sitekey": "s", "pageurl": "https://x"}, timeout=30, provider="nocaptchaai")
    assert tok == "nc-ts-token"


def test_cf_order_alias_nocaptchaai(monkeypatch):
    import botasaurus_applier as ba

    monkeypatch.setenv("CF_ENGINE_ORDER", "nocaptchaai")
    monkeypatch.setenv("NOCAPTCHAAI_API_KEY", "nc-key")
    monkeypatch.setenv("NOCAPTCHAAI_CF_BYPASS", "1")
    monkeypatch.setenv("PROXY_TRY_DIRECT_FIRST", "0")
    monkeypatch.setenv("AUTO_FETCH_FREE_PROXIES", "0")

    called = []

    def fake_worker(url, timeout=75, proxy=None, stop_event=None):
        called.append(url)
        return {"success": True, "engine": "nocaptchaai", "cookies": [], "user_agent": "UA"}

    monkeypatch.setattr(ba, "_bypass_with_twocaptcha", fake_worker)
    # Ensure chain gets straight to paid slot without proxies
    res = ba.bypass_cloudflare_for_playwright("https://example.com/job", timeout=10, headless=True)
    assert res["success"] is True
    assert res.get("engine") in ("nocaptchaai", "twocaptcha")
    assert called == ["https://example.com/job"]


# ---------------------------------------------------------------------------
# 5. Public ATS board feeder
# ---------------------------------------------------------------------------

class FakeBoardSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if url not in self.routes:
            return SimpleNamespace(status_code=404, json=lambda: {})
        val = self.routes[url]
        if isinstance(val, Exception):
            raise val
        return SimpleNamespace(status_code=200, json=lambda: val)


def test_load_boards_env_and_file_formats(monkeypatch, tmp_path):
    bfile = tmp_path / "ats_boards.json"
    bfile.write_text(json.dumps({
        "greenhouse": ["databricks", "acme-corp"],
        "lever": [{"slug": "binance", "name": "Binance"}],
        "ashby": ["../bad slug!"],
    }))
    monkeypatch.setenv("ATS_BOARDS_FILE", str(bfile))
    monkeypatch.setenv("ATS_BOARDS", "greenhouse:databricks|stripe,ashby:linear")
    boards = feed.load_boards()
    pairs = {(b["type"], b["slug"]) for b in boards}
    assert ("greenhouse", "databricks") in pairs
    assert ("greenhouse", "stripe") in pairs
    assert ("greenhouse", "acme-corp") in pairs
    assert ("lever", "binance") in pairs
    assert ("ashby", "linear") in pairs
    assert all("/" not in b["slug"] for b in boards)
    binance = next(b for b in boards if b["slug"] == "binance")
    assert binance["name"] == "Binance"


def test_fetch_board_normalizes_all_three_sources():
    gh_payload = {"jobs": [{
        "id": 101, "title": "Software Engineer, Backend",
        "location": {"name": "Bengaluru, India"},
        "content": "<p>Build <b>Python</b> services</p><script>evil()</script>",
        "updated_at": "2026-12-01T10:00:00Z",
    }]}
    lv_payload = [{
        "id": "7c5d03b5-ce74-45b7-b38d-c46adce58047", "text": "Backend Developer",
        "categories": {"location": "India", "commitment": "Full-time"},
        "descriptionPlain": "Build APIs", "createdAt": 1765000000000,
    }]
    ash_payload = {"jobs": [{
        "id": "d3bc1ced-3ce4-4086-a050-555055dbb1ff", "title": "Software Engineer",
        "location": "India - Remote", "jobUrl": "https://jobs.ashbyhq.com/acme/d3bc1ced-3ce4-4086-a050-555055dbb1ff",
        "descriptionPlain": "Fullstack work", "publishedAt": "2026-12-02T08:00:00Z",
    }]}
    sess = FakeBoardSession({
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": gh_payload,
        "https://api.lever.co/v0/postings/acme?mode=json": lv_payload,
        "https://api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true": ash_payload,
    })
    gh = feed.fetch_board({"type": "greenhouse", "slug": "acme", "name": "Acme"}, session=sess)[0]
    lv = feed.fetch_board({"type": "lever", "slug": "acme", "name": "Acme"}, session=sess)[0]
    ash = feed.fetch_board({"type": "ashby", "slug": "acme", "name": "Acme"}, session=sess)[0]

    assert gh["url"] == "https://job-boards.greenhouse.io/acme/jobs/101"
    assert gh["location"] == "Bengaluru, India"
    assert "Build Python services" in gh["description"] and "evil()" not in gh["description"]
    # Entity-encoded HTML (Greenhouse style) must also strip cleanly
    assert feed._strip_html("&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;/p&gt;").strip() == "Hello world"
    assert lv["url"] == "https://jobs.lever.co/acme/7c5d03b5-ce74-45b7-b38d-c46adce58047"
    assert lv["posted_ts"] > 1e9  # ms converted to seconds
    assert ash["url"].startswith("https://jobs.ashbyhq.com/acme/")


def test_feeder_filters_and_dedupes(tmp_path, monkeypatch):
    now = time.time()
    gh_jobs = [
        {"key": "greenhouse:acme:1", "ats_type": "greenhouse", "company": "Acme", "title": "Backend Python Engineer", "url": "https://job-boards.greenhouse.io/acme/jobs/1", "location": "Chennai, India", "description": "JD 1 " * 50, "posted_ts": now},
        {"key": "greenhouse:acme:2", "ats_type": "greenhouse", "company": "Acme", "title": "Senior Python Staff Engineer", "url": "https://job-boards.greenhouse.io/acme/jobs/2", "location": "Chennai, India", "description": "JD senior", "posted_ts": now},
        {"key": "greenhouse:acme:3", "ats_type": "greenhouse", "company": "Acme", "title": "Python Backend Engineer (Leaderboard)", "url": "https://job-boards.greenhouse.io/acme/jobs/3", "location": "Berlin, Germany", "description": "JD berlin", "posted_ts": now},
        {"key": "greenhouse:acme:4", "ats_type": "greenhouse", "company": "Acme", "title": "Python Backend Engineer Remote", "url": "https://job-boards.greenhouse.io/acme/jobs/4", "location": "India", "description": "JD 4 " * 50, "posted_ts": now - 120 * 86400},
    ]
    # 'Leaderboard' should NOT match word-boundary exclude 'lead'
    assert feed.matches_filters(gh_jobs[2], keywords="python", locations="berlin", exclude_keywords="lead", max_age_days=60)
    assert not feed.matches_filters(gh_jobs[2], keywords="python", locations="india", exclude_keywords="lead", max_age_days=60)

    gh_url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
    raw_gh = {"jobs": [
        {"id": 1, "title": j["title"], "location": {"name": j["location"]}, "content": "<p>" + j["description"] + "</p>", "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(j["posted_ts"]))}
        for j in gh_jobs
    ]}

    def run_once():
        sess = FakeBoardSession({gh_url: raw_gh})
        enqueued, notes = [], []
        spath = str(tmp_path / "state.json")
        st = feed.poll_and_enqueue(
            enqueue_fn=enqueued.append,
            notify_fn=lambda job: notes.append(job["title"]),
            max_total=5, max_per_board=3,
            session=sess, state_path=spath,
        )
        return st, enqueued, notes

    monkeypatch.setenv("ATS_BOARDS", "greenhouse:acme")
    monkeypatch.setenv("ATS_FEED_KEYWORDS", "python")
    monkeypatch.setenv("ATS_FEED_LOCATIONS", "india,remote")
    monkeypatch.setenv("ATS_FEED_EXCLUDE_KEYWORDS", "senior,lead")

    s1, enq1, notes1 = run_once()
    assert s1["enqueued"] == 1  # only #1 (senior #2 excluded, Berlin #3 excluded, 120d-old #4 excluded)
    assert enq1 == ["https://job-boards.greenhouse.io/acme/jobs/1"]
    assert "JD 1" in feed.get_cached_jd(enq1[0])

    # Second poll: deduped via state file -> zero new enqueues
    s2, enq2, _ = run_once()
    assert s2["enqueued"] == 0 and enq2 == []

    # One failing board must not crash or stop other boards
    monkeypatch.setenv("ATS_BOARDS", "greenhouse:brokenboard;greenhouse:acme")
    sess_bad = FakeBoardSession({
        "https://boards-api.greenhouse.io/v1/boards/brokenboard/jobs?content=true": RuntimeError("boom"),
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": {"jobs": [
            {"id": 9, "title": "Python Engineer", "location": {"name": "India"}, "content": "fresh"}
        ]},
    })
    enq3 = []
    st3 = feed.poll_and_enqueue(enqueue_fn=enq3.append, max_total=5, session=sess_bad, state_path=str(tmp_path / "state.json"))
    assert st3["enqueued"] == 1 and len(st3["errors"]) == 1
    assert enq3 == ["https://job-boards.greenhouse.io/acme/jobs/9"]


def test_wrapper_uses_feeder_cached_jd(monkeypatch):
    import main

    url = "https://job-boards.greenhouse.io/acme/jobs/4242"
    long_jd = "We are hiring a backend engineer with Python and SQL. " * 10
    feed.cache_jd(url, long_jd)

    seen_jd = []
    monkeypatch.setattr(main, "_run_playwright_apply_impl", lambda u, jd="", prefer_paid_captcha=False: seen_jd.append(jd) or False)
    monkeypatch.setattr(main.retry_fallback, "needs_retry_enqueue", lambda u: True)
    enq = []
    monkeypatch.setattr(main.retry_fallback, "enqueue_retry", lambda u, **kw: enq.append((u, kw.get("job_description"))) or True)
    monkeypatch.setattr(main.retry_fallback, "clear_checkpoint", lambda u: True)
    monkeypatch.setattr(main.retry_fallback, "clear_retry", lambda u: True)
    monkeypatch.setenv("ATS_URL_RESOLVE", "0")

    main.run_playwright_apply(url)
    assert seen_jd == [long_jd]
    assert enq == [(url, long_jd)]


def test_main_feed_loop_pause_and_noop_guards(monkeypatch):
    import main

    # When playwright_active is True the loop must not call poll_and_enqueue
    monkeypatch.setattr(main, "playwright_active", True)
    monkeypatch.setenv("ATS_FEED_INITIAL_DELAY", "0")
    import ats_board_feed as _f
    called = []
    monkeypatch.setattr(_f, "poll_and_enqueue", lambda **kw: called.append(1))
    monkeypatch.setattr(main.time, "sleep", lambda s: (_ for _ in ()).throw(SystemExit(0)))
    with pytest.raises(SystemExit):
        main.ats_board_feed_loop()
    assert called == []
