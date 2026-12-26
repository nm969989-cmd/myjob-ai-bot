"""Public ATS company-board job feeder (Greenhouse, Lever, Ashby).

Polls free, keyless public JSON endpoints directly:
  - Greenhouse: GET https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true
  - Lever:      GET https://api.lever.co/v0/postings/{slug}?mode=json
  - Ashby:      GET https://api.ashbyhq.com/posting-api/job-board/{slug}

No browser, no Cloudflare interstitial, no CAPTCHA on job discovery — and every
enqueued job URL is a clean canonical ATS URL that our Greenhouse/Lever pre-fill
adapters and AI apply loop already understand.

Safety & pacing:
  - Strict slug validation ([A-Za-z0-9_-]{1,100}) — only fixed public ATS API hosts
    are ever contacted (no user-controlled host => no SSRF vector).
  - Dedupe across cycles via ``ats_feed_state.json`` (git-ignored) plus optional
    ``is_seen_url`` callback (main.py passes applied_jobs.json lookup).
  - Title keyword include/exclude filters (fresher-friendly defaults) and optional
    location filter. Per-cycle and per-board caps prevent flooding the Gemini API.
  - Caches full job descriptions in memory so ``run_playwright_apply`` and retry
    queue entries get real JD text instead of losing JD context.

Env:
  ATS_FEED_ENABLED=1   (default on; ATS_FEED_AUTOSTART controls worker startup)
  ATS_BOARDS="greenhouse:databricks|anthropic,lever:binance,ashby:linear"
  ATS_BOARDS_FILE=./ats_boards.json   (optional; see ats_boards.example.json)
  ATS_FEED_KEYWORDS="software engineer,developer,backend,frontend,python"  ('*' = all)
  ATS_FEED_EXCLUDE_KEYWORDS="senior,staff,principal,lead,manager,director,head of" ('' = none)
  ATS_FEED_LOCATIONS="india,bengaluru,chennai,remote,..."  (explicit '' = all locations)
  ATS_FEED_MAX_AGE_DAYS=60
  ATS_FEED_MAX_PER_CYCLE=10
  ATS_FEED_MAX_PER_BOARD=5
  ATS_FEED_POLL_MINUTES=20
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime
from html import unescape
from typing import Callable, Optional

import requests

ATS_TYPES = ("greenhouse", "lever", "ashby")

DEFAULT_KEYWORDS = "engineer,developer,software,sde,swe,backend,frontend,full stack,fullstack,python,java,graduate,trainee,fresher,intern,technical staff"
DEFAULT_EXCLUDE_KEYWORDS = "senior,staff,principal,lead,manager,director,head of,distinguished,vp,sr,iii,iv"
DEFAULT_LOCATIONS = (
    "india,bengaluru,bangalore,chennai,hyderabad,pune,mumbai,gurgaon,gurugram,noida,delhi,remote"
)

DEFAULT_POLL_MINUTES = 20.0
MIN_POLL_MINUTES = 5.0
DEFAULT_MAX_PER_CYCLE = 10
DEFAULT_MAX_PER_BOARD = 5

_STATE_LOCK = threading.RLock()
_STATE_FILE_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ats_feed_state.json")
_BOARDS_FILE_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ats_boards.json")

_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_BOARDS_ENV_RE = re.compile(
    r"(greenhouse|lever|ashby)\s*:\s*([A-Za-z0-9_-]+(?:\s*\|\s*[A-Za-z0-9_-]+)*)",
    re.IGNORECASE,
)

_JD_LOCK = threading.Lock()
_JD_CACHE: "OrderedDict[str, str]" = OrderedDict()
_JD_CACHE_MAX = 600

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def is_enabled() -> bool:
    return _env_flag("ATS_FEED_ENABLED", True)


def _state_path(state_path: Optional[str] = None) -> str:
    return state_path or os.getenv("ATS_FEED_STATE_FILE") or _STATE_FILE_DEFAULT


def _boards_file() -> str:
    return os.getenv("ATS_BOARDS_FILE") or _BOARDS_FILE_DEFAULT


def cache_jd(url: str, text: str) -> None:
    if not url or not text:
        return
    with _JD_LOCK:
        _JD_CACHE[url] = text
        _JD_CACHE.move_to_end(url)
        while len(_JD_CACHE) > _JD_CACHE_MAX:
            _JD_CACHE.popitem(last=False)


def get_cached_jd(url: str) -> str:
    with _JD_LOCK:
        if url in _JD_CACHE:
            _JD_CACHE.move_to_end(url)
            return _JD_CACHE[url]
    return ""


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    # Some ATS APIs (Greenhouse content) entity-encode their HTML; unescape first
    # so real tags are removed rather than left as literal '<p>' text.
    decoded = unescape(raw)
    txt = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", decoded, flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = unescape(txt)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n", txt)
    return txt.strip()


def _parse_iso_ts(value) -> float:
    if not value or not isinstance(value, str):
        return 0.0
    try:
        s = value.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt.timestamp()
    except Exception:
        return 0.0


def _valid_slug(slug: str) -> bool:
    return bool(slug and _SLUG_RE.match(slug))


def _default_company_name(slug: str) -> str:
    return slug.replace("-", " ").strip().title() or slug


def load_boards() -> list[dict]:
    """Load board list from ``ATS_BOARDS`` env and optional JSON file (deduped)."""
    merged: dict[tuple[str, str], dict] = {}

    def add(ats_type: str, slug: str, name: Optional[str] = None):
        t = (ats_type or "").strip().lower()
        s = (slug or "").strip()
        if t not in ATS_TYPES or not _valid_slug(s):
            return
        key = (t, s.lower())
        if key not in merged or (name and not merged[key].get("explicit_name")):
            merged[key] = {
                "type": t,
                "slug": s,
                "name": name.strip() if isinstance(name, str) and name.strip() else _default_company_name(s),
                "explicit_name": bool(isinstance(name, str) and name.strip()),
            }

    raw_env = (os.getenv("ATS_BOARDS") or "").strip()
    if raw_env:
        parsed_json = False
        if raw_env.startswith("{") or raw_env.startswith("["):
            try:
                _ingest_board_json(json.loads(raw_env), add)
                parsed_json = True
            except Exception:
                parsed_json = False
        if not parsed_json:
            for m in _BOARDS_ENV_RE.finditer(raw_env):
                ats_t = m.group(1).lower()
                slugs_str = m.group(2)
                for slug in re.split(r"\s*\|\s*", slugs_str):
                    add(ats_t, slug)

    bfile = _boards_file()
    try:
        if os.path.isfile(bfile):
            with open(bfile, "r", encoding="utf-8") as f:
                _ingest_board_json(json.load(f), add)
    except Exception as e:
        print(f"[ATS Feed] Could not read board file {bfile}: {str(e)[:100]}")

    out = sorted(merged.values(), key=lambda b: (b["type"], b["slug"].lower()))
    for b in out:
        b.pop("explicit_name", None)
    return out


def _ingest_board_json(data, add: Callable) -> None:
    if isinstance(data, dict) and isinstance(data.get("boards"), list):
        data = data["boards"]
    if isinstance(data, dict):
        for ats_t in ATS_TYPES:
            entries = data.get(ats_t) or []
            if isinstance(entries, (str, dict)):
                entries = [entries]
            for item in entries:
                if isinstance(item, str):
                    add(ats_t, item)
                elif isinstance(item, dict):
                    slug = item.get("slug") or item.get("company") or item.get("board")
                    add(ats_t, slug or "", item.get("name") or item.get("company_name"))
        return
    if isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                for m in _BOARDS_ENV_RE.finditer(item):
                    for slug in re.split(r"\s*\|\s*", m.group(2)):
                        add(m.group(1).lower(), slug)
            elif isinstance(item, dict):
                t = (item.get("type") or item.get("ats") or "").strip().lower()
                slug = item.get("slug") or item.get("company") or item.get("board")
                add(t, slug or "", item.get("name") or item.get("company_name"))


# ---------------------------------------------------------------------------
# Public board API fetching + normalization
# ---------------------------------------------------------------------------

def _get_json(url: str, timeout: float = 10.0, session=None):
    sess = session or requests
    resp = sess.get(url, headers={"User-Agent": _UA, "Accept": "application/json"}, timeout=timeout)
    status = int(getattr(resp, "status_code", 0) or 0)
    if status != 200:
        raise RuntimeError(f"HTTP {status} for {url}")
    return resp.json()


def fetch_board(board: dict, timeout: float = 10.0, session=None) -> list[dict]:
    """Fetch one configured board and normalize to common job dicts."""
    ats_t = board["type"]
    slug = board["slug"]
    if not _valid_slug(slug):
        raise ValueError(f"Invalid ATS board slug: {slug}")
    company = board.get("name") or _default_company_name(slug)
    jobs: list[dict] = []

    if ats_t == "greenhouse":
        url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
        data = _get_json(url, timeout=timeout, session=session)
        items = data.get("jobs") if isinstance(data, dict) else None
        for j in items or []:
            if not isinstance(j, dict) or not j.get("id") or not j.get("title"):
                continue
            jid = str(j["id"])
            loc_obj = j.get("location")
            loc = loc_obj.get("name", "") if isinstance(loc_obj, dict) else str(loc_obj or "")
            canonical = f"https://job-boards.greenhouse.io/{slug}/jobs/{jid}"
            jobs.append({
                "key": f"greenhouse:{slug.lower()}:{jid}",
                "ats_type": "greenhouse",
                "company": company,
                "title": str(j["title"]).strip(),
                "url": canonical,
                "location": str(loc or "").strip(),
                "description": _strip_html(j.get("content") or "")[:15000],
                "posted_ts": _parse_iso_ts(
                    j.get("first_published") or j.get("created_at") or j.get("updated_at")),
            })

    elif ats_t == "lever":
        url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
        data = _get_json(url, timeout=timeout, session=session)
        items = data if isinstance(data, list) else []
        for j in items:
            if not isinstance(j, dict) or not j.get("id") or not j.get("text"):
                continue
            jid = str(j["id"]).strip()
            cats = j.get("categories") or {}
            loc = cats.get("location", "") if isinstance(cats, dict) else ""
            desc_parts = [
                j.get("descriptionPlain") or "",
                _strip_html(j.get("descriptionBody") or j.get("description") or ""),
                _strip_html(j.get("additional") or ""),
            ]
            desc = "\n\n".join(p for p in desc_parts if p)
            try:
                created = float(j.get("createdAt") or 0)
                posted_ts = created / 1000.0 if created > 1e11 else created
            except (TypeError, ValueError):
                posted_ts = 0.0
            jobs.append({
                "key": f"lever:{slug.lower()}:{jid.lower()}",
                "ats_type": "lever",
                "company": company,
                "title": str(j["text"]).strip(),
                "url": f"https://jobs.lever.co/{slug}/{jid}",
                "location": str(loc or "").strip(),
                "description": desc[:15000],
                "posted_ts": posted_ts,
            })

    elif ats_t == "ashby":
        url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
        data = _get_json(url, timeout=timeout, session=session)
        items = data.get("jobs") if isinstance(data, dict) else None
        for j in items or []:
            if not isinstance(j, dict) or not j.get("id") or not j.get("title"):
                continue
            jid = str(j["id"]).strip()
            loc_obj = j.get("location")
            loc = loc_obj.get("name", "") if isinstance(loc_obj, dict) else str(loc_obj or "")
            jurl = j.get("jobUrl") or f"https://jobs.ashbyhq.com/{slug}/{jid}"
            from urllib.parse import urlparse
            if (urlparse(jurl).hostname or "").lower() != "jobs.ashbyhq.com":
                jurl = f"https://jobs.ashbyhq.com/{slug}/{jid}"
            desc = j.get("descriptionPlain") or _strip_html(j.get("descriptionHtml") or j.get("description") or "")
            jobs.append({
                "key": f"ashby:{slug.lower()}:{jid.lower()}",
                "ats_type": "ashby",
                "company": company,
                "title": str(j["title"]).strip(),
                "url": jurl,
                "location": str(loc or "").strip(),
                "description": desc[:15000],
                "posted_ts": _parse_iso_ts(j.get("publishedAt")),
            })

    return jobs


# ---------------------------------------------------------------------------
# Filtering + state
# ---------------------------------------------------------------------------

def _compile_kw_regex(csv_text: str) -> Optional[re.Pattern]:
    parts = [p.strip() for p in (csv_text or "").split(",") if p.strip()]
    if not parts:
        return None
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(p.lower()) for p in parts) + r")(?![a-z0-9])")


def matches_filters(
    job: dict,
    keywords: Optional[str] = None,
    locations: Optional[str] = None,
    exclude_keywords: Optional[str] = None,
    max_age_days: Optional[float] = None,
    now_ts: Optional[float] = None,
) -> bool:
    title = (job.get("title") or "").lower()
    # Location matching is word-boundary aware (substring matching made
    # "Indianapolis" satisfy "india"). Prefer the location field; fall back to
    # the title only when the feed provides no location at all.
    _loc_field = (job.get("location") or "").strip().lower()
    loc_text = _loc_field or title

    # Include keywords (boundary-aware title match — '*' matches everything).
    # Boundary matching prevents 'intern' from matching 'Internal Audit' while
    # still allowing 'sde' to match 'SDE-1' / 'SDE I'.
    kw_raw = os.getenv("ATS_FEED_KEYWORDS", DEFAULT_KEYWORDS) if keywords is None else keywords
    if kw_raw and kw_raw.strip() not in ("*", "all"):
        inc_re = _compile_kw_regex(kw_raw)
        if inc_re and not inc_re.search(title):
            return False

    # Exclude seniority keywords (word-boundary match; '' disables)
    ex_raw = os.getenv("ATS_FEED_EXCLUDE_KEYWORDS", DEFAULT_EXCLUDE_KEYWORDS) if exclude_keywords is None else exclude_keywords
    ex_re = _compile_kw_regex(ex_raw or "")
    if ex_re and ex_re.search(title):
        return False

    # Location filter ('' = all locations). A bare "remote" token alone must not
    # admit non-India remote roles (e.g. "Remote - Brazil"): require an India/
    # Indian-city token alongside "remote" unless the operator cleared locations.
    loc_raw = os.getenv("ATS_FEED_LOCATIONS", DEFAULT_LOCATIONS) if locations is None else locations
    if loc_raw is not None and loc_raw.strip():
        locs = [l.strip().lower() for l in loc_raw.split(",") if l.strip()]
        if locs:
            india_locs = [l for l in locs if l != "remote"]
            def _loc_match(tokens):
                for tok in tokens:
                    if re.search(r"(?<![a-z0-9])" + re.escape(tok) + r"(?![a-z0-9])", loc_text):
                        return True
                return False
            matched = _loc_match(locs)
            # Only require an India token alongside "remote" when the operator
            # actually configured India locations; a bare "remote" allowlist
            # must accept any remote role rather than rejecting everything.
            if matched and "remote" in locs and india_locs and not _loc_match(india_locs):
                matched = False
            if not matched:
                return False

    # Age filter when timestamp is known
    if max_age_days is None:
        try:
            max_age_days = float(os.getenv("ATS_FEED_MAX_AGE_DAYS", "60"))
        except ValueError:
            max_age_days = 60.0
    ts = float(job.get("posted_ts") or 0.0)
    if ts > 0 and max_age_days and max_age_days > 0:
        ref = now_ts if now_ts is not None else time.time()
        if ref - ts > max_age_days * 86400.0:
            return False

    return True


def _load_state(path: str) -> dict:
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("seen_keys", {})
                data.setdefault("boards_last_poll", {})
                if isinstance(data["seen_keys"], dict) and isinstance(data["boards_last_poll"], dict):
                    return data
    except Exception:
        pass
    return {"seen_keys": {}, "boards_last_poll": {}}


def _save_state(path: str, state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + f".{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except Exception:
        pass


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def poll_and_enqueue(
    enqueue_fn: Callable[[str], Optional[bool]],
    is_seen_url: Optional[Callable[[str], bool]] = None,
    notify_fn: Optional[Callable[[dict], None]] = None,
    max_total: Optional[int] = None,
    max_per_board: Optional[int] = None,
    timeout: float = 10.0,
    session=None,
    state_path: Optional[str] = None,
) -> dict:
    """Poll configured boards once, enqueue fresh matching jobs, persist dedupe state.

    ``enqueue_fn`` may return ``False`` to signal the job was rejected (e.g.
    company cap). Only truthy / ``None`` returns are treated as queued, so a
    rejected job is not marked seen, counted, or alerted.

    Never raises for per-board HTTP failures — records them in ``stats['errors']``.
    """
    stats = {"boards_configured": 0, "boards_checked": 0, "candidates": 0,
             "enqueued": 0, "cap_skipped": 0, "errors": []}
    if not is_enabled():
        return stats

    boards = load_boards()
    stats["boards_configured"] = len(boards)
    if not boards:
        return stats

    if max_total is None:
        max_total = _env_int("ATS_FEED_MAX_PER_CYCLE", DEFAULT_MAX_PER_CYCLE)
    if max_per_board is None:
        max_per_board = _env_int("ATS_FEED_MAX_PER_BOARD", DEFAULT_MAX_PER_BOARD)
    max_total = max(1, int(max_total))
    max_per_board = max(1, int(max_per_board))

    spath = _state_path(state_path)
    with _STATE_LOCK:
        state = _load_state(spath)
        seen_keys = state["seen_keys"]
        now = time.time()
        # Prune old seen entries (keep 120 days)
        cutoff = now - 120 * 86400.0
        for k in list(seen_keys.keys()):
            try:
                if float(seen_keys[k]) < cutoff:
                    seen_keys.pop(k, None)
            except Exception:
                seen_keys.pop(k, None)

        seen_urls_this_run: set[str] = set()
        for b in boards:
            if stats["enqueued"] >= max_total:
                break
            try:
                jobs = fetch_board(b, timeout=timeout, session=session)
                stats["boards_checked"] += 1
                state["boards_last_poll"][f"{b['type']}:{b['slug']}"] = now
            except Exception as e:
                stats["errors"].append(f"{b['type']}:{b['slug']}: {str(e)[:100]}")
                print(f"[ATS Feed] Board fetch failed ({b['type']}:{b['slug']}): {str(e)[:110]}")
                continue

            fresh: list[dict] = []
            for j in jobs:
                if j["key"] in seen_keys or j["url"] in seen_urls_this_run:
                    continue
                if not matches_filters(j, now_ts=now):
                    continue
                if is_seen_url is not None:
                    try:
                        if is_seen_url(j["url"]):
                            continue
                    except Exception:
                        pass
                fresh.append(j)

            fresh.sort(key=lambda j: float(j.get("posted_ts") or 0.0), reverse=True)
            stats["candidates"] += len(fresh)

            per_board_added = 0
            for j in fresh:
                if stats["enqueued"] >= max_total or per_board_added >= max_per_board:
                    break
                cache_jd(j["url"], j.get("description") or "")
                try:
                    queued = enqueue_fn(j["url"])
                except Exception as e:
                    stats["errors"].append(f"enqueue {j['url']}: {str(e)[:80]}")
                    continue
                if queued is False:
                    stats["cap_skipped"] += 1
                    continue
                seen_keys[j["key"]] = now
                seen_urls_this_run.add(j["url"])
                stats["enqueued"] += 1
                per_board_added += 1
                if notify_fn is not None:
                    try:
                        notify_fn(j)
                    except Exception:
                        pass

        # Keep seen_keys bounded in size as well
        if len(seen_keys) > 50000:
            oldest = sorted(seen_keys.items(), key=lambda kv: kv[1])[: len(seen_keys) - 50000]
            for k, _ in oldest:
                seen_keys.pop(k, None)
        _save_state(spath, state)
    return stats
