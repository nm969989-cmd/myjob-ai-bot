# -*- coding: utf-8 -*-
"""Offline tests for Botasaurus integration (no browser or network required)."""

import unittest
from unittest.mock import MagicMock, patch

import botasaurus_applier as ba


class CookieBridgeTests(unittest.TestCase):
    def test_cookies_for_playwright_maps_cdp_fields(self):
        raw = [
            {
                "name": "cf_clearance",
                "value": "token123",
                "domain": ".example.com",
                "path": "/",
                "expires": 1900000000.5,
                "httpOnly": True,
                "secure": True,
                "sameSite": "no_restriction",
            },
            {
                "name": "session",
                "value": "abc",
                "domain": "example.com",
                "session": True,
                "sameSite": "strict",
            },
        ]
        out = ba.cookies_for_playwright(raw, fallback_url="https://example.com/jobs/1")
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["name"], "cf_clearance")
        self.assertEqual(out[0]["sameSite"], "None")
        self.assertEqual(out[0]["expires"], 1900000000.5)
        self.assertTrue(out[0]["httpOnly"])
        # Session cookie must not carry an expires field
        self.assertNotIn("expires", out[1])
        self.assertEqual(out[1]["sameSite"], "Strict")

    def test_cookies_for_playwright_skips_invalid_and_uses_url_fallback(self):
        raw = [
            {"value": "missing_name"},
            {"name": "nodomain", "value": "v1"},
        ]
        out = ba.cookies_for_playwright(raw, fallback_url="https://careers.example.com/apply")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["url"], "https://careers.example.com/apply")
        self.assertEqual(out[0]["path"], "/")


class BridgeRescueTests(unittest.TestCase):
    @patch.object(ba, "BOTASAURUS_AVAILABLE", False)
    def test_bridge_disabled_gracefully_when_botasaurus_missing(self):
        with patch.dict("os.environ", {"CF_ENGINE_ORDER": "botasaurus"}):
            res = ba.bypass_cloudflare_for_playwright("https://example.com")
        self.assertFalse(res["success"])
        self.assertIn("message", res)

    def test_bridge_respects_env_opt_out(self):
        with patch.dict("os.environ", {"BOTASAURUS_CF_BYPASS": "0", "CF_ENGINE_ORDER": "botasaurus"}):
            res = ba.bypass_cloudflare_for_playwright("https://example.com")
        self.assertFalse(res["success"])
        self.assertIn("message", res)

    @patch.object(ba, "_bypass_with_patchright")
    @patch.object(ba, "_bypass_with_botasaurus")
    def test_chain_falls_back_to_patchright_when_botasaurus_fails(self, mock_bota, mock_pr):
        mock_bota.return_value = {"success": False, "message": "botasaurus failed"}
        mock_pr.return_value = {
            "success": True, "bypassed": True, "was_challenged": True,
            "cloudflare_blocked": False,
            "cookies": [{"name": "cf_clearance", "value": "pr_tok", "url": "https://example.com"}],
            "user_agent": "PatchrightUA/1.0", "final_url": "https://example.com/jobs/1",
            "message": "Cloudflare cleared via Patchright",
        }
        with patch.object(ba, "PATCHRIGHT_AVAILABLE", True):
            with patch.dict("os.environ", {
                "BOTASAURUS_CF_BYPASS": "1", "PATCHRIGHT_CF_BYPASS": "1",
                "CF_ENGINE_ORDER": "botasaurus,patchright",
            }):
                res = ba.bypass_cloudflare_for_playwright("https://example.com/jobs/1")
        self.assertTrue(res["success"])
        self.assertEqual(res["engine"], "patchright")
        self.assertEqual(res["cookies"][0]["value"], "pr_tok")
        mock_bota.assert_called_once()
        mock_pr.assert_called_once()

    @patch.object(ba, "_bypass_with_patchright")
    @patch.object(ba, "_bypass_with_botasaurus")
    def test_chain_skips_fallback_when_botasaurus_succeeds(self, mock_bota, mock_pr):
        mock_bota.return_value = {
            "success": True, "bypassed": True, "was_challenged": True,
            "cloudflare_blocked": False, "cookies": [], "user_agent": "BotUA",
            "final_url": "https://example.com", "message": "Cloudflare cleared via Botasaurus",
        }
        with patch.dict("os.environ", {
            "BOTASAURUS_CF_BYPASS": "1", "CF_ENGINE_ORDER": "botasaurus,patchright,camoucat",
        }):
            res = ba.bypass_cloudflare_for_playwright("https://example.com")
        self.assertTrue(res["success"])
        self.assertEqual(res["engine"], "botasaurus")
        mock_pr.assert_not_called()

    @patch.object(ba, "create_botasaurus_driver")
    @patch.object(ba, "open_with_cloudflare_bypass")
    def test_bridge_closes_driver_and_returns_cookies_and_ua(self, mock_open, mock_create):
        fake_driver = MagicMock()
        fake_driver.user_agent = "TestUA/1.0"
        fake_driver.get_cookies.return_value = [
            {"name": "cf_clearance", "value": "xyz", "domain": ".example.com", "path": "/"},
            {"name": "unrelated", "value": "other", "domain": ".other.com", "path": "/"},
        ]
        mock_create.return_value = fake_driver
        mock_open.return_value = {
            "ok": True, "bypassed": True, "was_challenged": True,
            "cloudflare_blocked": False, "final_url": "https://example.com/jobs/1",
        }
        with patch.dict("os.environ", {"BOTASAURUS_CF_BYPASS": "1"}):
            with patch.object(ba, "BOTASAURUS_AVAILABLE", True):
                res = ba.bypass_cloudflare_for_playwright("https://example.com/jobs/1")

        self.assertTrue(res["success"])
        self.assertTrue(res["bypassed"])
        self.assertEqual(res["user_agent"], "TestUA/1.0")
        # Only target-domain cookies are bridged, not unrelated sites' cookies
        self.assertEqual([c["name"] for c in res["cookies"]], ["cf_clearance"])
        fake_driver.close.assert_called_once()

    @patch.object(ba, "create_botasaurus_driver")
    @patch.object(ba, "open_with_cloudflare_bypass")
    def test_bridge_retries_with_fresh_profile_on_failure(self, mock_open, mock_create):
        d1, d2 = MagicMock(), MagicMock()
        d1.user_agent = d2.user_agent = "TestUA/1.0"
        d1.get_cookies.return_value = []
        d2.get_cookies.return_value = [{"name": "cf_clearance", "value": "v", "domain": ".example.com"}]
        mock_create.side_effect = [d1, d2]
        mock_open.side_effect = [
            {"ok": False, "bypassed": False, "was_challenged": True, "cloudflare_blocked": True, "final_url": "https://example.com"},
            {"ok": True, "bypassed": True, "was_challenged": True, "cloudflare_blocked": False, "final_url": "https://example.com"},
        ]
        with patch.object(ba, "BOTASAURUS_AVAILABLE", True):
            with patch.dict("os.environ", {"BOTASAURUS_CF_BYPASS": "1", "BOTASAURUS_MAX_ATTEMPTS": "2"}):
                res = ba.bypass_cloudflare_for_playwright("https://example.com")

        self.assertTrue(res["success"])
        self.assertEqual(res["attempt"], 2)
        d1.close.assert_called_once()
        d2.close.assert_called_once()


