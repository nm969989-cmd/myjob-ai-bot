"""Tests for the Turnstile mouse patch extension and canonical ATS URL resolver.

Runs offline for unit logic (fake sessions + mocked CDP/websocket). Includes a real
headless Chrome integration test (skipped cleanly if google-chrome is missing).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from types import SimpleNamespace

import pytest

import ats_url_resolver as resolver
import turnstile_patch


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolated_caches(tmp_path, monkeypatch):
    monkeypatch.setenv("ATS_RESOLVE_CACHE_FILE", str(tmp_path / "ats_cache.json"))
    monkeypatch.delenv("ATS_URL_RESOLVE", raising=False)
    monkeypatch.delenv("TURNSTILE_PATCHER_EXT", raising=False)
    monkeypatch.delenv("HEADLESS", raising=False)
    turnstile_patch.reset_cdp_unsupported_cache()
    with resolver._ASHBY_ORG_LOCK:
        resolver._ASHBY_ORG_JOBS.clear()
    yield
    with resolver._ASHBY_ORG_LOCK:
        resolver._ASHBY_ORG_JOBS.clear()


class FakeResponse:
    def __init__(self, status=200, body="", headers=None):
        self.status_code = status
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = headers or {}
        self.encoding = "utf-8"

    def iter_content(self, chunk_size=65536):
        yield self._body

    def close(self):
        pass


class FakeSession:
    """Maps exact URL or prefix -> FakeResponse or callable(url) -> FakeResponse."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for key, val in self.routes.items():
            if url == key or (key.endswith("*") and url.startswith(key[:-1])):
                r = val(url) if callable(val) else val
                if isinstance(r, Exception):
                    raise r
                return r
        return FakeResponse(404, "not found")


# ---------------------------------------------------------------------------
# Turnstile patch extension & loaders
# ---------------------------------------------------------------------------

