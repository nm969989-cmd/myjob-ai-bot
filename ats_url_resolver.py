"""Resolve job/aggregator/career-page URLs to canonical Greenhouse, Lever or Ashby URLs.

Why this helps:
  Aggregator wrappers (Wellfound, YC, company career pages, grnh.se shortlinks,
  Greenhouse embed iframes) frequently sit behind Cloudflare, whereas direct ATS
  URLs (``job-boards.greenhouse.io/<board>/jobs/<id>``, ``jobs.lever.co/<co>/<id>``,
  ``jobs.ashbyhq.com/<org>/<id>``) usually load cleanly and match our dedicated
  pre-fill adapters.

Safety guarantees:
  - Canonical ATS URLs are returned untouched with ZERO network calls.
  - Only rewrites when there is exactly ONE unique (ats, org, job_id) candidate
    and the public ATS API confirms that exact job exists. Never guesses on a
    multi-job listing page (so it can never redirect to the wrong job).
  - Falls back to the original URL on any error, timeout, non-200 or mismatch.
  - SSRF-hardened HTTP: blocks private/loopback/link-local/reserved IPs, non-HTTP
    schemes, non-80/443 ports, and re-validates every redirect hop manually.

Env:
  ATS_URL_RESOLVE=1        (default 1) master switch
  ATS_RESOLVE_TIMEOUT=8    total wall-clock budget per uncached resolution (s)
  ATS_RESOLVE_CACHE_FILE   cache path (default ./ats_url_cache.json, git-ignored)
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import threading
import time
from html import unescape
from typing import Optional
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests

POSITIVE_TTL = 24 * 3600  # 24h for resolved/canonical URLs
NEGATIVE_TTL = 30 * 60    # 30m for unresolved pages (transient network blocks expire)

_CACHE_LOCK = threading.RLock()
_ASHBY_ORG_LOCK = threading.Lock()
_ASHBY_ORG_JOBS: dict[str, tuple[float, dict]] = {}  # org -> (expires_ts, {job_id_lower: job})
_ASHBY_ORG_TTL = 6 * 3600

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CANONICAL_HOSTS = {
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "jobs.lever.co",
    "jobs.eu.lever.co",
    "jobs.ashbyhq.com",
}

_GH_JOB_RE = re.compile(
    r"(?:boards|job-boards)\.greenhouse\.io/([A-Za-z0-9_-]+)/jobs/(\d+)",
    re.IGNORECASE,
)
_GH_EMBED_APP_RE = re.compile(
    r"https?://(?:boards|job-boards)\.greenhouse\.io/embed/job_app\?[^\"'<>\s]+",
    re.IGNORECASE,
)
_GH_BOARD_FOR_RE = re.compile(
    r"(?:boards|job-boards)\.greenhouse\.io/embed/job_(?:board|app)(?:/js)?\?[^\"'<>\s]*?for=([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_GH_JID_QS_RE = re.compile(r"[?&]gh_jid=(\d+)", re.IGNORECASE)
_UUID = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"
_LEVER_RE = re.compile(r"jobs\.lever\.co/([A-Za-z0-9_-]+)/(" + _UUID + r")", re.IGNORECASE)
_ASHBY_RE = re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_-]+)/(" + _UUID + r")", re.IGNORECASE)

_GH_RESERVED_SLUGS = {"embed", "embed-job-board"}


def is_enabled() -> bool:
    raw = os.getenv("ATS_URL_RESOLVE", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _cache_file_path() -> str:
    return os.getenv("ATS_RESOLVE_CACHE_FILE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "ats_url_cache.json"
    )


def _ip_is_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return False


def is_safe_public_url(url: str, resolver=None) -> bool:
    """True only for http(s) on port 80/443 resolving exclusively to public IPs."""
    try:
        p = urlparse(url or "")
        if p.scheme.lower() not in ("http", "https"):
            return False
        host = p.hostname
        if not host:
            return False
        port = p.port if p.port is not None else (443 if p.scheme.lower() == "https" else 80)
        if port not in (80, 443):
            return False
        if resolver is None:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ips = {info[4][0] for info in infos}
        else:
            ips = set(resolver(host))
        if not ips:
            return False
        return all(_ip_is_public(ip) for ip in ips)
    except Exception:
        return False


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.time())


def _safe_get(url: str, deadline: float, session=None, max_redirects: int = 3, max_bytes: int = 3_000_000):
    """SSRF-safe GET returning (final_url, status_code, text). Never auto-redirects.

    Raises ValueError when URL fails SSRF validation and RuntimeError on network
    or budget failure.
    """
    sess = session or requests
    cur = url
    for _ in range(max_redirects + 1):
        if not is_safe_public_url(cur):
            raise ValueError(f"Blocked non-public/unsafe URL: {cur[:120]}")
        rem = _remaining(deadline)
        if rem <= 0.2:
            raise RuntimeError("ATS resolve budget exhausted")
        req_timeout = min(4.0, rem)
        resp = sess.get(
            cur,
            headers={"User-Agent": _UA, "Accept": "text/html,application/json,*/*;q=0.8"},
            timeout=req_timeout,
            allow_redirects=False,
            stream=True,
        )
        try:
            status = int(getattr(resp, "status_code", 0) or 0)
            if status in (301, 302, 303, 307, 308):
                loc = (resp.headers or {}).get("Location") or (resp.headers or {}).get("location")
                if not loc:
                    return cur, status, ""
                cur = urljoin(cur, loc)
                continue
            raw = b""
            text_direct = None
            try:
                if hasattr(resp, "iter_content") and callable(resp.iter_content):
                    chunks = []
                    total = 0
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk or not isinstance(chunk, (bytes, bytearray)):
                            continue
                        chunks.append(bytes(chunk))
                        total += len(chunk)
                        if total >= max_bytes:
                            break
                    raw = b"".join(chunks)
            except TypeError:
                raw = b""
            if not raw:
                content = getattr(resp, "content", None)
                if isinstance(content, (bytes, bytearray)) and content:
                    raw = bytes(content)[:max_bytes]
                elif isinstance(getattr(resp, "text", None), str):
                    text_direct = resp.text
            if text_direct is not None:
                return cur, status, text_direct
            encoding = getattr(resp, "encoding", None) or "utf-8"
            try:
                text = raw.decode(encoding, errors="ignore")
            except LookupError:
                text = raw.decode("utf-8", errors="ignore")
            return cur, status, text
        finally:
            try:
                resp.close()
            except Exception:
                pass
    raise RuntimeError("Too many redirects during ATS resolution")


def _load_cache(cache_path: str) -> dict:
    try:
        if os.path.isfile(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        return {}
    except Exception:
        return {}


def _save_cache(cache_path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
        tmp = cache_path + f".{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, cache_path)
    except Exception:
        pass


def _extract_candidates(text: str, page_url: str = "") -> list[tuple[str, str, str]]:
    """Return deduplicated (ats, org, job_id) candidates found in page HTML."""
    hay = unescape(text or "") + "\n" + (page_url or "")
    found: set[tuple[str, str, str]] = set()

    for m in _GH_JOB_RE.finditer(hay):
        board, jid = m.group(1), m.group(2)
        if board.lower() not in _GH_RESERVED_SLUGS:
            found.add(("greenhouse", board, jid))

    for m in _GH_EMBED_APP_RE.finditer(hay):
        try:
            qs = parse_qs(urlparse(m.group(0)).query)
            board = (qs.get("for") or [""])[0].strip()
            tok = (qs.get("token") or [""])[0].strip()
            if board and tok.isdigit() and board.lower() not in _GH_RESERVED_SLUGS:
                found.add(("greenhouse", board, tok))
        except Exception:
            continue

    # Company career page with gh_jid=<id> plus a Greenhouse embed board slug
    jid_match = _GH_JID_QS_RE.search(page_url or "")
    if jid_match:
        for bm in _GH_BOARD_FOR_RE.finditer(hay):
            board = bm.group(1)
            if board.lower() not in _GH_RESERVED_SLUGS:
                found.add(("greenhouse", board, jid_match.group(1)))

    for m in _LEVER_RE.finditer(hay):
        found.add(("lever", m.group(1), m.group(2).lower()))
    for m in _ASHBY_RE.finditer(hay):
        found.add(("ashby", m.group(1), m.group(2).lower()))

    return sorted(found)


def _is_direct_canonical(url: str) -> bool:
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if host not in _CANONICAL_HOSTS:
            return False
        path = p.path or ""
        if "/embed/" in path and host in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
            return False  # try to convert embed URLs with ?for=&token= to canonical
        return bool(path.strip("/"))
    except Exception:
        return False


def _validate_candidate(cand: tuple[str, str, str], deadline: float, session=None) -> Optional[str]:
    ats, org, job_id = cand
    org_q = quote(org, safe="")
    try:
        if ats == "greenhouse":
            _, status, text = _safe_get(
                f"https://boards-api.greenhouse.io/v1/boards/{org_q}/jobs/{job_id}",
                deadline,
                session=session,
                max_redirects=1,
                max_bytes=1_000_000,
            )
            if status == 200 and '"id"' in (text or ""):
                return f"https://job-boards.greenhouse.io/{org}/jobs/{job_id}"
            return None

        if ats == "lever":
            _, status, text = _safe_get(
                f"https://api.lever.co/v0/postings/{org_q}/{job_id}",
                deadline,
                session=session,
                max_redirects=1,
                max_bytes=1_000_000,
            )
            if status == 200 and '"id"' in (text or ""):
                return f"https://jobs.lever.co/{org}/{job_id}"
            return None

        if ats == "ashby":
            now = time.time()
            jobs_by_id = None
            with _ASHBY_ORG_LOCK:
                entry = _ASHBY_ORG_JOBS.get(org)
                if entry and entry[0] > now:
                    jobs_by_id = entry[1]
            if jobs_by_id is None:
                _, status, text = _safe_get(
                    f"https://api.ashbyhq.com/posting-api/job-board/{org_q}",
                    deadline,
                    session=session,
                    max_redirects=1,
                    max_bytes=12_000_000,
                )
                if status != 200 or not text:
                    return None
                data = json.loads(text)
                jobs_list = data.get("jobs") if isinstance(data, dict) else None
                if not isinstance(jobs_list, list):
                    return None
                jobs_by_id = {
                    str(j.get("id", "")).lower(): j
                    for j in jobs_list
                    if isinstance(j, dict) and j.get("id")
                }
                with _ASHBY_ORG_LOCK:
                    _ASHBY_ORG_JOBS[org] = (now + _ASHBY_ORG_TTL, jobs_by_id)
            job = jobs_by_id.get(str(job_id).lower())
            if not job:
                return None
            jurl = job.get("jobUrl") or f"https://jobs.ashbyhq.com/{org}/{job['id']}"
            if (urlparse(jurl).hostname or "").lower() != "jobs.ashbyhq.com":
                jurl = f"https://jobs.ashbyhq.com/{org}/{job['id']}"
            return jurl
    except Exception:
        return None
    return None


def resolve_ats_url_info(url: str, timeout: Optional[float] = None, session=None) -> dict:
    """Resolve ``url`` to a validated canonical ATS URL, with metadata.

    Returns ``{"url": <best_url>, "changed": bool, "ats": str|None, "reason": str}``.
    Never raises for normal network/parsing failures — falls back to ``url``.
    """
    if not url or not isinstance(url, str) or not url.startswith("http"):
        return {"url": url, "changed": False, "ats": None, "reason": "not_http_url"}

    if _is_direct_canonical(url):
        return {"url": url, "changed": False, "ats": None, "reason": "already_canonical"}

    if not is_enabled():
        return {"url": url, "changed": False, "ats": None, "reason": "disabled"}

    # Check cache BEFORE any network path (including ?for=&token= embed fast-path).
    cache_path = _cache_file_path()
    with _CACHE_LOCK:
        cache = _load_cache(cache_path)
        entry = cache.get(url)
        if isinstance(entry, dict):
            age = time.time() - float(entry.get("ts") or 0)
            ttl = POSITIVE_TTL if entry.get("changed") else NEGATIVE_TTL
            if age < ttl and entry.get("url"):
                return {
                    "url": entry["url"],
                    "changed": bool(entry.get("changed")),
                    "ats": entry.get("ats") or None,
                    "reason": "cache_hit",
                }

    # Try direct normalization of ?for=<board>&token=<id> without fetching page HTML.
    try:
        p = urlparse(url)
        if (p.hostname or "").lower() in ("boards.greenhouse.io", "job-boards.greenhouse.io") and "/embed/job_app" in p.path:
            qs = parse_qs(p.query)
            board = (qs.get("for") or [""])[0].strip()
            tok = (qs.get("token") or [""])[0].strip()
            if board and tok.isdigit() and board.lower() not in _GH_RESERVED_SLUGS:
                cands = [("greenhouse", board, tok)]
                return _resolve_candidates(url, cands, timeout, session, cache_lookup=True)
    except Exception:
        pass

    info = _resolve_uncached(url, timeout, session)
    with _CACHE_LOCK:
        cache = _load_cache(cache_path)
        cache[url] = {
            "url": info["url"],
            "changed": info["changed"],
            "ats": info.get("ats") or "",
            "ts": time.time(),
        }
        # Bound cache file growth
        if len(cache) > 5000:
            oldest = sorted(cache.items(), key=lambda kv: kv[1].get("ts", 0))[: len(cache) - 5000]
            for k, _ in oldest:
                cache.pop(k, None)
        _save_cache(cache_path, cache)
    return info


def _resolve_candidates(url: str, cands: list, timeout: Optional[float], session, cache_lookup: bool) -> dict:
    budget = timeout if timeout is not None else float(os.getenv("ATS_RESOLVE_TIMEOUT", "8") or 8)
    deadline = time.time() + max(2.0, min(budget, 25.0))
    resolved = _validate_candidate(cands[0], deadline, session=session)
    if not resolved:
        return {"url": url, "changed": False, "ats": None, "reason": "validation_failed"}

    # Re-check cache so repeated ?for=&token= embeds are cached too.
    cache_path = _cache_file_path()
    with _CACHE_LOCK:
        cache = _load_cache(cache_path)
        cache[url] = {"url": resolved, "changed": True, "ats": cands[0][0], "ts": time.time()}
        _save_cache(cache_path, cache)
    return {"url": resolved, "changed": True, "ats": cands[0][0], "reason": "validated_candidate"}


def _resolve_uncached(url: str, timeout: Optional[float], session) -> dict:
    budget = timeout if timeout is not None else float(os.getenv("ATS_RESOLVE_TIMEOUT", "8") or 8)
    deadline = time.time() + max(2.0, min(budget, 25.0))

    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        is_shortlink = host == "grnh.se" or host.endswith(".grnh.se")

        # Even without fetching, check if the URL string itself embeds a direct ATS link
        # (e.g. redirect query param ?url=https://boards.greenhouse.io/...).
        self_cands = _extract_candidates("", url)
        if len(self_cands) == 1 and not is_shortlink:
            resolved = _validate_candidate(self_cands[0], deadline, session=session)
            if resolved:
                return {"url": resolved, "changed": True, "ats": self_cands[0][0], "reason": "url_embedded_link"}

        if not is_safe_public_url(url):
            return {"url": url, "changed": False, "ats": None, "reason": "unsafe_target_url"}

        final_url, status, html = _safe_get(url, deadline, session=session)
        if status == 404:
            return {"url": url, "changed": False, "ats": None, "reason": "not_found"}

        # If a grnh.se shortlink landed on canonical Greenhouse, return it directly.
        if _is_direct_canonical(final_url):
            return {"url": final_url, "changed": final_url != url, "ats": None, "reason": "redirected_to_canonical"}

        # Check query param of final URL (gh_jid=...) + embed board, and embedded links
        cands = _extract_candidates(html, final_url)
        if len(cands) == 0:
            return {"url": url, "changed": False, "ats": None, "reason": "no_candidate"}
        if len(cands) > 1:
            # Ambiguous multi-job page: never guess a single job.
            return {"url": url, "changed": False, "ats": None, "reason": "multiple_candidates"}

        resolved = _validate_candidate(cands[0], deadline, session=session)
        if not resolved:
            return {"url": url, "changed": False, "ats": None, "reason": "validation_failed"}
        return {"url": resolved, "changed": True, "ats": cands[0][0], "reason": "validated_candidate"}
    except Exception as e:
        return {"url": url, "changed": False, "ats": None, "reason": f"error:{str(e)[:80]}"}


def resolve_ats_url(url: str, timeout: Optional[float] = None, session=None) -> str:
    """Convenience wrapper returning only the best URL (always falls back safely)."""
    try:
        return resolve_ats_url_info(url, timeout=timeout, session=session)["url"]
    except Exception:
        return url


def is_canonical_ats_url(url: str) -> bool:
    """Public helper: True when URL is already on a canonical ATS job page."""
    return _is_direct_canonical(url or "")


def resolve_from_html(html: str, page_url: str = "", timeout: Optional[float] = None, session=None) -> dict:
    """Resolve from already-rendered DOM HTML (for client-side React SPA career pages).

    Same safety contract as resolve_ats_url: rewrites ONLY when exactly one unique
    (ats, org, job_id) candidate exists in the rendered DOM and the public ATS API
    confirms it. Falls back to ``page_url`` unchanged otherwise. Cached per URL.
    """
    fallback = page_url or ""
    if not is_enabled() or not html:
        return {"url": fallback, "changed": False, "ats": None, "reason": "disabled_or_empty"}

    cache_key = "dom:" + fallback
    cache_path = _cache_file_path()
    with _CACHE_LOCK:
        cache = _load_cache(cache_path)
        entry = cache.get(cache_key)
        if isinstance(entry, dict):
            age = time.time() - float(entry.get("ts") or 0)
            ttl = POSITIVE_TTL if entry.get("changed") else NEGATIVE_TTL
            if age < ttl and entry.get("url"):
                return {
                    "url": entry["url"],
                    "changed": bool(entry.get("changed")),
                    "ats": entry.get("ats") or None,
                    "reason": "cache_hit",
                }

    cands = _extract_candidates(html, page_url)
    budget = timeout if timeout is not None else float(os.getenv("ATS_RESOLVE_TIMEOUT", "8") or 8)
    deadline = time.time() + max(2.0, min(budget, 25.0))

    if not cands:
        info = {"url": fallback, "changed": False, "ats": None, "reason": "no_candidate"}
    elif len(cands) > 1:
        info = {"url": fallback, "changed": False, "ats": None, "reason": "multiple_candidates"}
    else:
        resolved = _validate_candidate(cands[0], deadline, session=session)
        if resolved:
            info = {"url": resolved, "changed": resolved != fallback, "ats": cands[0][0], "reason": "validated_candidate"}
        else:
            info = {"url": fallback, "changed": False, "ats": None, "reason": "validation_failed"}

    with _CACHE_LOCK:
        cache = _load_cache(cache_path)
        cache[cache_key] = {"url": info["url"], "changed": info["changed"], "ats": info.get("ats") or "", "ts": time.time()}
        _save_cache(cache_path, cache)
    return info
