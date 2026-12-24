# -*- coding: utf-8 -*-
"""
Proxy rotation & concurrent validation helper for myjob-ai-bot.

Supports:
- Explicit configured proxies via BOTASAURUS_PROXY / PLAYWRIGHT_PROXY (a single
  URL OR comma/space separated list) and/or PROXY_LIST_FILE (one per line).
- Optional public proxy fetching + liveness/target validation via
  AUTO_FETCH_FREE_PROXIES=1 (off by default — public proxies are unreliable and
  should never be used for logged-in sessions).
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import os
import re
import time
from typing import Iterable, Optional
from urllib.parse import unquote, urlsplit

import requests
from dotenv import load_dotenv

load_dotenv(override=False)

PUBLIC_PROXY_SOURCES = [
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
]


_ALLOWED_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")


def normalize_proxy_url(raw: Optional[str]) -> Optional[str]:
    """Normalizes `host:port` or `user:pass@host:port` to a full proxy URL.

    Accepts only http/https/socks5/socks5h proxies with a valid port (1-65535).
    """
    if not raw:
        return None
    p = raw.strip().strip('"').strip("'")
    if not p or p.startswith("#"):
        return None
    if "://" not in p:
        p = "http://" + p
    try:
        parts = urlsplit(p)
        if parts.scheme.lower() not in _ALLOWED_PROXY_SCHEMES:
            return None
        port = parts.port
        if not parts.hostname or not port or not (1 <= port <= 65535):
            return None
    except Exception:
        return None
    return p


def get_configured_proxies() -> list[str]:
    """Collects explicit proxies from env vars and optional PROXY_LIST_FILE (deduped)."""
    out: list[str] = []
    seen = set()

    def add_from_text(text: str):
        for token in text.replace(",", " ").replace("\n", " ").split():
            norm = normalize_proxy_url(token)
            if norm and norm not in seen:
                seen.add(norm)
                out.append(norm)

    for env_key in ("BOTASAURUS_PROXY", "PLAYWRIGHT_PROXY"):
        val = os.getenv(env_key)
        if val:
            add_from_text(val)

    list_file = os.getenv("PROXY_LIST_FILE")
    if list_file and os.path.exists(list_file):
        try:
            with open(list_file, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        norm = normalize_proxy_url(line)
                        if norm and norm not in seen:
                            seen.add(norm)
                            out.append(norm)
        except Exception as e:
            print(f"[ProxyRotator] Could not read PROXY_LIST_FILE {list_file}: {e}")

    return out


def get_playwright_proxy_candidates() -> list[str]:
    """Ordered proxies for Playwright's own browser (`PLAYWRIGHT_PROXY` first).

    Also includes `BOTASAURUS_PROXY` and `PROXY_LIST_FILE` entries as fallbacks,
    deduplicated, with comma/space-separated lists handled safely.
    """
    ordered: list[str] = []
    seen: set[str] = set()
    for env_key in ("PLAYWRIGHT_PROXY", "BOTASAURUS_PROXY"):
        val = os.getenv(env_key)
        if not val:
            continue
        for token in val.replace(",", " ").split():
            norm = normalize_proxy_url(token)
            if norm and norm not in seen:
                seen.add(norm)
                ordered.append(norm)
    for p in get_configured_proxies():  # covers PROXY_LIST_FILE too
        if p not in seen:
            seen.add(p)
            ordered.append(p)
    return ordered


def _fetch_public_proxy_urls(limit: int = 1500) -> list[str]:
    urls: list[str] = []
    seen = set()
    for src in PUBLIC_PROXY_SOURCES:
        try:
            r = requests.get(src, timeout=10)
            if r.status_code != 200:
                continue
            for line in r.text.splitlines():
                norm = normalize_proxy_url(line.strip())
                if norm and norm not in seen:
                    seen.add(norm)
                    urls.append(norm)
                    if len(urls) >= limit:
                        return urls
        except Exception:
            continue
    return urls


def validate_proxies(
    proxies: Iterable[str],
    test_url: str = "https://api.ipify.org",
    max_workers: int = 80,
    timeout: float = 6.0,
    max_keep: int = 10,
) -> list[str]:
    """Checks proxies concurrently; returns working proxy URLs ordered by latency."""
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    candidates = list(proxies)
    scored: list[tuple[float, str]] = []

    def check(purl: str):
        try:
            t0 = time.time()
            r = requests.get(
                test_url,
                proxies={"http": purl, "https": purl},
                timeout=timeout,
                verify=False,
            )
            if r.status_code in (200, 204):
                return (time.time() - t0, purl)
        except Exception:
            return None
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(candidates)))) as ex:
        for res in ex.map(check, candidates):
            if res:
                scored.append(res)

    scored.sort(key=lambda x: x[0])
    return [p for _, p in scored[:max_keep]]


class ProxyRotator:
    """Tracks which proxies have failed for a specific target host so retries rotate."""

    def __init__(self, proxies: Optional[list[str]] = None):
        self.proxies = list(proxies) if proxies is not None else get_configured_proxies()
        self._failed_for_host: dict[str, set[str]] = {}

    def _host_key(self, url: str) -> str:
        try:
            return (urlsplit(url).netloc or url).lower()
        except Exception:
            return url

    def mark_failed(self, url: str, proxy: Optional[str]):
        host = self._host_key(url)
        self._failed_for_host.setdefault(host, set())
        if proxy:
            self._failed_for_host[host].add(proxy)
        else:
            self._failed_for_host[host].add("__direct__")

    def next_candidates(self, url: str, include_direct_first: bool = True) -> list[Optional[str]]:
        """Ordered proxy candidates not yet failed for `url`'s host.

        Direct (`None`) is included first only if `include_direct_first` and it
        hasn't already failed for this host.
        """
        failed = self._failed_for_host.get(self._host_key(url), set())
        ordered: list[Optional[str]] = []
        if include_direct_first and "__direct__" not in failed:
            ordered.append(None)
        for p in self.proxies:
            if p not in failed and p not in ordered:
                ordered.append(p)
        return ordered

    def refresh_with_public_proxies(self, test_url: str, max_validate: int = 1500, keep: int = 5) -> list[str]:
        """Opt-in: fetch public proxies, validate against test_url, add survivors."""
        raw = _fetch_public_proxy_urls(limit=max_validate)
        if not raw:
            return []
        good = validate_proxies(raw, test_url=test_url, max_keep=keep)
        for g in good:
            if g not in self.proxies:
                self.proxies.append(g)
        return good


def split_proxy_for_browser(proxy_url: Optional[str]) -> tuple[Optional[str], Optional[dict]]:
    """Splits a proxy URL into (chrome_server_arg, playwright_proxy_dict).

    Keeps user:pass OUT of Chrome --proxy-server (Chrome ignores creds in URL and
    Botasaurus's proxy= path runs an npm 'proxy-chain' wrapper that breaks without
    npm). Credentials are handled via CDP / Playwright native proxy auth instead.
    """
    if not proxy_url:
        return None, None
    norm = normalize_proxy_url(proxy_url)
    if not norm:
        raise ValueError(f"Invalid proxy URL: {proxy_url!r}")
    parts = urlsplit(norm)
    scheme = parts.scheme or "http"
    if scheme == "socks5h":
        # Chromium's --proxy-server expects socks5:// (resolves DNS remotely)
        scheme = "socks5"
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 literals require brackets in URLs
    server = f"{scheme}://{host}:{parts.port}"
    pw = {"server": server}
    if parts.username is not None:
        pw["username"] = unquote(parts.username)
        pw["password"] = unquote(parts.password or "")
    return server, pw


def profile_dir_for_proxy(
    base_dir: str,
    proxy_url: Optional[str],
    enabled: Optional[bool] = None,
) -> str:
    """Return a persistent browser profile directory isolated per proxy identity.

    Why: reusing one Chrome profile across many exit IPs mixes IP reputation and
    trips Cloudflare/reCAPTCHA risk scoring, while separate profiles per proxy
    let trust cookies (`cf_clearance` companions, Google/ATS sessions) build up.

    Rules:
    - Direct connection (empty ``proxy_url``) -> returns ``base_dir`` unchanged.
    - ``PER_PROXY_PROFILE=0`` (or ``enabled=False``) -> ``base_dir`` unchanged.
    - Otherwise ``<parent>/profiles/<base_slug>_<sha256[:12]>`` (created on disk).
      Hash key is ``scheme://host:port/username`` (password excluded), so sticky
      session usernames get distinct profiles while password rotation does not.
      Only a truncated hash appears in the folder name — never raw credentials.
    """
    base_abs = os.path.abspath(base_dir)
    if enabled is None:
        enabled = os.getenv("PER_PROXY_PROFILE", "1").strip().lower() not in (
            "0", "false", "no", "off",
        )
    if not enabled or not (proxy_url or "").strip():
        return base_abs

    norm = normalize_proxy_url(proxy_url) or proxy_url.strip()
    try:
        parts = urlsplit(norm if "://" in norm else f"http://{norm}")
        identity = f"{parts.scheme or 'http'}://{parts.hostname}:{parts.port or 0}/{unquote(parts.username or '')}"
    except Exception:
        identity = str(norm).split("@")[-1]

    digest = hashlib.sha256(identity.encode("utf-8", errors="replace")).hexdigest()[:12]
    slug = re.sub(r"[^a-z0-9_]+", "_", os.path.basename(base_abs).lower()).strip("_") or "profile"
    out = os.path.join(os.path.dirname(base_abs), "profiles", f"{slug}_{digest}")
    os.makedirs(out, exist_ok=True)
    return out


# ---------------------------------------------------------------------------
# Pure-Python authenticated proxy relay (replaces npm `proxy-chain` local hop)
# ---------------------------------------------------------------------------

import base64
import socket
import socketserver
import struct
import threading


class LocalProxyRelay:
    """Local unauthenticated proxy on 127.0.0.1 that forwards to an upstream proxy.

    Supports HTTP(S) CONNECT and plain-HTTP requests over upstream HTTP proxies
    (injecting `Proxy-Authorization`) and authenticated/unauthenticated SOCKS5
    upstreams. Chrome points `--proxy-server` at this local relay so it never sees
    a 407 auth dialog, and no external Node/npm `proxy-chain` install is needed.
    """

    IDLE_TIMEOUT = 120

    def __init__(self, upstream_proxy_url: str):
        norm = normalize_proxy_url(upstream_proxy_url)
        if not norm:
            raise ValueError(f"Invalid upstream proxy URL: {upstream_proxy_url!r}")
        parts = urlsplit(norm)
        self.up_host = parts.hostname
        self.up_port = parts.port or 8080
        self.up_scheme = (parts.scheme or "http").lower()
        self.is_socks = self.up_scheme in ("socks5", "socks5h")
        self.up_user = unquote(parts.username) if parts.username is not None else None
        self.up_pass = unquote(parts.password or "") if parts.username is not None else None
        self.auth_header = (
            "Basic " + base64.b64encode(f"{self.up_user}:{self.up_pass or ''}".encode()).decode()
            if self.up_user is not None else None
        )
        self._server = None
        self._thread = None
        self.local_port = None

    def _socks5_connect(self, target_host: str, target_port: int) -> socket.socket:
        """Opens a raw TCP tunnel to (target_host, target_port) via upstream SOCKS5."""
        up = socket.create_connection((self.up_host, self.up_port), timeout=15)
        up.settimeout(20)
        try:
            if self.up_user is not None:
                up.sendall(b"\x05\x01\x02")
                resp = self._recv_exact(up, 2)
                if len(resp) < 2 or resp[0] != 5 or resp[1] != 2:
                    raise ConnectionError(f"SOCKS5 upstream refused user/pass auth: {resp!r}")
                u = self.up_user.encode("utf-8")
                p = (self.up_pass or "").encode("utf-8")
                up.sendall(bytes([1, len(u)]) + u + bytes([len(p)]) + p)
                aresp = self._recv_exact(up, 2)
                if len(aresp) < 2 or aresp[1] != 0:
                    raise ConnectionError("SOCKS5 upstream username/password authentication failed")
            else:
                up.sendall(b"\x05\x01\x00")
                resp = self._recv_exact(up, 2)
                if len(resp) < 2 or resp[1] != 0:
                    raise ConnectionError(f"SOCKS5 upstream refused no-auth: {resp!r}")

            if isinstance(target_host, str) and ":" in target_host:
                # IPv6 literal must use ATYP 4 (address bytes), not a domain name.
                try:
                    ipv6_bytes = socket.inet_pton(socket.AF_INET6, target_host.strip("[]"))
                    addr_payload = b"\x04" + ipv6_bytes + struct.pack("!H", target_port)
                except OSError:
                    host_bytes = target_host.encode("idna")
                    if len(host_bytes) > 255:
                        raise ValueError("Target hostname too long for SOCKS5")
                    addr_payload = b"\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack("!H", target_port)
            else:
                host_bytes = target_host.encode("idna") if isinstance(target_host, str) else target_host
                if len(host_bytes) > 255:
                    raise ValueError("Target hostname too long for SOCKS5")
                addr_payload = b"\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack("!H", target_port)
            up.sendall(b"\x05\x01\x00" + addr_payload)
            head = self._recv_exact(up, 4)
            if len(head) < 4 or head[1] != 0:
                raise ConnectionError(f"SOCKS5 CONNECT failed (reply={head[1] if len(head) > 1 else -1})")
            atyp = head[3]
            if atyp == 1:
                self._recv_exact(up, 4 + 2)
            elif atyp == 3:
                alen_b = self._recv_exact(up, 1)
                self._recv_exact(up, (alen_b[0] if alen_b else 0) + 2)
            elif atyp == 4:
                self._recv_exact(up, 16 + 2)
            return up
        except Exception:
            up.close()
            raise

    def open_upstream_tunnel(self, target_host: str, target_port: int) -> socket.socket:
        """Establishes an end-to-end TCP tunnel to target via the upstream proxy."""
        if self.is_socks:
            return self._socks5_connect(target_host, target_port)

        up = socket.create_connection((self.up_host, self.up_port), timeout=15)
        up.settimeout(30)
        try:
            authority = f"{target_host}:{target_port}"
            if ":" in target_host and not target_host.startswith("["):
                authority = f"[{target_host}]:{target_port}"
            lines = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}", "Proxy-Connection: keep-alive"]
            if self.auth_header:
                lines.append(f"Proxy-Authorization: {self.auth_header}")
            up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1"))

            ubuf = b""
            while b"\r\n\r\n" not in ubuf and len(ubuf) < 65536:
                c = up.recv(4096)
                if not c:
                    break
                ubuf += c
            if not ubuf or b" 200" not in ubuf.split(b"\r\n", 1)[0]:
                raise ConnectionError(f"Upstream CONNECT refused: {ubuf[:80]!r}")
            return up
        except Exception:
            up.close()
            raise

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = sock.recv(n - len(out))
            if not chunk:
                break
            out += chunk
        return out

    def start(self) -> str:
        relay = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                client = self.request
                client.settimeout(30)
                upstream = None
                try:
                    buf = b""
                    while b"\r\n\r\n" not in buf and len(buf) < 65536:
                        chunk = client.recv(4096)
                        if not chunk:
                            return
                        buf += chunk
                    head, sep, rest = buf.partition(b"\r\n\r\n")
                    if not sep:
                        return
                    lines = head.decode("iso-8859-1").split("\r\n")
                    if not lines or not lines[0]:
                        return
                    req_line = lines[0]
                    parts_req = req_line.split(" ")
                    method = parts_req[0].upper()
                    target = parts_req[1] if len(parts_req) > 1 else ""

                    # Read the full request body for Content-Length bodies so large
                    # plain-HTTP POST payloads aren't truncated by packet boundaries.
                    content_length = 0
                    for h in lines[1:]:
                        if h.lower().startswith("content-length:"):
                            try:
                                content_length = max(0, int(h.split(":", 1)[1].strip()))
                            except ValueError:
                                content_length = 0
                    while len(rest) < content_length:
                        chunk = client.recv(min(65536, content_length - len(rest)))
                        if not chunk:
                            break
                        rest += chunk

                    if method == "CONNECT":
                        # Handle IPv6 literals ("[2001:db8::1]:443") as well as host:port.
                        ch, sep, cp = target.rpartition(":")
                        if not sep:
                            ch, cp = target, "443"
                        ch = ch.strip("[]")
                        upstream = relay.open_upstream_tunnel(ch, int(cp) if cp.isdigit() else 443)
                        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                        if rest:
                            upstream.sendall(rest)
                        relay._pipe_both(client, upstream)
                        return

                    # Plain HTTP request
                    sp = urlsplit(target)
                    t_host = sp.hostname or ""
                    t_port = sp.port or 80
                    if relay.is_socks:
                        # SOCKS5 tunnels raw end-to-end TCP: origin-form path, no proxy headers.
                        upstream = relay._socks5_connect(t_host, t_port)
                        origin_path = (sp.path or "/") + (f"?{sp.query}" if sp.query else "")
                        req_line_out = f"{method} {origin_path} {parts_req[2] if len(parts_req) > 2 else 'HTTP/1.1'}"
                        fwd_lines = [req_line_out]
                    else:
                        upstream = socket.create_connection((relay.up_host, relay.up_port), timeout=15)
                        fwd_lines = [req_line]
                        if relay.auth_header:
                            fwd_lines.append(f"Proxy-Authorization: {relay.auth_header}")

                    hop_by_hop = (
                        "proxy-connection:", "connection:", "proxy-authorization:",
                        "keep-alive:", "expect:",
                    )
                    for h in lines[1:]:
                        if not h.lower().startswith(hop_by_hop):
                            fwd_lines.append(h)
                    fwd_lines.append("Connection: close")
                    fwd = ("\r\n".join(fwd_lines) + "\r\n\r\n").encode("iso-8859-1") + rest
                    upstream.settimeout(30)
                    upstream.sendall(fwd)
                    # Upstream was sent Connection: close, so recv-until-EOF terminates
                    # promptly without hanging on HTTP/1.1 keep-alive sockets.
                    while True:
                        chunk = upstream.recv(65536)
                        if not chunk:
                            break
                        client.sendall(chunk)
                except Exception:
                    pass
                finally:
                    for s in (client, upstream):
                        if s is not None:
                            try:
                                s.close()
                            except Exception:
                                pass

        class TCPSrv(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = TCPSrv(("127.0.0.1", 0), Handler)
        self.local_port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self.local_port}"

    @classmethod
    def _pipe_both(cls, a: socket.socket, b: socket.socket):
        # Reset timeouts to an idle timeout (refreshed on traffic) rather than a
        # hard 60s total connection cap, so long downloads/streams aren't cut off.
        a.settimeout(cls.IDLE_TIMEOUT)
        b.settimeout(cls.IDLE_TIMEOUT)

        def one_way(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except Exception:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except Exception:
                    pass

        t1 = threading.Thread(target=one_way, args=(a, b), daemon=True)
        t2 = threading.Thread(target=one_way, args=(b, a), daemon=True)
        t1.start()
        t2.start()
        # Wait for BOTH directions to finish before closing either socket.
        t1.join()
        t2.join()

    def stop(self):
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