class CloudflareOpenTests(unittest.TestCase):
    def test_open_with_cloudflare_bypass_retries_solver_until_cleared(self):
        driver = MagicMock()
        # First two checks after navigation report CF, then solver clears it.
        cf_states = [True, True, True, False, False]

        def cf_check(_d):
            return cf_states.pop(0) if cf_states else False

        with patch.object(ba, "is_cloudflare_blocked", side_effect=cf_check):
            with patch("time.sleep", return_value=None):
                res = ba.open_with_cloudflare_bypass(driver, "https://example.com", timeout=15)

        self.assertTrue(res["ok"])
        self.assertTrue(res["bypassed"])
        self.assertFalse(res["cloudflare_blocked"])
        self.assertTrue(driver.detect_and_bypass_cloudflare.called)


class ProxyRotationTests(unittest.TestCase):
    def test_normalize_and_parse_multiple_env_proxies(self):
        import proxy_rotator as pr
        with patch.dict("os.environ", {
            "BOTASAURUS_PROXY": "user:pass@1.2.3.4:8080, socks5://5.6.7.8:1080 http://9.9.9.9:3128",
            "PLAYWRIGHT_PROXY": "",
        }, clear=False):
            got = pr.get_configured_proxies()
        self.assertIn("http://user:pass@1.2.3.4:8080", got)
        self.assertIn("socks5://5.6.7.8:1080", got)
        self.assertIn("http://9.9.9.9:3128", got)

    def test_rotator_skips_failed_proxies_for_host(self):
        from proxy_rotator import ProxyRotator
        r = ProxyRotator(["http://a:1", "http://b:2"])
        self.assertEqual(r.next_candidates("https://x.com/job"), [None, "http://a:1", "http://b:2"])
        r.mark_failed("https://x.com/job", None)
        r.mark_failed("https://x.com/job", "http://a:1")
        self.assertEqual(r.next_candidates("https://x.com/job"), ["http://b:2"])

    def test_is_akamai_denied_detection(self):
        drv = MagicMock()
        drv.title = "Access Denied"
        drv.run_js.return_value = "Access Denied You don't have permission... Reference #18.abc errors.edgesuite.net"
        self.assertTrue(ba.is_akamai_denied(drv))

        drv2 = MagicMock()
        drv2.title = "Just a moment..."
        drv2.run_js.return_value = "Verify you are human. Cloudflare security verification."
        self.assertFalse(ba.is_akamai_denied(drv2))

    @patch.object(ba, "_bypass_with_patchright")
    @patch.object(ba, "_bypass_with_botasaurus")
    def test_akamai_ip_block_rotates_proxy_without_retrying_same_ip(self, mock_bota, mock_pr):
        def bota_side_effect(job_url, timeout=None, headless=None, proxy=None):
            if proxy is None:
                return {"success": False, "waf_block": "akamai", "message": "akamai deny"}
            return {
                "success": True, "bypassed": True, "was_challenged": True,
                "cloudflare_blocked": False, "waf_block": None, "cookies": [],
                "user_agent": "UA", "final_url": job_url, "message": "ok",
            }

        mock_bota.side_effect = bota_side_effect
        with patch.dict("os.environ", {
            "BOTASAURUS_PROXY": "http://proxyA:8001,http://proxyB:8002",
            "CF_ENGINE_ORDER": "botasaurus,patchright",
            "BOTASAURUS_CF_BYPASS": "1",
            "PROXY_TRY_DIRECT_FIRST": "1",
        }):
            res = ba.bypass_cloudflare_for_playwright("https://foundit.example/job")

        self.assertTrue(res["success"])
        # Direct failed on Akamai; first proxy (proxyA) should NOT be re-tried after its Akamai deny?
        # Candidates order: None, proxyA, proxyB — direct None failed so next is proxyA.
        # Verify it stopped engine chain immediately on Akamai (patchright never called on Akamai proxy).
        self.assertEqual(mock_pr.call_count, 0)
        called_proxies = [c.kwargs.get("proxy") for c in mock_bota.call_args_list]
        self.assertEqual(called_proxies[0], None)  # direct failed fast
        self.assertIn("http://proxyA:8001", called_proxies)
    def test_split_proxy_keeps_credentials_out_of_server_arg(self):
        from proxy_rotator import split_proxy_for_browser
        server, pw = split_proxy_for_browser("http://u:p%40ss@host.example:9000")
        self.assertEqual(server, "http://host.example:9000")
        self.assertEqual(pw["username"], "u")
        self.assertEqual(pw["password"], "p@ss")
        self.assertEqual(pw["server"], "http://host.example:9000")