def test_turnstile_manifest_and_files_valid():
    mpath = os.path.join(turnstile_patch.EXTENSION_DIR, "manifest.json")
    manifest = json.load(open(mpath, "r", encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    cs = manifest["content_scripts"][0]
    assert cs["world"] == "MAIN"
    assert cs["run_at"] == "document_start"
    assert cs["all_frames"] is True
    assert any("challenges.cloudflare.com" in m for m in cs["matches"])
    assert os.path.isfile(os.path.join(turnstile_patch.EXTENSION_DIR, "script.js"))
    lic = open(os.path.join(turnstile_patch.EXTENSION_DIR, "LICENSE"), encoding="utf-8").read()
    assert "Sophomoresty" in lic and "MIT" in lic


def test_turnstile_patch_env_flag(monkeypatch):
    assert turnstile_patch.is_enabled() is True
    monkeypatch.setenv("TURNSTILE_PATCHER_EXT", "0")
    assert turnstile_patch.is_enabled() is False
    monkeypatch.setenv("TURNSTILE_PATCHER_EXT", "1")
    assert turnstile_patch.is_enabled() is True


def test_load_for_playwright_context_sends_cdp_command():
    sent = []

    class FakeSession:
        def send(self, method, params):
            sent.append((method, params))
            return {"id": "abc123"}

        def detach(self):
            sent.append(("detach", None))

    browser = SimpleNamespace(new_browser_cdp_session=lambda: FakeSession())
    ctx = SimpleNamespace(browser=browser)
    assert turnstile_patch.load_for_playwright_context(ctx) is True
    assert sent[0][0] == "Extensions.loadUnpacked"
    assert sent[0][1]["path"] == turnstile_patch.EXTENSION_DIR
    assert sent[-1][0] == "detach"


def test_load_for_playwright_context_handles_failure():
    class BoomBrowser:
        def new_browser_cdp_session(self):
            raise RuntimeError("cdp unavailable")

    ctx = SimpleNamespace(browser=BoomBrowser())
    assert turnstile_patch.load_for_playwright_context(ctx) is False


def test_ensure_extension_capable_launch_selects_full_chromium_when_headless():
    kwargs = {"headless": True, "args": ["--no-sandbox"]}
    assert turnstile_patch.ensure_extension_capable_launch(kwargs, headless=True) is kwargs
    assert kwargs["channel"] == "chromium"

    # Explicit channel / executable_path are operator decisions — never overwritten.
    explicit = {"headless": True, "channel": "chrome"}
    assert turnstile_patch.ensure_extension_capable_launch(explicit, headless=True)["channel"] == "chrome"
    custom = {"headless": True, "executable_path": "/opt/chrome/chrome"}
    assert "channel" not in turnstile_patch.ensure_extension_capable_launch(custom, headless=True)

    # Headful already uses full Chromium; disabled patcher leaves kwargs untouched.
    headful = {"headless": False}
    assert "channel" not in turnstile_patch.ensure_extension_capable_launch(headful, headless=False)
    os.environ["TURNSTILE_PATCHER_EXT"] = "0"
    disabled = {"headless": True}
    assert "channel" not in turnstile_patch.ensure_extension_capable_launch(disabled, headless=True)


def test_unsupported_extensions_cdp_logs_once(capsys):
    calls = []

    class HeadlessShellBrowser:
        def new_browser_cdp_session(self):
            calls.append(1)

            class Sess:
                def send(self, method, params):
                    raise RuntimeError(
                        "CDPSession.send: Protocol error (Extensions.loadUnpacked): "
                        "'Extensions.loadUnpacked' wasn't found"
                    )

                def detach(self):
                    pass

            return Sess()

    ctx = SimpleNamespace(browser=HeadlessShellBrowser())
    assert turnstile_patch.load_for_playwright_context(ctx) is False
    first = capsys.readouterr().out
    assert "channel='chromium'" in first
    assert turnstile_patch.load_for_playwright_context(ctx) is False
    assert capsys.readouterr().out == ""
    # Hint is printed once, but capability is per-browser: a later full-Chromium
    # launch in the same process must still attempt to load the extension.
    assert len(calls) == 2

    class FullChromiumBrowser:
        def new_browser_cdp_session(self):
            class Sess:
                def send(self, method, params):
                    return {"id": "ext-ok"}

                def detach(self):
                    pass

            return Sess()

    assert turnstile_patch.load_for_playwright_context(
        SimpleNamespace(browser=FullChromiumBrowser())) is True


def test_load_for_botasaurus_uses_browser_websocket(monkeypatch):
    ws_calls = {}

    class FakeWS:
        def __init__(self):
            self.sent = None
            self.closed = False

        def send(self, payload):
            self.sent = json.loads(payload)

        def recv(self):
            return json.dumps({"id": 1, "result": {"id": "extid123"}})

        def close(self):
            self.closed = True

    fake_ws = FakeWS()

    def fake_create(url, **kwargs):
        ws_calls["url"] = url
        ws_calls["kwargs"] = kwargs
        return fake_ws

    import requests as _requests
    import websocket as _websocket

    monkeypatch.setattr(_websocket, "create_connection", fake_create)
    monkeypatch.setattr(
        _requests,
        "get",
        lambda u, timeout=4: SimpleNamespace(json=lambda: {"webSocketDebuggerUrl": "ws://127.0.0.1:9999/devtools/browser/xyz"}),
    )

    driver = SimpleNamespace(config=SimpleNamespace(port=9999))
    assert turnstile_patch.load_for_botasaurus(driver) is True
    assert ws_calls["url"] == "ws://127.0.0.1:9999/devtools/browser/xyz"
    assert ws_calls["kwargs"]["suppress_origin"] is True
    assert fake_ws.sent["method"] == "Extensions.loadUnpacked"
    assert fake_ws.sent["params"]["path"] == turnstile_patch.EXTENSION_DIR
    assert fake_ws.closed is True


def test_turnstile_script_patches_main_world_in_real_chrome():
    chrome = shutil.which("google-chrome")
    if not chrome:
        pytest.skip("google-chrome not installed")
    from patchright.sync_api import sync_playwright

    # Inline MAIN-world script writes screenX/screenY into a DOM attribute so it can
    # be read from any world (Patchright's evaluate runs in an isolated world).
    probe_html = """<html><body><script>
    const e = new MouseEvent('mousemove', {clientX: 10, clientY: 20, screenX: 999, screenY: 999});
    document.documentElement.setAttribute('data-probe', JSON.stringify([e.clientX, e.screenX, e.screenX, e.screenY, e.screenY]));
    </script></body></html>"""
    parent_html = '<html><body><iframe src="https://challenges.cloudflare.com/frame" width="300" height="150"></iframe></body></html>'

    udd = tempfile.mkdtemp(prefix="pytest_ts_patch_")
    try:
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(udd, headless=True, executable_path=chrome)
            try:
                assert turnstile_patch.load_for_playwright_context(ctx) is True
                ctx.route("https://challenges.cloudflare.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body=probe_html))
                ctx.route("https://example.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body=parent_html))

                # 1) Top-level CF host patched
                pg = ctx.new_page()
                pg.goto("https://challenges.cloudflare.com/top")
                pg.wait_for_timeout(300)
                vals = json.loads(pg.get_attribute("html", "data-probe"))
                assert vals[0] == 10 and vals[3] > 0
                assert vals[1] != 999 and vals[3] != 999  # patched instead of raw init value
                assert vals[1] == vals[2] and vals[3] == vals[4]  # stable on repeated reads

                # 2) Cross-origin OOPIF inside non-CF parent is patched
                pg2 = ctx.new_page()
                pg2.goto("https://example.com/outer")
                pg2.wait_for_timeout(500)
                child = next(f for f in pg2.frames if "challenges.cloudflare.com" in f.url)
                child_vals = json.loads(child.get_attribute("html", "data-probe"))
                assert child_vals[1] != 999 and child_vals[1] == child_vals[2]

                # 3) Non-matching parent origin is NOT patched (screenX respects init=999)
                pg3 = ctx.new_page()
                pg3.goto("https://example.com/plain")
                # route for /plain returns parent_html; intercept a clean probe URL
                ctx.unroute("https://example.com/**")
                ctx.route("https://example.com/plain", lambda r: r.fulfill(status=200, content_type="text/html", body=probe_html))
                pg3.goto("https://example.com/plain")
                pg3.wait_for_timeout(200)
                plain_vals = json.loads(pg3.get_attribute("html", "data-probe"))
                assert plain_vals == [10, 999, 999, 999, 999]
            finally:
                ctx.close()
    finally:
        shutil.rmtree(udd, ignore_errors=True)


# ---------------------------------------------------------------------------
# Canonical ATS URL resolver
# ---------------------------------------------------------------------------

def test_canonical_urls_pass_through_with_zero_network():
    sess = FakeSession()
    for u in [
        "https://job-boards.greenhouse.io/acme/jobs/12345",
        "https://boards.greenhouse.io/acme/jobs/12345#app",
        "https://jobs.lever.co/acme/7c5d03b5-ce74-45b7-b38d-c46adce58047",
        "https://jobs.ashbyhq.com/linear/d3bc1ced-3ce4-4086-a050-555055dbb1ff",
    ]:
        assert resolver.resolve_ats_url(u, session=sess) == u
    assert sess.calls == []


def test_disabled_env_flag_returns_original(monkeypatch):
    monkeypatch.setenv("ATS_URL_RESOLVE", "0")
    sess = FakeSession()
    u = "https://careers.example.com/job/123"
    assert resolver.resolve_ats_url(u, session=sess) == u
    assert sess.calls == []


def test_single_greenhouse_link_resolved_and_validated(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    page_url = "https://careers.example.com/openings/senior-eng"
    html = '<html><a href="https://boards.greenhouse.io/acme/jobs/8805655002">Apply on Greenhouse</a></html>'
    api_url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/8805655002"
    sess = FakeSession({
        page_url: FakeResponse(200, html),
        api_url: FakeResponse(200, '{"id": 8805655002, "title": "Senior Eng"}'),
    })

    info = resolver.resolve_ats_url_info(page_url, session=sess)
    assert info["changed"] is True
    assert info["url"] == "https://job-boards.greenhouse.io/acme/jobs/8805655002"
    assert info["ats"] == "greenhouse"

    # Second call should be served from disk cache (no new HTTP calls)
    n_calls = len(sess.calls)
    assert resolver.resolve_ats_url(page_url, session=sess) == info["url"]
    assert len(sess.calls) == n_calls


def test_multiple_job_links_never_guessed(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    page_url = "https://careers.example.com/all-jobs"
    html = (
        '<a href="https://boards.greenhouse.io/acme/jobs/111">Job A</a>'
        '<a href="https://boards.greenhouse.io/acme/jobs/222">Job B</a>'
    )
    sess = FakeSession({page_url: FakeResponse(200, html)})
    out = resolver.resolve_ats_url(page_url, session=sess)
    assert out == page_url
    # Only page fetch, no candidate validation attempted for ambiguous listing
    assert len(sess.calls) == 1


def test_duplicate_links_to_same_job_still_resolve(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    page_url = "https://careers.example.com/one-job"
    html = (
        '<a href="https://boards.greenhouse.io/acme/jobs/333">Apply</a>'
        '<iframe src="https://boards.greenhouse.io/embed/job_app?for=acme&token=333"></iframe>'
    )
    api_url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/333"
    sess = FakeSession({
        page_url: FakeResponse(200, html),
        api_url: FakeResponse(200, '{"id": 333}'),
    })
    assert resolver.resolve_ats_url(page_url, session=sess) == "https://job-boards.greenhouse.io/acme/jobs/333"


def test_embed_job_app_normalized(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    u = "https://boards.greenhouse.io/embed/job_app?for=acme&token=445566"
    sess = FakeSession({
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs/445566": FakeResponse(200, '{"id": 445566}'),
    })
    assert resolver.resolve_ats_url(u, session=sess) == "https://job-boards.greenhouse.io/acme/jobs/445566"


def test_grnh_shortlink_redirect_to_canonical(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    sess = FakeSession({
        "https://grnh.se/abc123": FakeResponse(302, "", headers={"Location": "https://job-boards.greenhouse.io/acme/jobs/777"}),
        "https://job-boards.greenhouse.io/acme/jobs/777": FakeResponse(200, "<html>job</html>"),
    })
    out = resolver.resolve_ats_url("https://grnh.se/abc123", session=sess)
    assert out == "https://job-boards.greenhouse.io/acme/jobs/777"


def test_company_page_gh_jid_with_board_slug(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    page_url = "https://databricks.example.com/careers/job?gh_jid=8805655002"
    html = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=databricks"></script>'
    api_url = "https://boards-api.greenhouse.io/v1/boards/databricks/jobs/8805655002"
    sess = FakeSession({
        page_url: FakeResponse(200, html),
        api_url: FakeResponse(200, '{"id": 8805655002}'),
    })
    assert resolver.resolve_ats_url(page_url, session=sess) == "https://job-boards.greenhouse.io/databricks/jobs/8805655002"


def test_validation_404_falls_back_to_original(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    page_url = "https://careers.example.com/bad"
    html = '<a href="https://boards.greenhouse.io/unknownboard/jobs/999">Apply</a>'
    sess = FakeSession({page_url: FakeResponse(200, html)})  # API returns 404 by default
    assert resolver.resolve_ats_url(page_url, session=sess) == page_url


def test_lever_and_ashby_candidates(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    lid = "7c5d03b5-ce74-45b7-b38d-c46adce58047"
    l_page = "https://careers.example.com/lever-job"
    l_sess = FakeSession({
        l_page: FakeResponse(200, f'<a href="https://jobs.lever.co/binance/{lid}">Lever</a>'),
        f"https://api.lever.co/v0/postings/binance/{lid}": FakeResponse(200, json.dumps({"id": lid})),
    })
    assert resolver.resolve_ats_url(l_page, session=l_sess) == f"https://jobs.lever.co/binance/{lid}"

    aid = "d3bc1ced-3ce4-4086-a050-555055dbb1ff"
    a_page = "https://careers.example.com/ashby-job"
    board_url = "https://api.ashbyhq.com/posting-api/job-board/linear"
    a_sess = FakeSession({
        a_page: FakeResponse(200, f'<a href="https://jobs.ashbyhq.com/linear/{aid}">Ashby</a>'),
        board_url: FakeResponse(200, json.dumps({
            "jobs": [{"id": aid, "jobUrl": f"https://jobs.ashbyhq.com/linear/{aid}", "title": "Eng"}]
        })),
    })
    assert resolver.resolve_ats_url(a_page, session=a_sess) == f"https://jobs.ashbyhq.com/linear/{aid}"


def test_404_page_not_resolved_or_cached_negatively(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    page_url = "https://careers.example.com/gone"
    sess = FakeSession({page_url: FakeResponse(404, "not found")})
    info = resolver.resolve_ats_url_info(page_url, session=sess)
    assert info["url"] == page_url and info["changed"] is False
    assert info["reason"] == "not_found"


def test_ssrf_blocks_private_metadata_and_non_http():
    assert resolver.is_safe_public_url("http://127.0.0.1:8080/admin") is False
    assert resolver.is_safe_public_url("http://169.254.169.254/latest/meta-data/") is False
    assert resolver.is_safe_public_url("http://[::1]/") is False
    assert resolver.is_safe_public_url("file:///etc/passwd") is False
    assert resolver.is_safe_public_url("http://example.com:2222/ssh") is False


def test_ssrf_redirect_to_loopback_aborts_and_falls_back(monkeypatch):
    # First hop resolves public, redirect Location is 127.0.0.1 (real SSRF check).
    monkeypatch.setattr(
        resolver,
        "is_safe_public_url",
        lambda url, resolver=None: "127.0.0.1" not in url,
    )
    orig_url = "https://public.example.com/job"
    sess = FakeSession({
        orig_url: FakeResponse(302, "", headers={"Location": "http://127.0.0.1:8000/secret"}),
    })
    out = resolver.resolve_ats_url(orig_url, session=sess)
    assert out == orig_url
    # Only first hop requested; loopback never contacted
    assert len(sess.calls) == 1


# ---------------------------------------------------------------------------
# main.py run_playwright_apply wrapper integration
# ---------------------------------------------------------------------------

def test_main_wrapper_uses_resolved_url_but_keeps_retry_key_on_original(monkeypatch):
    import main

    orig = "https://careers.aggregator.example/jobs/123"
    canon = "https://job-boards.greenhouse.io/acme/jobs/456"

    monkeypatch.setattr("ats_url_resolver.resolve_ats_url", lambda u: canon if u == orig else u)
    impl_calls = []
    monkeypatch.setattr(main, "_run_playwright_apply_impl", lambda u, jd="", prefer_paid_captcha=False: impl_calls.append(u) or True)
    cleared = []
    monkeypatch.setattr(main.retry_fallback, "clear_retry", lambda u: cleared.append(u) or True)
    monkeypatch.setattr(main.retry_fallback, "clear_checkpoint", lambda u: True)

    ok = main.run_playwright_apply(orig, "job description")
    assert ok is True
    assert impl_calls == [canon]
    assert orig in cleared  # queue key cleared on original job URL too


def test_main_wrapper_enqueues_original_url_on_failure(monkeypatch):
    import main

    orig = "https://careers.aggregator.example/jobs/789"
    canon = "https://job-boards.greenhouse.io/acme/jobs/789"

    monkeypatch.setattr("ats_url_resolver.resolve_ats_url", lambda u: canon if u == orig else u)
    monkeypatch.setattr(main, "_run_playwright_apply_impl", lambda u, jd="", prefer_paid_captcha=False: False)
    monkeypatch.setattr(main.retry_fallback, "needs_retry_enqueue", lambda u: True)
    enqueued = []
    monkeypatch.setattr(main.retry_fallback, "enqueue_retry", lambda u, **kw: enqueued.append(u) or True)
    monkeypatch.setattr(main.retry_fallback, "clear_checkpoint", lambda u: True)
    monkeypatch.setattr(main.retry_fallback, "clear_retry", lambda u: True)

    ok = main.run_playwright_apply(orig, "full job description text here")
    assert ok is False
    assert enqueued == [orig]


def test_main_wrapper_survives_resolver_exception(monkeypatch):
    import main

    def boom(u):
        raise RuntimeError("resolver exploded")

    monkeypatch.setattr("ats_url_resolver.resolve_ats_url", boom)
    seen = []
    monkeypatch.setattr(main, "_run_playwright_apply_impl", lambda u, jd="", prefer_paid_captcha=False: seen.append(u) or True)
    monkeypatch.setattr(main.retry_fallback, "clear_retry", lambda u: True)
    monkeypatch.setattr(main.retry_fallback, "clear_checkpoint", lambda u: True)

    assert main.run_playwright_apply("https://jobs.lever.co/acme/12345678-1234-1234-1234-123456789012") is True
    assert seen == ["https://jobs.lever.co/acme/12345678-1234-1234-1234-123456789012"]


def test_resolve_from_html_single_and_multi(monkeypatch):
    monkeypatch.setattr(resolver, "is_safe_public_url", lambda url, resolver=None: True)
    page_url = "https://careers.example.com/spa-job"
    html_one = '<a href="https://jobs.lever.co/acme/7c5d03b5-ce74-45b7-b38d-c46adce58047">Apply</a>'
    lid = "7c5d03b5-ce74-45b7-b38d-c46adce58047"
    sess = FakeSession({
        f"https://api.lever.co/v0/postings/acme/{lid}": FakeResponse(200, json.dumps({"id": lid})),
    })
    info = resolver.resolve_from_html(html_one, page_url, session=sess)
    assert info["changed"] is True
    assert info["url"] == f"https://jobs.lever.co/acme/{lid}"

    # Ambiguous multi-link page must never rewrite
    html_multi = html_one + '<a href="https://jobs.lever.co/acme/11111111-2222-3333-4444-555555555555">Other job</a>'
    info2 = resolver.resolve_from_html(html_multi, page_url + "?p=2", session=sess)
    assert info2["changed"] is False and info2["url"] == page_url + "?p=2"


def test_is_canonical_ats_url_helper():
    assert resolver.is_canonical_ats_url("https://job-boards.greenhouse.io/acme/jobs/123") is True
    assert resolver.is_canonical_ats_url("https://jobs.lever.co/acme/7c5d03b5-ce74-45b7-b38d-c46adce58047") is True
    assert resolver.is_canonical_ats_url("https://careers.example.com/job/1") is False