class ProxyUrlAndRelayFixTests(unittest.TestCase):
    def test_normalize_rejects_bad_scheme_and_port(self):
        import proxy_rotator as pr
        self.assertIsNone(pr.normalize_proxy_url("ftp://1.2.3.4:21"))
        self.assertIsNone(pr.normalize_proxy_url("http://1.2.3.4:99999"))
        self.assertIsNone(pr.normalize_proxy_url("http://:8080"))
        self.assertEqual(pr.normalize_proxy_url("socks5h://u:p@h.example:1080"), "socks5h://u:p@h.example:1080")

    def test_split_proxy_ipv6_socks5h_and_rejects_proxy_list(self):
        from proxy_rotator import split_proxy_for_browser
        server, pw = split_proxy_for_browser("http://u:p@[2001:db8::1]:8080")
        self.assertEqual(server, "http://[2001:db8::1]:8080")
        self.assertEqual(pw["server"], "http://[2001:db8::1]:8080")
        server2, pw2 = split_proxy_for_browser("socks5h://9.9.9.9:1080")
        self.assertEqual(server2, "socks5://9.9.9.9:1080")
        self.assertEqual(pw2, {"server": "socks5://9.9.9.9:1080"})
        # Comma-separated lists must never be treated as a single hostname.
        with self.assertRaises(ValueError):
            split_proxy_for_browser("http://1.2.3.4:8080,http://5.6.7.8:8080")

    def test_playwright_candidates_prefer_playwright_proxy_list(self):
        import proxy_rotator as pr
        with patch.dict("os.environ", {
            "PLAYWRIGHT_PROXY": "http://p1:8001,http://p2:8002",
            "BOTASAURUS_PROXY": "http://b1:9001",
            "PROXY_LIST_FILE": "",
        }, clear=False):
            got = pr.get_playwright_proxy_candidates()
        self.assertEqual(got[:2], ["http://p1:8001", "http://p2:8002"])
        self.assertIn("http://b1:9001", got)

    def test_local_relay_http_upstream_auth_and_split_post_body(self):
        """HTTP POST body sent in a second TCP packet must be fully forwarded."""
        import socket
        import threading
        import time as _time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from proxy_rotator import LocalProxyRelay

        seen = {}

        class UpHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                seen["auth"] = self.headers.get("Proxy-Authorization")
                seen["body"] = body
                out = f"posted:{len(body)}".encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), UpHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        up = f"http://user:pw@127.0.0.1:{srv.server_address[1]}"
        relay = LocalProxyRelay(up)
        relay.start()
        try:
            body = b"field=" + b"x" * 4000
            s = socket.create_connection(("127.0.0.1", relay.local_port), timeout=5)
            s.settimeout(5)
            s.sendall(
                b"POST http://origin.test/form HTTP/1.1\r\nHost: origin.test\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n"
            )
            _time.sleep(0.2)  # force body into a separate TCP segment
            s.sendall(body)
            chunks = []
            while True:
                d = s.recv(65536)
                if not d:
                    break
                chunks.append(d)
            s.close()
            resp = b"".join(chunks)
            self.assertIn(f"posted:{len(body)}".encode(), resp)
            self.assertEqual(seen.get("body"), body)
            self.assertTrue((seen.get("auth") or "").startswith("Basic "))
        finally:
            relay.stop()
            srv.shutdown()

    def test_local_relay_socks5_auth_connect_and_plain_http(self):
        """Authenticated SOCKS5 upstream works for both CONNECT and plain HTTP."""
        import socket
        import struct
        import threading
        from proxy_rotator import LocalProxyRelay

        def recv_exact(c, n):
            b = b""
            while len(b) < n:
                d = c.recv(n - len(b))
                if not d:
                    break
                b += d
            return b

        state = {"targets": [], "last_req": b""}

        class Socks5:
            def __init__(self):
                self.sock = socket.socket()
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.sock.bind(("127.0.0.1", 0))
                self.sock.listen(5)
                self.port = self.sock.getsockname()[1]
                self._stop = False
                threading.Thread(target=self._loop, daemon=True).start()

            def _loop(self):
                while not self._stop:
                    try:
                        conn, _ = self.sock.accept()
                    except OSError:
                        break
                    threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

            def _handle(self, conn):
                try:
                    ver, n = recv_exact(conn, 2)
                    methods = recv_exact(conn, n)
                    if 2 not in methods:
                        conn.sendall(b"\x05\xff")
                        return
                    conn.sendall(b"\x05\x02")
                    _v, ulen = recv_exact(conn, 2)
                    uname = recv_exact(conn, ulen).decode()
                    plen = recv_exact(conn, 1)[0]
                    pwd = recv_exact(conn, plen).decode()
                    if (uname, pwd) != ("u", "p"):
                        conn.sendall(b"\x01\x01")
                        return
                    conn.sendall(b"\x01\x00")
                    head = recv_exact(conn, 4)
                    atyp = head[3]
                    if atyp == 3:
                        ln = recv_exact(conn, 1)[0]
                        host = recv_exact(conn, ln).decode()
                    elif atyp == 1:
                        host = socket.inet_ntoa(recv_exact(conn, 4))
                    else:
                        host = "::1"
                        recv_exact(conn, 16)
                    port = struct.unpack("!H", recv_exact(conn, 2))[0]
                    state["targets"].append((host, port))
                    conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                    if host == "echo.test":
                        while True:
                            d = conn.recv(4096)
                            if not d:
                                break
                            conn.sendall(b"ECHO:" + d)
                    else:
                        state["last_req"] = conn.recv(8192)
                        out = b"<html>origin-ok</html>"
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(out)).encode()
                            + b"\r\nConnection: close\r\n\r\n" + out
                        )
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            def stop(self):
                self._stop = True
                try:
                    self.sock.close()
                except Exception:
                    pass

        socks = Socks5()
        relay = LocalProxyRelay(f"socks5://u:p@127.0.0.1:{socks.port}")
        relay.start()
        try:
            # 1) HTTPS-style CONNECT tunnel
            s = socket.create_connection(("127.0.0.1", relay.local_port), timeout=5)
            s.settimeout(5)
            s.sendall(b"CONNECT echo.test:443 HTTP/1.1\r\nHost: echo.test:443\r\n\r\n")
            head = s.recv(4096)
            self.assertIn(b"200 Connection established", head)
            s.sendall(b"PING")
            self.assertEqual(s.recv(4096), b"ECHO:PING")
            s.close()
            # 2) Plain HTTP -> converted to origin-form, no Proxy-Authorization leak
            s = socket.create_connection(("127.0.0.1", relay.local_port), timeout=5)
            s.settimeout(5)
            s.sendall(
                b"GET http://origin.test:8080/a/b?x=1 HTTP/1.1\r\nHost: origin.test:8080\r\n"
                b"Proxy-Authorization: Basic leakme\r\n\r\n"
            )
            resp = b""
            while True:
                d = s.recv(65536)
                if not d:
                    break
                resp += d
            s.close()
            self.assertIn(b"origin-ok", resp)
            self.assertIn(("origin.test", 8080), state["targets"])
            req_l = state["last_req"].lower()
            self.assertTrue(state["last_req"].startswith(b"GET /a/b?x=1 HTTP/1.1"))
            self.assertNotIn(b"proxy-authorization", req_l)
        finally:
            relay.stop()
            socks.stop()


class BotasaurusBugFixTests(unittest.TestCase):
    def test_cookies_for_playwright_fixes_samesite_none_and_expired(self):
        raw = [
            {"name": "none_insecure", "value": "v", "domain": ".example.com", "sameSite": "none", "secure": False},
            {"name": "expired", "value": "v", "domain": ".example.com", "expires": 1000},
            {"name": "bad_exp", "value": "v", "domain": ".example.com", "expires": "garbage"},
            {"name": "neg_exp", "value": "v", "domain": ".example.com", "expires": -1},
        ]
        out = ba.cookies_for_playwright(raw)
        names = [c["name"] for c in out]
        self.assertIn("none_insecure", names)
        self.assertNotIn("expired", names)
        c_none = next(c for c in out if c["name"] == "none_insecure")
        self.assertTrue(c_none["secure"])
        self.assertEqual(c_none["sameSite"], "None")
        c_bad = next(c for c in out if c["name"] == "bad_exp")
        self.assertNotIn("expires", c_bad)
        c_neg = next(c for c in out if c["name"] == "neg_exp")
        self.assertNotIn("expires", c_neg)

    def test_network_error_and_akamai_text_detection(self):
        self.assertTrue(ba.is_network_error_page("chrome-error://chromewebdata/", ""))
        self.assertTrue(ba.is_network_error_page("about:neterror?e=proxyConnectFailure", ""))
        self.assertTrue(ba.is_network_error_page("https://x.com", "This site can't be reached ERR_PROXY_CONNECTION_FAILED"))
        self.assertFalse(ba.is_network_error_page("https://x.com/job", "Apply now for the software engineer role"))
        self.assertTrue(ba.is_akamai_denied_text("Access Denied", "Access Denied Reference #18.abc errors.edgesuite.net"))
        self.assertFalse(ba.is_akamai_denied_text("Just a moment...", "Verify you are human"))

    def test_open_returns_network_error_instead_of_false_success(self):
        driver = MagicMock()
        driver.current_url = "chrome-error://chromewebdata/"
        driver.title = ""
        with patch.object(ba, "is_cloudflare_blocked", return_value=False):
            res = ba.open_with_cloudflare_bypass(driver, "https://example.com", timeout=15)
        self.assertFalse(res["ok"])
        self.assertTrue(res["network_error"])

    def test_open_returns_akamai_block(self):
        driver = MagicMock()
        driver.current_url = "https://foundit.in/job"
        driver.title = "Access Denied"
        driver.run_js.return_value = "Access Denied You don't have permission Reference #18.abc edgesuite.net"
        with patch.object(ba, "is_cloudflare_blocked", return_value=False):
            res = ba.open_with_cloudflare_bypass(driver, "https://foundit.in/job", timeout=15)
        self.assertFalse(res["ok"])
        self.assertEqual(res["waf_block"], "akamai")

    def test_open_solver_timeout_does_not_touch_driver_further(self):
        driver = MagicMock()
        driver.current_url = "https://example.com/job"
        driver.title = "Just a moment..."
        with patch.object(ba, "is_cloudflare_blocked", side_effect=[True, True, True, True]):
            with patch.object(ba, "_run_cf_solver_bounded", return_value=False):
                with patch("time.sleep", return_value=None):
                    res = ba.open_with_cloudflare_bypass(driver, "https://example.com/job", timeout=15)
        self.assertFalse(res["ok"])
        self.assertTrue(res["timed_out"])
        driver.detect_and_bypass_cloudflare.assert_not_called()

    def test_build_fill_script_handles_apostrophes(self):
        import json as _json
        profile = {"full_name": "O'Brien", "email": "o'brien@example.com", "about": "I'm a dev"}
        script = ba.build_fill_script(profile)
        self.assertNotIn("args.profile", script)
        prefix = "const profile = JSON.parse("
        self.assertTrue(script.startswith(prefix))
        literal = script[len(prefix):script.index(");\n")]
        parsed = _json.loads(_json.loads(literal))
        self.assertEqual(parsed["full_name"], "O'Brien")
        self.assertEqual(parsed["about"], "I'm a dev")

    def test_bridge_rotates_proxy_on_proxy_error_without_other_engines(self):
        calls = []

        def bota(job_url, timeout=None, headless=None, proxy=None):
            calls.append(proxy)
            if proxy is None:
                return {"success": False, "proxy_error": True, "message": "dead direct"}
            return {
                "success": True, "bypassed": True, "was_challenged": True,
                "cloudflare_blocked": False, "cookies": [], "user_agent": "UA",
                "final_url": job_url, "message": "ok",
            }

        with patch.object(ba, "_bypass_with_botasaurus", side_effect=bota):
            with patch.object(ba, "_bypass_with_patchright") as mock_pr:
                with patch.object(ba, "_bypass_with_camoucat") as mock_cam:
                    with patch.dict("os.environ", {
                        "BOTASAURUS_PROXY": "http://proxyA:8001",
                        "PLAYWRIGHT_PROXY": "",
                        "PROXY_LIST_FILE": "",
                        "CF_ENGINE_ORDER": "botasaurus,patchright,camoucat",
                        "BOTASAURUS_CF_BYPASS": "1",
                        "PROXY_TRY_DIRECT_FIRST": "1",
                    }):
                        res = ba.bypass_cloudflare_for_playwright("https://jobs.example/1")
        self.assertTrue(res["success"])
        self.assertEqual(res["proxy_url"], "http://proxyA:8001")
        self.assertEqual(calls, [None, "http://proxyA:8001"])
        mock_pr.assert_not_called()
        mock_cam.assert_not_called()

    def test_bypass_with_botasaurus_returns_proxy_error_without_retry(self):
        drv = MagicMock()
        drv.user_agent = "UA"
        drv.get_cookies.return_value = []
        with patch.object(ba, "create_botasaurus_driver", return_value=drv):
            with patch.object(ba, "open_with_cloudflare_bypass", return_value={
                "ok": False, "bypassed": False, "was_challenged": False,
                "cloudflare_blocked": False, "waf_block": None,
                "network_error": True, "final_url": "chrome-error://chromewebdata/",
            }):
                with patch.dict("os.environ", {"BOTASAURUS_MAX_ATTEMPTS": "3"}):
                    res = ba._bypass_with_botasaurus("https://example.com", timeout=10, headless=True, proxy="http://127.0.0.1:9")
        self.assertFalse(res["success"])
        self.assertTrue(res["proxy_error"])
        drv.close.assert_called_once()

    def test_record_applied_job_matches_dashboard_csv_schema(self):
        import csv
        import os
        import tempfile
        repo_dir = os.path.dirname(os.path.abspath(ba.__file__))
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            try:
                applier = ba.BotasaurusJobApplier(profile_path=os.path.join(repo_dir, "profile.json"))
                with patch("main.save_applied_job") as mock_save:
                    applier._record_applied_job("https://jobs.example/1", "Dev", "Acme", "note")
                with open("applied_jobs_log.csv", newline="", encoding="utf-8") as f:
                    rows = list(csv.reader(f))
                self.assertEqual(rows[0], ["Date", "Job Title", "URL", "Status", "Notes"])
                self.assertEqual(rows[1][1], "Dev")
                self.assertEqual(rows[1][2], "https://jobs.example/1")
                self.assertEqual(rows[1][3], "Applied")
                self.assertIn("Acme", rows[1][4])
                mock_save.assert_called_once_with("https://jobs.example/1")
            finally:
                os.chdir(old)

    def test_apply_sync_aborts_on_akamai_without_filling(self):
        import os
        repo_dir = os.path.dirname(os.path.abspath(ba.__file__))
        drv = MagicMock()
        with patch.object(ba, "create_botasaurus_driver", return_value=drv):
            with patch.object(ba, "open_with_cloudflare_bypass", return_value={
                "ok": False, "bypassed": False, "was_challenged": False,
                "cloudflare_blocked": False, "waf_block": "akamai",
                "final_url": "https://foundit.in/job",
            }):
                applier = ba.BotasaurusJobApplier(profile_path=os.path.join(repo_dir, "profile.json"))
                with patch.object(ba, "BOTASAURUS_AVAILABLE", True):
                    res = applier.apply_sync("https://foundit.in/job")
        self.assertEqual(res["status"], "blocked")
        self.assertFalse(res["submitted"])
        drv.run_js.assert_not_called()
        drv.close.assert_called_once()


class _FakeMouse:
    def move(self, *a, **k):
        pass

    def click(self, *a, **k):
        pass


class _FakeLocator:
    def __init__(self, text):
        self._text = text

    def inner_text(self, timeout=None):
        return self._text


class _FakePage:
    """Each wait_for_timeout advances to the next (title, body, url) state."""

    def __init__(self, states):
        self.states = list(states)
        self.i = 0
        self.mouse = _FakeMouse()
        self.frames = []

    @property
    def _st(self):
        return self.states[min(self.i, len(self.states) - 1)]

    def title(self):
        return self._st[0]

    @property
    def url(self):
        return self._st[2]

    def locator(self, sel):
        return _FakeLocator(self._st[1])

    def wait_for_timeout(self, ms):
        self.i += 1


class PlaywrightWaitLoopTests(unittest.TestCase):
    def test_akamai_page_is_not_reported_as_success(self):
        page = _FakePage([
            ("Access Denied", "Access Denied Reference #18.abc edgesuite.net", "https://foundit.in/job"),
        ] * 3)
        res = ba._pw_wait_loop(page, "https://foundit.in/job", 30, __import__("time").time(), None)
        self.assertEqual(res.get("waf_block"), "akamai")
        self.assertFalse(res.get("ok", False))

    def test_chrome_error_page_reports_proxy_error(self):
        page = _FakePage([
            ("", "ERR_PROXY_CONNECTION_FAILED", "chrome-error://chromewebdata/"),
        ] * 3)
        res = ba._pw_wait_loop(page, "https://example.com", 30, __import__("time").time(), None)
        self.assertTrue(res.get("proxy_error"))
        self.assertFalse(res.get("ok", False))

    def test_clear_page_success_and_not_challenged(self):
        page = _FakePage([("Jobs", "Apply now", "https://example.com/job")] * 3)
        res = ba._pw_wait_loop(page, "https://example.com/job", 30, __import__("time").time(), None)
        self.assertTrue(res["ok"])
        self.assertFalse(res["was_challenged"])

    def test_cf_page_then_clear_success_and_was_challenged(self):
        clear = ("Jobs", "Apply now", "https://example.com/job")
        cf = ("Just a moment...", "Verify you are human Cloudflare", "https://example.com/job")
        # wait(2000) -> i=1 (cf), wait(1500) -> i=2 (cf), loop snap cf, wait(1800) -> i=3 (clear)
        page = _FakePage([cf, cf, cf, clear, clear])
        res = ba._pw_wait_loop(page, "https://example.com/job", 30, __import__("time").time(), None)
        self.assertTrue(res["ok"])
        self.assertTrue(res["was_challenged"])


class MainModuleFixTests(unittest.TestCase):
    def test_wrapper_resets_playwright_active_on_early_failure(self):
        import main
        main.playwright_active = True
        with patch.object(main, "_run_playwright_apply_impl", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                main.run_playwright_apply("https://example.com")
        self.assertFalse(main.playwright_active)

    def test_pw_page_blocked_state_classifies_pages(self):
        import main

        class P:
            def __init__(self, title, text, url):
                self._t, self._x, self._u = title, text, url

            def title(self):
                return self._t

            def locator(self, sel):
                return self

            def inner_text(self, timeout=None):
                return self._x

            @property
            def url(self):
                return self._u

        blocked, ak, ne, _, _ = main._pw_page_blocked_state(P("Just a moment…", "Verifying", "https://x.com"))
        self.assertTrue(blocked)
        self.assertFalse(ak)
        self.assertFalse(ne)

        blocked, ak, ne, _, _ = main._pw_page_blocked_state(P("Access Denied", "Access Denied Reference #18 edgesuite.net", "https://foundit.in"))
        self.assertTrue(blocked)
        self.assertTrue(ak)

        blocked, ak, ne, _, _ = main._pw_page_blocked_state(P("", "", "chrome-error://chromewebdata/"))
        self.assertTrue(blocked)
        self.assertTrue(ne)

        blocked, ak, ne, _, _ = main._pw_page_blocked_state(
            P("Jobs", "Apply for this role at Acme. Cloudflare protects this site." + "x" * 5000, "https://x.com/job")
        )
        self.assertFalse(blocked)

    def test_proxy_precheck_accepts_socks5(self):
        """SOCKS5 proxies must pass pre-check (urllib ProxyHandler used to reject them)."""
        import socket, struct, threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import main

        class TinyHttp(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"1.2.3.4"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        http_srv = ThreadingHTTPServer(("127.0.0.1", 0), TinyHttp)
        threading.Thread(target=http_srv.serve_forever, daemon=True).start()
        target_port = http_srv.server_address[1]

        def recv_exact(c, n):
            out = b""
            while len(out) < n:
                d = c.recv(n - len(out))
                if not d:
                    break
                out += d
            return out

        socks = socket.socket()
        socks.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        socks.bind(("127.0.0.1", 0))
        socks.listen(5)
        socks_port = socks.getsockname()[1]

        def serve():
            while True:
                try:
                    c, _ = socks.accept()
                except OSError:
                    break

                def handle(conn=c):
                    up = None
                    try:
                        conn.settimeout(5)
                        _ver, nm = recv_exact(conn, 2)
                        recv_exact(conn, nm)
                        conn.sendall(b"\x05\x00")
                        head = recv_exact(conn, 4)
                        atyp = head[3]
                        if atyp == 3:
                            ln = recv_exact(conn, 1)[0]
                            host = recv_exact(conn, ln).decode()
                        elif atyp == 1:
                            host = socket.inet_ntoa(recv_exact(conn, 4))
                        else:
                            host = socket.inet_ntop(socket.AF_INET6, recv_exact(conn, 16))
                        port = struct.unpack("!H", recv_exact(conn, 2))[0]
                        up = socket.create_connection((host, port), timeout=5)
                        conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")

                        def pipe(src, dst):
                            try:
                                while True:
                                    d = src.recv(65536)
                                    if not d:
                                        break
                                    dst.sendall(d)
                            except Exception:
                                pass
                            finally:
                                try:
                                    dst.shutdown(socket.SHUT_WR)
                                except Exception:
                                    pass

                        t = threading.Thread(target=pipe, args=(up, conn), daemon=True)
                        t.start()
                        pipe(conn, up)
                        t.join(timeout=5)
                    except Exception:
                        pass
                    finally:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        if up:
                            try:
                                up.close()
                            except Exception:
                                pass

                threading.Thread(target=handle, daemon=True).start()

        threading.Thread(target=serve, daemon=True).start()
        try:
            ok, reason = main._proxy_precheck(
                f"socks5://127.0.0.1:{socks_port}",
                f"http://127.0.0.1:{target_port}/ip",
                timeout=4.0,
            )
            self.assertTrue(ok, f"SOCKS5 precheck failed: {reason}")
            bad_ok, _ = main._proxy_precheck("http://127.0.0.1:9", f"http://127.0.0.1:{target_port}/ip", timeout=2.0)
            self.assertFalse(bad_ok)
        finally:
            socks.close()
            http_srv.shutdown()


class BrowserFingerprintTests(unittest.TestCase):
    def test_generates_coherent_profile(self):
        from browser_fingerprint import (
            generate_browser_fingerprint,
            fingerprint_playwright_kwargs,
        )
        fp = generate_browser_fingerprint()
        self.assertIsNotNone(fp)
        self.assertIn("Chrome/", fp["user_agent"])
        self.assertGreaterEqual(fp["viewport"]["width"], 800)
        self.assertLessEqual(fp["viewport"]["width"], fp["screen"]["width"])
        self.assertLess(fp["viewport"]["height"], fp["screen"]["height"])
        self.assertTrue(fp["locale"])
        kw = fingerprint_playwright_kwargs(fp)
        self.assertEqual(kw["user_agent"], fp["user_agent"])
        self.assertEqual(kw["screen"], fp["screen"])
        major = fp.get("browser_major")
        if major:
            self.assertIn(f"Chrome/{major}.", fp["user_agent"])

    def test_falls_back_to_none_when_browserforge_missing(self):
        import sys
        import browser_fingerprint as bf
        with patch.dict(sys.modules, {"browserforge": None, "browserforge.fingerprints": None}):
            self.assertIsNone(bf.generate_browser_fingerprint())
        self.assertEqual(bf.fingerprint_playwright_kwargs(None), {})


class TwoCaptchaStageTests(unittest.TestCase):
    def test_api_key_aliases(self):
        import os
        with patch.dict(os.environ, {"TWOCAPTCHA_API_KEY": "abc"}, clear=False):
            os.environ.pop("APIKEY_2CAPTCHA", None)
            self.assertEqual(ba._twocaptcha_api_key(), "abc")
        with patch.dict(os.environ, {"APIKEY_2CAPTCHA": "xyz"}, clear=False):
            os.environ.pop("TWOCAPTCHA_API_KEY", None)
            self.assertEqual(ba._twocaptcha_api_key(), "xyz")

    def test_worker_skips_without_key(self):
        import os
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("TWOCAPTCHA_API_KEY", "APIKEY_2CAPTCHA")
        }
        with patch.dict(os.environ, env, clear=True):
            res = ba._twocaptcha_worker("http://127.0.0.1:9/never")
        self.assertFalse(res["success"])
        self.assertIn("TWOCAPTCHA_API_KEY", res["message"])

    def test_engine_chain_skips_twocaptcha_without_key(self):
        import os
        env = {
            k: v for k, v in os.environ.items()
            if k not in (
                "TWOCAPTCHA_API_KEY", "APIKEY_2CAPTCHA",
                "BOTASAURUS_PROXY", "PLAYWRIGHT_PROXY", "PROXY_LIST_FILE",
            )
        }
        env["CF_ENGINE_ORDER"] = "2captcha"
        env["PROXY_TRY_DIRECT_FIRST"] = "1"
        env["AUTO_FETCH_FREE_PROXIES"] = "0"
        with patch.dict(os.environ, env, clear=True):
            res = ba.bypass_cloudflare_for_playwright("http://127.0.0.1:9/never", timeout=5)
        self.assertFalse(res["success"])
        self.assertIn("twocaptcha=False", res["message"])

    def test_solver_passes_turnstile_params(self):
        import os
        captured = {}

        class FakeSolver:
            def __init__(self, api_key, **kwargs):
                captured["api_key"] = api_key
                captured["init_kwargs"] = kwargs

            def turnstile(self, **kwargs):
                captured["turnstile_kwargs"] = kwargs
                return {"code": "SOLVED-TOKEN"}

        with patch.dict(os.environ, {"TWOCAPTCHA_API_KEY": "k"}, clear=False):
            os.environ.pop("APIKEY_2CAPTCHA", None)
            with patch.object(ba, "_TwoCaptcha", FakeSolver):
                token = ba._solve_twocaptcha_turnstile({
                    "sitekey": "0x4AAAAAAAtest",
                    "pageurl": "https://jobs.example/apply",
                    "action": "managed",
                    "data": "cdata",
                    "pagedata": "pagedata",
                    "userAgent": "UA/1",
                }, timeout=30)
        self.assertEqual(token, "SOLVED-TOKEN")
        self.assertEqual(captured["api_key"], "k")
        kw = captured["turnstile_kwargs"]
        self.assertEqual(kw["sitekey"], "0x4AAAAAAAtest")
        self.assertEqual(kw["url"], "https://jobs.example/apply")
        self.assertEqual(kw["action"], "managed")
        self.assertEqual(kw["data"], "cdata")
        self.assertEqual(kw["pagedata"], "pagedata")
        self.assertEqual(kw["useragent"], "UA/1")

    def test_intercept_script_wraps_turnstile_render(self):
        self.assertIn("__cfTurnstileParams", ba.TWOCAPTCHA_INTERCEPT_JS)
        self.assertIn("__cfCallback", ba.TWOCAPTCHA_INTERCEPT_JS)
        self.assertIn("turnstile", ba.TWOCAPTCHA_INTERCEPT_JS)
        self.assertIn("challenge-form", ba.TWOCAPTCHA_INJECT_TOKEN_JS)
        # Must never auto-submit an arbitrary job application form.
        self.assertNotIn("querySelector('form')", ba.TWOCAPTCHA_INJECT_TOKEN_JS)


if __name__ == "__main__":
    unittest.main()
