"""Application lifecycle tracker for the job bot.

Owns everything that happens *after* an application is sent:

* **Canonical job identity** — normalises URLs (tracking params, www, trailing
  slash, shorteners) and builds a company+title content key so the same job
  arriving through two portals is recognised as one application.
* **Status pipeline** — applied -> screening -> interview -> offer / rejected /
  ghosted / withdrawn, with an append-only history so the original status is
  never overwritten by a CRM click.
* **Funnel analytics** — conversion rates per stage and per source.
* **Source quality scoring** — per-source interview/offer conversion used to
  rank radar results and deprioritise dead sources.
* **Follow-up cadence** — configurable day offsets (default 3/7/14) for
  applications that are still silent; never touches the CSV Notes column.
* **Interview lifecycle** — parses explicit dates/times from interview emails,
  records them, builds RFC 5545 `.ics` files and schedules 24h/1h reminders.
* **Outcome-driven skill feedback** — aggregates JD skill gaps for roles that
  reached interview vs. roles that were rejected.

State lives in ``application_tracker.json`` (git-ignored). The CSV audit log
(``applied_jobs_log.csv``) keeps its original 5-column schema and is imported
once so historical applications appear in the funnel.
"""
import csv
import hashlib
import json
import os
import re
import tempfile
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

IST = timezone(timedelta(hours=5, minutes=30))
TRACKER_FILE = "application_tracker.json"
CSV_FILE = "applied_jobs_log.csv"
DEFAULT_CADENCE_DAYS = (3, 7, 14)

# Canonical lifecycle statuses, in funnel order.
STATUSES = ("applied", "screening", "interview", "offer", "rejected", "ghosted", "withdrawn")
ACTIVE_STATUSES = ("applied", "screening")
RESPONSE_STATUSES = ("interview", "offer", "rejected")

_LOCK = threading.RLock()
_CACHE = {"path": None, "mtime": None, "store": None}

_GENERIC_COMPANIES = {
    "company", "unknown", "unknown company", "verified recruiter", "hugedomains",
    "addtoany", "multiple apply", "online batch", "private", "confidential",
}

_TRACKING_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "igshid", "trk", "mc_cid", "mc_eid", "ref", "ref_src",
}

_SHORTENER_HOSTS = {
    "pdlink.in", "bit.ly", "tinyurl.com", "t.co", "goo.gl", "shorturl.at",
    "cutt.ly", "rb.gy", "t.me", "telegram.me",
}

_SOURCE_PATTERNS = (
    ("linkedin", ("linkedin",)),
    ("indeed", ("indeed",)),
    ("adzuna", ("adzuna",)),
    ("foundit", ("foundit", "monster")),
    ("unstop", ("unstop",)),
    ("remotive", ("remotive",)),
    ("jobicy", ("jobicy",)),
    ("arbeitnow", ("arbeitnow",)),
    ("remoteok", ("remoteok",)),
    ("simplify", ("simplify",)),
    ("naukri", ("naukri",)),
    ("instahyre", ("instahyre",)),
    ("glassdoor", ("glassdoor",)),
    ("jobspy", ("jobspy",)),
    ("govt", ("tnpsc", "mrb", "govt", "government", "collectorate", "nhm")),
    ("company", ("greenhouse", "lever", "workday", "smartrecruiters", "career", "company")),
    ("telegram", ("telegram", "t.me", "@")),
)


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def _now():
    return datetime.now(IST)


def _as_ist(value):
    if value is None:
        return _now()
    if isinstance(value, datetime):
        return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)
    parsed = _parse_iso(str(value))
    return parsed or _now()


def _parse_iso(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


# ---------------------------------------------------------------------------
# Identity: URL + content keys
# ---------------------------------------------------------------------------

def normalize_url(url):
    """Return a canonical URL string or '' when not an http(s) URL."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    if not re.match(r"^https?://", raw, re.IGNORECASE):
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    path = parts.path or ""
    if len(path) > 1:
        path = path.rstrip("/")
    if host in _SHORTENER_HOSTS:
        # Short links are opaque tokens: keep host+path, drop query noise.
        return f"{host}{path}"
    query_pairs = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_KEYS and not k.lower().startswith("utm_")
    ]
    query = urlencode(sorted(query_pairs))
    return urlunsplit(("https", host, path, query, ""))


def _slug(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _content_key(title, company):
    t, c = _slug(title), _slug(company)
    if not t or not c:
        return ""
    if c in _GENERIC_COMPANIES or len(c) < 3 or len(t) < 3:
        return ""
    return f"{c}|{t}"


def canonical_job_key(url, title="", company=""):
    content = _content_key(title, company)
    if content:
        return "content:" + hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]
    norm = normalize_url(url)
    if norm:
        return "url:" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    seed = f"{title}|{company}|{url}"
    return "raw:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]


def source_bucket(source_or_url):
    """Map a source label or URL to a stable bucket name."""
    text = str(source_or_url or "").strip().lower()
    if not text:
        return "other"
    for bucket, needles in _SOURCE_PATTERNS:
        if any(n in text for n in needles):
            return bucket
    if "://" in text:
        host = (urlsplit(text).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return host or "other"
    return "other"


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def _tracker_path(path=None):
    if path:
        return os.path.abspath(path)
    env = os.environ.get("APPLICATION_TRACKER_FILE")
    if env:
        return os.path.abspath(env)
    return os.path.join(os.getcwd(), TRACKER_FILE)


def _empty_store():
    return {"version": 1, "applications": {}}


def _write_store(store, path):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(store, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _save(store, path=None):
    p = _tracker_path(path)
    with _LOCK:
        _write_store(store, p)
        _CACHE.update(path=p, mtime=os.path.getmtime(p), store=store)


def _read_store_file(path):
    if not os.path.exists(path):
        return _empty_store()
    try:
        with open(path, encoding="utf-8") as handle:
            store = json.load(handle)
        if not isinstance(store, dict):
            return _empty_store()
        if not isinstance(store.get("applications"), dict):
            store["applications"] = {}
        return store
    except Exception:
        return _empty_store()


def _load(path=None):
    p = _tracker_path(path)
    with _LOCK:
        mtime = os.path.getmtime(p) if os.path.exists(p) else None
        if _CACHE["path"] == p and _CACHE["mtime"] == mtime and _CACHE["store"] is not None:
            return _CACHE["store"]
        existed = os.path.exists(p)
        store = _read_store_file(p)
        if not existed:
            csv_path = os.path.join(os.path.dirname(p), CSV_FILE)
            if os.path.exists(csv_path):
                try:
                    _sync_rows_into(store, csv_path)
                except Exception:
                    pass
                _write_store(store, p)
        _CACHE.update(path=p, mtime=os.path.getmtime(p) if os.path.exists(p) else None, store=store)
        return store


# ---------------------------------------------------------------------------
# CSV migration (read-only: never edits the CSV)
# ---------------------------------------------------------------------------

# Hosts that are never a job posting and only ever entered legacy CSV logs via
# noisy social-channel links or mis-parsed text tokens (e.g. "http://B.Tech/").
_NON_JOB_HOSTS = frozenset({
    "telegram.me", "t.me", "telegram.org", "policies.google.com",
    "b.tech", "m.tech", "whatsapp.com", "wa.me", "youtube.com", "www.youtube.com",
    "youtu.be", "facebook.com", "www.facebook.com", "instagram.com", "www.instagram.com",
})


def is_plausible_job_url(url) -> bool:
    """True when ``url`` is an http(s) link to a real hostname, not a promo/social page."""
    try:
        p = urlsplit(str(url or "").strip())
        host = (p.hostname or "").lower()
    except Exception:
        return False
    if p.scheme not in ("http", "https") or not host:
        return False
    if host in _NON_JOB_HOSTS:
        return False
    # Require a dotted hostname or an IP address (rejects bare tokens like 'http://apply/').
    return "." in host or re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host) is not None


def _parse_csv_status(status_raw, notes):
    s = str(status_raw or "").lower()
    if "interview" in s:
        return "interview"
    if "offer" in s:
        return "offer"
    if "reject" in s:
        return "rejected"
    if "ghost" in s:
        return "ghosted"
    if "withdraw" in s:
        return "withdrawn"
    if "screen" in s:
        return "screening"
    if "applied" in s:
        return "applied"
    if "skip" in s or "filter" in s:
        return "skipped"
    if "fail" in s:
        return "failed"
    n = str(notes or "").lower()
    if "interview" in n:
        return "interview"
    if "offer" in n:
        return "offer"
    if "reject" in n:
        return "rejected"
    return "skipped"


def _csv_date(value):
    raw = str(value or "").strip()[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _sync_rows_into(store, csv_path):
    """Import lifecycle rows from the audit CSV into ``store`` (idempotent)."""
    with open(csv_path, encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    if len(rows) <= 1:
        return 0
    header = [c.strip().lower() for c in rows[0]]

    def col(*names):
        for name in names:
            if name in header:
                return header.index(name)
        return None

    date_i = col("date", "timestamp")
    title_i = col("job title", "title", "role")
    url_i = col("url", "link")
    status_i = col("status")
    notes_i = col("notes", "note", "reason")
    date_i = 0 if date_i is None else date_i
    title_i = 1 if title_i is None else title_i
    url_i = 2 if url_i is None else url_i
    status_i = 3 if status_i is None else status_i
    notes_i = 4 if notes_i is None else notes_i

    imported = 0
    for row in rows[1:]:
        if len(row) <= max(url_i, status_i):
            continue
        url = str(row[url_i] or "").strip()
        if not is_plausible_job_url(url):
            continue
        title = str(row[title_i] or "").strip()[:200]
        notes = str(row[notes_i] or "").strip()[:500] if len(row) > notes_i else ""
        status = _parse_csv_status(row[status_i], notes)
        if status not in STATUSES:
            continue  # skipped / failed are not applications
        applied_at = _csv_date(row[date_i]) or _now()
        norm = normalize_url(url)
        rec = _find_by_url(store, norm)
        if rec is None:
            key = canonical_job_key(url, title=title)
            rec = {
                "key": key,
                "url": url,
                "url_keys": [norm] if norm else [],
                "content_key": "",
                "title": title,
                "company": "",
                "source": source_bucket(url),
                "applied_at": applied_at.isoformat(),
                "status": status,
                "status_updated_at": applied_at.isoformat(),
                "history": [{"status": status, "at": applied_at.isoformat(), "note": notes}],
                "follow_ups": [],
                "interviews": [],
                "jd_text": "",
                "notes": notes,
                "migrated": True,
            }
            store["applications"][key] = rec
            imported += 1
        else:
            # Preserve the furthest lifecycle status seen in the CSV.
            if rec.get("status") == "applied" and status != "applied":
                _apply_status(rec, status, applied_at.isoformat(), notes)
            if norm and norm not in rec.setdefault("url_keys", []):
                rec["url_keys"].append(norm)
        if "followed up" in notes.lower():
            _mark_all_follow_ups(rec, applied_at)
    return imported


def prune_legacy_csv_rows(csv_path=None, archive_path=None):
    """Clean legacy false-application rows out of the audit CSV (reversible).

    1. Reclassifies rows marked ``Applied`` with an ``Alerted to user...`` note to
       ``Alerted`` (channel alerts were never applications).
    2. Moves rows with ``Status == Applied`` and bare ``Followed Up`` notes (legacy
       bulk imports that included social/promo URLs and junk hosts) plus any rows
       with implausible job URLs into ``archive_path`` (if given), so the live CSV
       and ``sync_from_csv`` never see them again.

    Returns ``(reclassified, quarantined, kept)``.
    """
    csv_path = csv_path or os.path.join(os.getcwd(), CSV_FILE)
    with open(csv_path, newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    if not rows:
        return 0, 0, 0
    header, data_rows = rows[0], rows[1:]

    def col(*names):
        lowered = [str(c or "").strip().lower() for c in header]
        for n in names:
            if n in lowered:
                return lowered.index(n)
        return None

    url_i = col("url", "link")
    status_i = col("status")
    notes_i = col("notes", "note", "reason")
    url_i = 2 if url_i is None else url_i
    status_i = 3 if status_i is None else status_i
    notes_i = 4 if notes_i is None else notes_i

    kept, quarantined_rows = [], []
    reclassified = 0
    for row in data_rows:
        status = row[status_i].strip() if len(row) > status_i else ""
        notes = row[notes_i].strip() if len(row) > notes_i else ""
        url = row[url_i].strip() if len(row) > url_i else ""
        if status.lower() == "applied" and notes.lower().startswith("alerted to user"):
            row = list(row)
            row[status_i] = "Alerted"
            reclassified += 1
        legacy_follow_up_only = status.lower() == "applied" and notes.lower() == "followed up"
        if legacy_follow_up_only or not is_plausible_job_url(url):
            quarantined_rows.append(row)
            continue
        kept.append(row)

    if archive_path and quarantined_rows:
        os.makedirs(os.path.dirname(os.path.abspath(archive_path)), exist_ok=True)
        with open(archive_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            writer.writerows(quarantined_rows)

    tmp = f"{csv_path}.{os.getpid()}.prune.tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(kept)
    os.replace(tmp, csv_path)
    return reclassified, len(quarantined_rows), len(kept)


def sync_from_csv(csv_path=None, path=None):
    """Merge rows from the CSV audit log into the tracker. Returns rows added."""
    csv_path = csv_path or os.path.join(os.getcwd(), CSV_FILE)
    if not os.path.exists(csv_path):
        return 0
    with _LOCK:
        p = _tracker_path(path)
        store = _read_store_file(p)
        added = _sync_rows_into(store, csv_path)
        _write_store(store, p)
        _CACHE.update(path=p, mtime=os.path.getmtime(p), store=store)
        return added


# ---------------------------------------------------------------------------
# Record lookup helpers
# ---------------------------------------------------------------------------

def _find_by_url(store, norm_url):
    if not norm_url:
        return None
    for rec in store.get("applications", {}).values():
        if norm_url in (rec.get("url_keys") or []):
            return rec
    return None


def _find_by_content(store, title, company):
    ck = _content_key(title, company)
    if not ck:
        return None
    for rec in store.get("applications", {}).values():
        if rec.get("content_key") == ck:
            return rec
        if rec.get("content_key") == "" and _content_key(rec.get("title", ""), rec.get("company", "")) == ck:
            return rec
    return None


def _find_by_company(store, company):
    target = _slug(company)
    if not target:
        return None
    matches = []
    for rec in store.get("applications", {}).values():
        c = _slug(rec.get("company", ""))
        if not c:
            continue
        if c == target or (len(target) >= 4 and len(c) >= 4 and (target in c or c in target)):
            matches.append(rec)
    if not matches:
        return None
    matches.sort(key=lambda r: r.get("applied_at") or "", reverse=True)
    return matches[0]


def _find(store, url=None, title="", company="", key=None):
    apps = store.get("applications", {})
    if key and key in apps:
        return apps[key]
    rec = _find_by_content(store, title, company)
    if rec is not None:
        return rec
    return _find_by_url(store, normalize_url(url))


def _new_record(key, url, title, company, source, status, applied_at, note):
    norm = normalize_url(url)
    content = _content_key(title, company)
    return {
        "key": key,
        "url": url,
        "url_keys": [norm] if norm else [],
        "content_key": content,
        "title": str(title or "")[:200],
        "company": str(company or "")[:120],
        "source": source_bucket(source or url),
        "applied_at": applied_at.isoformat() if applied_at else None,
        "status": status,
        "status_updated_at": applied_at.isoformat() if applied_at else None,
        "history": [{"status": status, "at": applied_at.isoformat() if applied_at else None, "note": note or ""}],
        "follow_ups": [],
        "interviews": [],
        "jd_text": "",
        "notes": note or "",
    }


def _apply_status(rec, status, at=None, note=""):
    """Set status + append history without losing prior entries."""
    status = normalize_status(status)
    if status not in STATUSES:
        return False
    at = at or _now().isoformat()
    if rec.get("status") == status and not note:
        return False
    rec["status"] = status
    rec["status_updated_at"] = at
    rec.setdefault("history", []).append({"status": status, "at": at, "note": note or ""})
    return True


# ---------------------------------------------------------------------------
# Public write API
# ---------------------------------------------------------------------------

def normalize_status(value):
    s = str(value or "").strip().lower()
    if not s:
        return "applied"
    if "withdraw" in s:
        return "withdrawn"
    if "offer" in s:
        return "offer"
    if "interview" in s:
        return "interview"
    if "screen" in s or "assessment" in s or s == "oa":
        return "screening"
    if "reject" in s or "declin" in s or "not moving" in s:
        return "rejected"
    if "ghost" in s:
        return "ghosted"
    if "alert" in s:
        # An alert sent to the user is NOT a submitted application.
        return "alerted"
    if "applied" in s or "retried" in s or "manual apply" in s:
        return "applied"
    if "skip" in s or "filter" in s:
        return "skipped"
    if "fail" in s:
        return "failed"
    return s if s in STATUSES else "applied"


def record_application(url, title="", company="", source=None, note="", jd_text="",
                       applied_at=None, status="applied", path=None):
    """Record (or update) an application. Idempotent by URL/content key."""
    with _LOCK:
        store = _load(path)
        rec = _find(store, url, title, company)
        at = _as_ist(applied_at) if applied_at else _now()
        norm = normalize_url(url)
        if rec is None:
            key = canonical_job_key(url, title, company)
            rec = _new_record(key, url, title, company, source, normalize_status(status), at, note)
            store["applications"][key] = rec
        else:
            if norm and norm not in rec.setdefault("url_keys", []):
                rec["url_keys"].append(norm)
            if rec.get("migrated"):
                # Row came from the audit CSV where the title is the truncated
                # message text; prefer the structured role/company when given.
                if title:
                    rec["title"] = str(title)[:200]
                if company:
                    rec["company"] = str(company)[:120]
                if source:
                    rec["source"] = source_bucket(source)
                rec["migrated"] = False
            if title and not rec.get("title"):
                rec["title"] = str(title)[:200]
            if company and not rec.get("company"):
                rec["company"] = str(company)[:120]
            if source and (not rec.get("source") or rec.get("source") == "other"):
                rec["source"] = source_bucket(source)
            if note and not rec.get("notes"):
                rec["notes"] = str(note)[:500]
            if rec.get("applied_at") is None:
                rec["applied_at"] = at.isoformat()
            if not rec.get("content_key") and rec.get("title") and rec.get("company"):
                rec["content_key"] = _content_key(rec["title"], rec["company"])
            if status and rec.get("status") == "applied" and normalize_status(status) != "applied":
                _apply_status(rec, status, at.isoformat(), note)
        if jd_text and not rec.get("jd_text"):
            rec["jd_text"] = str(jd_text)[:4000]
        _save(store, path)
        return rec


def update_status(url=None, status="applied", note="", title="", company="",
                  applied_at=None, path=None, key=None):
    """Move an application to a new lifecycle status, keeping history."""
    new_status = normalize_status(status)
    if new_status not in STATUSES:
        return None
    with _LOCK:
        store = _load(path)
        rec = _find(store, url, title, company, key=key)
        if rec is None:
            if not url:
                return None
            rec = record_application(url, title=title, company=company,
                                     applied_at=applied_at, path=path)
            store = _load(path)
            rec = _find(store, url, title, company, key=rec.get("key"))
        changed = _apply_status(rec, new_status, note=note)
        if changed:
            _save(store, path)
        return rec


def update_status_by_company(company, status, note="", path=None):
    """Update the most recent application matching ``company`` (email alerts)."""
    with _LOCK:
        store = _load(path)
        rec = _find_by_company(store, company)
        if rec is None:
            return None
        changed = _apply_status(rec, status, note=note)
        if changed:
            _save(store, path)
        return rec


def get_status(url=None, path=None):
    if not url:
        return None
    with _LOCK:
        rec = _find_by_url(_load(path), normalize_url(url))
        return rec.get("status") if rec else None


def get_application(url=None, path=None):
    if not url:
        return None
    with _LOCK:
        return _find_by_url(_load(path), normalize_url(url))


def list_applications(path=None):
    with _LOCK:
        return list(_load(path).get("applications", {}).values())


def is_duplicate(url, title="", company="", path=None):
    """True when the job is already tracked (same URL or same company+title)."""
    with _LOCK:
        store = _load(path)
        if _find_by_url(store, normalize_url(url)) is not None:
            return True
        if _content_key(title, company) and _find_by_content(store, title, company) is not None:
            return True
        return False


# ---------------------------------------------------------------------------
# Funnel + source quality
# ---------------------------------------------------------------------------

def _reached(rec):
    statuses = {rec.get("status")} | {h.get("status") for h in rec.get("history", [])}
    return {
        "interview": bool(statuses & {"interview", "offer"}),
        "offer": "offer" in statuses,
        "rejected": bool(statuses & {"rejected"}),
    }


def funnel_stats(path=None):
    with _LOCK:
        recs = list(_load(path).get("applications", {}).values())
    counts = {s: 0 for s in STATUSES}
    reached_interview = reached_offer = rejected = 0
    for rec in recs:
        status = rec.get("status", "applied")
        counts[status] = counts.get(status, 0) + 1
        r = _reached(rec)
        reached_interview += 1 if r["interview"] else 0
        reached_offer += 1 if r["offer"] else 0
        rejected += 1 if r["rejected"] else 0
    total = len(recs)
    responded = reached_interview + rejected
    return {
        "total": total,
        "counts": counts,
        "reached_interview": reached_interview,
        "reached_offer": reached_offer,
        "rejected": rejected,
        "interview_rate": round((reached_interview / total) * 100, 1) if total else 0.0,
        "offer_rate": round((reached_offer / total) * 100, 1) if total else 0.0,
        "response_rate": round((responded / total) * 100, 1) if total else 0.0,
    }


def source_stats(path=None):
    with _LOCK:
        recs = list(_load(path).get("applications", {}).values())
    stats = {}
    for rec in recs:
        bucket = rec.get("source") or "other"
        entry = stats.setdefault(bucket, {"applied": 0, "interview": 0, "offer": 0, "rejected": 0})
        entry["applied"] += 1
        r = _reached(rec)
        entry["interview"] += 1 if r["interview"] else 0
        entry["offer"] += 1 if r["offer"] else 0
        entry["rejected"] += 1 if r["rejected"] else 0
    for entry in stats.values():
        n = entry["applied"]
        entry["interview_rate"] = round((entry["interview"] / n) * 100, 1) if n else 0.0
        # Laplace-smoothed quality score in [0, 1]; 0.5 = no data yet.
        entry["score"] = round(min(1.0, (entry["offer"] + 0.5 * entry["interview"] + 0.5) / (n + 1)), 3)
    return stats


def source_score(source_or_url, path=None):
    """Return 0..1 quality score for a source label or URL (0.5 = neutral)."""
    bucket = source_bucket(source_or_url)
    stats = source_stats(path).get(bucket)
    return stats["score"] if stats else 0.5


# ---------------------------------------------------------------------------
# Follow-up cadence
# ---------------------------------------------------------------------------

def cadence_days():
    raw = os.environ.get("FOLLOW_UP_CADENCE_DAYS", "")
    if raw:
        try:
            days = sorted({int(x.strip()) for x in raw.split(",") if x.strip()})
            days = [d for d in days if d > 0]
            if days:
                return tuple(days)
        except ValueError:
            pass
    return DEFAULT_CADENCE_DAYS


def _mark_all_follow_ups(rec, at):
    rec["follow_ups"] = [
        {"stage": stage, "due": at.isoformat() if hasattr(at, "isoformat") else str(at),
         "sent_at": at.isoformat() if hasattr(at, "isoformat") else str(at)}
        for stage in range(1, len(cadence_days()) + 1)
    ]


def due_follow_ups(now=None, path=None):
    """Applications still silent whose next cadence stage is due."""
    now = _as_ist(now)
    cadence = cadence_days()
    out = []
    with _LOCK:
        recs = list(_load(path).get("applications", {}).values())
    for rec in recs:
        if rec.get("status") not in ACTIVE_STATUSES:
            continue
        applied = _parse_iso(rec.get("applied_at"))
        if not applied:
            continue
        days = (now - applied).days
        if days < 0:
            continue
        sent = {f.get("stage") for f in rec.get("follow_ups", []) if f.get("sent_at")}
        stage_due = 0
        for idx, offset in enumerate(cadence, start=1):
            if idx not in sent and days >= offset:
                stage_due = idx
        if not stage_due:
            continue
        out.append({
            "key": rec.get("key"),
            "record": rec,
            "stage": stage_due,
            "days": days,
            "due": (applied + timedelta(days=cadence[stage_due - 1])).isoformat(),
        })
    out.sort(key=lambda item: (-item["days"], item["record"].get("applied_at") or ""))
    return out


def mark_follow_up_sent(key, stage, now=None, path=None):
    at = _as_ist(now).isoformat()
    with _LOCK:
        store = _load(path)
        rec = store.get("applications", {}).get(key)
        if rec is None:
            return False
        entries = {f.get("stage"): f for f in rec.setdefault("follow_ups", [])}
        for s in range(1, max(1, int(stage)) + 1):
            entry = entries.get(s)
            if entry is None:
                entry = {"stage": s, "due": at, "sent_at": None}
                rec["follow_ups"].append(entry)
            if not entry.get("sent_at"):
                entry["sent_at"] = at
        _save(store, path)
        return True


def draft_follow_up(record, profile=None):
    """Short, honest follow-up email draft for one application."""
    profile = profile or {}
    candidate = profile.get("name") or profile.get("full_name") or "Best regards"
    title = record.get("title") or "the role"
    company = record.get("company") or "your team"
    applied = _parse_iso(record.get("applied_at"))
    when = applied.strftime("%d %b %Y") if applied else "recently"
    return (
        f"Subject: Following up on {title} application\n\n"
        f"Dear Hiring Team,\n\n"
        f"I wanted to follow up on my application for the {title} position at {company}, "
        f"submitted on {when}. I remain very interested in the opportunity and would be "
        f"glad to share any additional details you need.\n\n"
        f"Best regards,\n{candidate}"
    )


def build_follow_up_message(due_items, profile=None, max_items=8):
    if not due_items:
        return ""
    shown = due_items[:max_items]
    lines = [f"👻 Follow-up reminders — {len(due_items)} application(s) need a nudge:"]
    for item in shown:
        rec = item["record"]
        label = " · ".join(x for x in (rec.get("company"), rec.get("title")) if x) or rec.get("url", "")
        link = rec.get("url") or ""
        lines.append(f"• [{item['stage']}] Day {item['days']} — {label}\n  {link}")
    first = shown[0]["record"]
    lines.append("\nSuggested message:\n" + draft_follow_up(first, profile))
    lines.append("\n(Reply status via the dashboard CRM so reminders stop.)")
    return "\n".join(lines)


def dispatch_follow_ups(bot, chat_id, now=None, path=None, profile=None, max_items=8):
    """Send one follow-up digest and mark only the shown rows as sent."""
    if bot is None or not chat_id:
        return 0
    due = due_follow_ups(now=now, path=path)
    if not due:
        return 0
    shown = due[:max_items]
    msg = build_follow_up_message(shown, profile=profile, max_items=max_items)
    bot.send_message(chat_id, msg, parse_mode=None, disable_web_page_preview=True)
    for item in shown:
        mark_follow_up_sent(item["key"], item["stage"], now=now, path=path)
    return len(shown)


# ---------------------------------------------------------------------------
# Interview lifecycle
# ---------------------------------------------------------------------------

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))


def _find_time(text):
    m = re.search(r"\b(\d{1,2})(?::|\.)(\d{2})\s*(am|pm)?\b", text, re.IGNORECASE)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        meridiem = (m.group(3) or "").lower()
    else:
        m = re.search(r"\b(\d{1,2})\s*(am|pm)\b", text, re.IGNORECASE)
        if not m:
            return None
        hour, minute = int(m.group(1)), 0
        meridiem = m.group(2).lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def parse_interview_datetime(text, now=None):
    """Extract an explicit interview date/time from email text.

    Returns ``{"date": "YYYY-MM-DD", "at": ISO|None, "has_time": bool}`` or
    ``None``. Dates without a time are kept (no guessing); reminders require an
    exact time.
    """
    text = str(text or "")
    if not text.strip():
        return None
    year = month = day = None
    rest = text

    iso = re.search(
        r"\b(20\d{2})-(\d{1,2})-(\d{1,2})(?:[T\s]+(\d{1,2}):(\d{2})(?::\d{2})?\s*(am|pm)?)?",
        text, re.IGNORECASE,
    )
    if iso:
        year, month, day = int(iso.group(1)), int(iso.group(2)), int(iso.group(3))
        rest = iso.group(0)
        if iso.group(4) is not None:
            hour, minute = int(iso.group(4)), int(iso.group(5))
            mer = (iso.group(6) or "").lower()
            if mer == "pm" and hour < 12:
                hour += 12
            elif mer == "am" and hour == 12:
                hour = 0
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                return None
            try:
                dt = datetime(year, month, day, hour, minute, tzinfo=IST)
            except ValueError:
                return None
            return {"date": dt.strftime("%Y-%m-%d"), "at": dt.isoformat(), "has_time": True}

    if year is None:
        dmy = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_RE})[a-z]*\.?,?\s+(20\d{{2}})\b", text, re.IGNORECASE)
        if dmy:
            day = int(dmy.group(1))
            month = _MONTHS.get(dmy.group(2).lower())
            year = int(dmy.group(3))
            rest = text
    if year is None:
        mdy = re.search(rf"\b({_MONTH_RE})[a-z]*\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d{{2}})\b", text, re.IGNORECASE)
        if mdy:
            month = _MONTHS.get(mdy.group(1).lower())
            day = int(mdy.group(2))
            year = int(mdy.group(3))
            rest = text
    if year is None:
        slash = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b", text)
        if slash:
            day, month, year = int(slash.group(1)), int(slash.group(2)), int(slash.group(3))
            rest = text

    if year is None or month is None or day is None:
        return None
    try:
        base = datetime(year, month, day, tzinfo=IST)
    except ValueError:
        return None
    found = _find_time(rest)
    if not found:
        return {"date": base.strftime("%Y-%m-%d"), "at": None, "has_time": False}
    hour, minute = found
    dt = base.replace(hour=hour, minute=minute)
    return {"date": dt.strftime("%Y-%m-%d"), "at": dt.isoformat(), "has_time": True}


def record_interview(company="", subject="", body="", when=None, note="", url="", path=None):
    """Attach an interview to the matching application (or create one)."""
    if when is None:
        when = parse_interview_datetime(f"{subject}\n{str(body)[:3000]}")
    with _LOCK:
        store = _load(path)
        rec = None
        if url:
            rec = _find_by_url(store, normalize_url(url))
        if rec is None and company:
            rec = _find_by_company(store, company)
        if rec is None:
            key = canonical_job_key(url or "", subject[:160], company)
            rec = _new_record(key, url or "", subject[:160], company, "email", "interview", None, note or "")
            rec["applied_at"] = None
            rec["status"] = "interview"
            rec["history"] = [{"status": "interview", "at": _now().isoformat(), "note": subject[:200]}]
            store["applications"][key] = rec
        else:
            _apply_status(rec, "interview", note=subject[:200])
        interview = {
            "at": (when or {}).get("at"),
            "date": (when or {}).get("date"),
            "subject": str(subject or "")[:200],
            "note": str(note or body or "")[:500],
            "recorded_at": _now().isoformat(),
            "reminded_24h": False,
            "reminded_1h": False,
        }
        existing = rec.setdefault("interviews", [])
        if not any(iv.get("subject") == interview["subject"] and iv.get("at") == interview["at"] for iv in existing):
            existing.append(interview)
        if company and not rec.get("company"):
            rec["company"] = str(company)[:120]
        _save(store, path)
        return rec


def upcoming_interviews(now=None, path=None):
    now = _as_ist(now)
    out = []
    with _LOCK:
        recs = list(_load(path).get("applications", {}).values())
    for rec in recs:
        for idx, iv in enumerate(rec.get("interviews", [])):
            at = _parse_iso(iv.get("at"))
            date_only = None
            if at is None and iv.get("date"):
                try:
                    date_only = datetime.strptime(iv["date"], "%Y-%m-%d").replace(tzinfo=IST)
                except ValueError:
                    date_only = None
            if at is not None and at >= now:
                out.append((rec, idx, iv, at))
            elif at is None and date_only is not None and date_only.date() >= now.date():
                out.append((rec, idx, iv, date_only))
    out.sort(key=lambda item: item[3])
    return out


def due_interview_reminders(now=None, path=None):
    now = _as_ist(now)
    due = []
    for rec, idx, iv, when in upcoming_interviews(now=now, path=path):
        if not iv.get("at"):
            continue  # date-only: time unconfirmed, no timed reminder
        delta = when - now
        if delta.total_seconds() <= 0:
            continue
        if delta <= timedelta(hours=1) and not iv.get("reminded_1h"):
            due.append({"key": rec.get("key"), "index": idx, "record": rec, "interview": iv, "kind": "1h", "when": when})
        elif delta <= timedelta(hours=24) and not iv.get("reminded_24h"):
            due.append({"key": rec.get("key"), "index": idx, "record": rec, "interview": iv, "kind": "24h", "when": when})
    return due


def mark_interview_reminded(key, index, kind, path=None):
    with _LOCK:
        store = _load(path)
        rec = store.get("applications", {}).get(key)
        if rec is None:
            return False
        try:
            iv = rec.get("interviews", [])[int(index)]
        except (IndexError, ValueError, TypeError):
            return False
        iv["reminded_1h" if kind == "1h" else "reminded_24h"] = True
        if kind == "1h":
            iv["reminded_24h"] = True
        _save(store, path)
        return True


def dispatch_interview_reminders(bot, chat_id, now=None, path=None):
    if bot is None or not chat_id:
        return 0
    sent = 0
    for item in due_interview_reminders(now=now, path=path):
        rec = item["record"]
        iv = item["interview"]
        when = item["when"]
        label = " · ".join(x for x in (rec.get("company"), rec.get("title")) if x) or "Interview"
        lead = "in 1 hour" if item["kind"] == "1h" else "tomorrow"
        msg = (
            f"📅 Interview reminder — {label}\n"
            f"🕒 {when.strftime('%d %b %Y, %I:%M %p IST')} ({lead})\n"
            f"📧 {iv.get('subject', '')}"
        )
        if rec.get("url"):
            msg += f"\n🔗 {rec['url']}"
        try:
            bot.send_message(chat_id, msg, parse_mode=None, disable_web_page_preview=True)
            mark_interview_reminded(item["key"], item["index"], item["kind"], path=path)
            sent += 1
        except Exception as exc:
            print(f"[Interviews] Reminder delivery failed: {exc}")
    return sent


def _fold_ics(lines):
    folded = []
    for line in lines:
        part = ""
        for char in line:
            if len((part + char).encode("utf-8")) > 75:
                folded.append(part)
                part = " "
            part += char
        folded.append(part)
    return ("\r\n".join(folded) + "\r\n").encode("utf-8")


def build_interview_ics(record, interview, now=None):
    """Return RFC 5545 bytes for a timed interview, or None if no exact time."""
    when = _parse_iso(interview.get("at"))
    if when is None:
        return None
    now = _as_ist(now)

    def esc(value):
        return str(value or "").replace("\\", "\\\\").replace("\r", "").replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,")

    company = record.get("company") or "Company"
    title = record.get("title") or "Interview"
    uid = hashlib.sha256(f"{record.get('key')}|{when.isoformat()}".encode()).hexdigest()
    description = interview.get("note") or interview.get("subject") or "Interview scheduled by email."
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Myjob//Interview reminders//EN",
        "BEGIN:VEVENT", f"UID:{uid}@myjob",
        "DTSTAMP:" + now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "DTSTART:" + when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "SUMMARY:" + esc(f"Interview: {company} — {title}"),
        "DESCRIPTION:" + esc(description),
    ]
    if record.get("url"):
        lines.append("URL:" + esc(record["url"]))
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return _fold_ics(lines)


# ---------------------------------------------------------------------------
# Outcome-driven skill feedback
# ---------------------------------------------------------------------------

def outcome_skill_feedback(profile=None, path=None):
    """Aggregate JD skill gaps for interviewed/offered vs rejected roles."""
    try:
        from bot_optimizer import analyze_jd_skill_gap
    except Exception:
        return {"positive": [], "negative": [], "suggestions": [], "samples": 0}
    if profile is None:
        try:
            with open(os.path.join(os.getcwd(), "profile.json"), encoding="utf-8") as handle:
                profile = json.load(handle)
        except Exception:
            profile = {}
    positive = Counter()
    negative = Counter()
    samples = 0
    for rec in list_applications(path=path):
        jd = rec.get("jd_text") or ""
        if not jd.strip():
            continue
        r = _reached(rec)
        if not (r["interview"] or r["rejected"]):
            continue
        try:
            gaps = analyze_jd_skill_gap(jd, profile).get("gap", []) or []
        except Exception:
            continue
        samples += 1
        target = positive if r["interview"] else negative
        for skill in gaps:
            if skill:
                target[str(skill).strip()] += 1
    suggestions = []
    for skill, count in negative.most_common(6):
        if count >= 1:
            suggestions.append(f"Add '{skill}' to your resume — missing in {count} rejected application(s).")
    for skill, count in positive.most_common(6):
        if count >= 2 and skill not in {s.split("'")[1] for s in suggestions if "'" in s}:
            suggestions.append(f"Keep highlighting '{skill}' — requested in {count} roles that reached interview.")
    return {
        "positive": positive.most_common(10),
        "negative": negative.most_common(10),
        "suggestions": suggestions,
        "samples": samples,
    }


# ── Per-company rate limiting (prevents ATS duplicate auto-rejections) ──────

_ATS_COMPANY_PATTERNS = (
    ("gh", re.compile(r"^(?:job-boards|boards|boards-api)\.greenhouse\.io$", re.I),
     re.compile(r"^/(?:v1/boards/|embed/)?(?:jobs/)?(?:embed/)?([A-Za-z0-9_-]+)", re.I)),
    ("lever", re.compile(r"^jobs(?:\.eu)?\.lever\.co$", re.I),
     re.compile(r"^/([A-Za-z0-9_-]+)", re.I)),
    ("ashby", re.compile(r"^jobs\.ashbyhq\.com$", re.I),
     re.compile(r"^/([A-Za-z0-9_-]+)", re.I)),
    ("sr", re.compile(r"^(?:careers|jobs)\.smartrecruiters\.com$", re.I),
     re.compile(r"^/([A-Za-z0-9_-]+)", re.I)),
    # Company-scoped iCIMS portals: careers-<company>.icims.com / jobs-<company>.icims.com
    ("icims", re.compile(r"^(?:careers|jobs)-([A-Za-z0-9_-]+)\.icims\.com$", re.I), None),
    ("icims", re.compile(r"^(?:careers|jobs)\.icims\.com$", re.I),
     re.compile(r"^/([A-Za-z0-9_-]+)", re.I)),
    ("wd", re.compile(r"^([A-Za-z0-9_-]+)\.wd\d+\.myworkdayjobs\.com$", re.I), None),
    ("sf", re.compile(r"^([A-Za-z0-9_-]+)\.(?:successfactors\.eu|successfactors\.com)$", re.I), None),
    ("tt", re.compile(r"^([A-Za-z0-9_-]+)\.teamtailor\.com$", re.I), None),
    ("recruitee", re.compile(r"^([A-Za-z0-9_-]+)\.recruitee\.com$", re.I), None),
    ("workable", re.compile(r"^apply\.workable\.com$", re.I),
     re.compile(r"^/([A-Za-z0-9_-]+)", re.I)),
    ("bamboohr", re.compile(r"^([A-Za-z0-9_-]+)\.bamboohr\.com$", re.I), None),
    ("jobvite", re.compile(r"^(?:jobs|careers)\.jobvite\.com$", re.I),
     re.compile(r"^/([A-Za-z0-9_-]+)", re.I)),
    ("gh", re.compile(r"^([A-Za-z0-9_-]+)\.greenhouse\.io$", re.I), None),
)
# Shared ATS hosts where the company identity lives in the path, not the subdomain.
_SHARED_WORKDAY_HOSTS = frozenset({"jobs.myworkdayjobs.com", "myworkdayjobs.com"})
_GH_EMBED_HOSTS = frozenset({"boards.greenhouse.io", "job-boards.greenhouse.io"})
_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_TWO_PART_TLDS = (".co.in", ".co.uk", ".com.au", ".co.nz", ".org.in", ".net.in", ".com.br")
# Path segments that are portal endpoints, not company slugs (e.g. jobs.icims.com/jobs/123).
_GENERIC_ATS_SLUGS = frozenset({
    "jobs", "job", "careers", "career", "apply", "login", "signin", "sign-in",
    "embed", "search", "home", "v1", "boards", "board", "api", "postings",
})
# Aggregators host many unrelated employers under one domain. The hostname (or
# even the first path segment) cannot identify the company, so falling back to
# ``linkedin:com`` would make the per-company cap behave as "2 per platform".
_AGGREGATOR_DOMAINS = (
    "linkedin.com", "wellfound.com", "wellfound.io", "naukri.com", "instahyre.com",
    "cutshort.io", "remoteok.com", "indeed.com", "glassdoor.com", "glassdoor.co.in",
    "monster.com", "dice.com", "foundit.in", "hirist.tech", "simplyhired.com",
    "ziprecruiter.com", "upwork.com", "angellist.com", "ycombinator.com",
)
# Multi-tenant ATS domains where the company must come from the subdomain/path.
_SHARED_ATS_DOMAINS = (
    "greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "icims.com",
    "myworkdayjobs.com", "workable.com", "jobvite.com", "bamboohr.com",
    "teamtailor.com", "recruitee.com", "successfactors.com", "successfactors.eu",
)
_COMPANY_STATUS_SET = {"applied", "screening", "interview", "offer", "rejected", "ghosted", "withdrawn"}
_COMPANY_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%d-%b-%Y, %I:%M %p", "%d %b %Y, %I:%M %p", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y",
)


def _host_in_domains(host: str, domains) -> bool:
    host = (host or "").lower().strip(".")
    return any(host == d or host.endswith("." + d) for d in domains)


def _company_slug_key(company: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "", str(company or "").lower())
    return f"c:{slug}" if slug else ""


def canonical_company_key(url: str, company: str = "") -> str:
    """Return a stable company identity for an ATS or direct career URL.

    ATS board slugs are essential here: dozens of distinct employers share
    ``job-boards.greenhouse.io``, so hostname-only grouping would merge them.
    Aggregators (LinkedIn, Naukri, Instahyre, ...) and shared ATS portals that
    do not expose a company slug return ``""`` (or an explicit company key)
    instead of collapsing every employer into one platform-wide cap key.
    """
    host = ""
    path = ""
    parts = None
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower().strip(".")
        path = parts.path or ""
    except Exception:
        pass

    # Greenhouse embed widgets (/embed/job_board?for=<slug>, /embed/job_app?for=<slug>)
    # carry the company in the query string; without this they collapse every
    # employer into one `gh:job_board` / `gh:job_app` cap key.
    if host in _GH_EMBED_HOSTS and path.startswith("/embed/"):
        for k, v in parse_qsl(parts.query):
            if k.lower() == "for" and _SLUG_RE.match(v.strip()):
                return f"gh:{v.strip().lower()}"
        return _company_slug_key(company)

    # Workday's shared aggregator host puts the company in /en-US/<Company>/...
    if host in _SHARED_WORKDAY_HOSTS:
        segs = [s for s in path.split("/") if s]
        for seg in segs[1:]:
            if seg.lower() not in ("en-us", "job", "jobs"):
                return f"wd:{seg.lower()}"
        return _company_slug_key(company)

    for prefix, host_re, path_re in _ATS_COMPANY_PATTERNS:
        m = host_re.match(host)
        if not m:
            continue
        if path_re is None:
            slug = (m.group(1) or "").strip().lower()
            if slug and slug not in _GENERIC_ATS_SLUGS:
                return f"{prefix}:{slug}"
            continue
        if path_re:
            sm = path_re.match(path)
            if sm and sm.group(1):
                slug = sm.group(1).strip().lower()
                if slug and slug not in _GENERIC_ATS_SLUGS:
                    return f"{prefix}:{slug}"

    # Generic aggregators and shared ATS hosts whose URL has no company slug:
    # the URL alone cannot identify an employer. Use the explicit company when
    # the caller has it, otherwise return "" so the cap fails open per-job
    # instead of blocking every other employer on the same platform.
    if host and (_host_in_domains(host, _AGGREGATOR_DOMAINS)
                 or _host_in_domains(host, _SHARED_ATS_DOMAINS)):
        return _company_slug_key(company)
    if not host:
        return _company_slug_key(company)
    for junk in ("www.", "careers.", "jobs.", "apply.", "job-boards."):
        if host.startswith(junk):
            host = host[len(junk):]
    labels = host.split(".")
    if len(labels) >= 3 and any(host.endswith(tld) for tld in _TWO_PART_TLDS):
        return ".".join(labels[-3:])
    return ":".join(labels[-2:]) if len(labels) >= 2 else host


def _parse_company_date(raw: str):
    raw = str(raw or "").strip()
    for fmt in _COMPANY_DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _tracker_company_lookup() -> dict:
    """Map normalized/raw job URLs to the company recorded in the tracker.

    CSV rows only store a URL, so aggregator rows (whose URL has no company
    slug) need the tracker's company metadata to be counted against the right
    employer. Failures are non-fatal: the cap falls back to URL-only keys.
    """
    lookup = {}
    try:
        store = _load()
    except Exception:
        return lookup
    for rec in (store.get("applications") or {}).values():
        if not isinstance(rec, dict):
            continue
        comp = str(rec.get("company") or "").strip()
        if not comp:
            continue
        for u in [rec.get("url")] + list(rec.get("url_keys") or []):
            if not u:
                continue
            key = str(u).strip().split("?")[0].rstrip("/")
            if key:
                lookup[key] = comp
    return lookup


def recent_company_applications(
    company_key: str,
    window_days: float = 7.0,
    csv_path: str = "applied_jobs_log.csv",
) -> int:
    """Count distinct real applications to ``company_key`` within ``window_days``.

    Only Applied / pipeline statuses count; Alerted, Skipped and Failed rows are
    ignored so alerts and rejected attempts never eat a company's quota.
    """
    if not company_key:
        return 0
    try:
        cutoff = datetime.now() - timedelta(days=float(window_days))
        seen_urls = set()
        company_lookup = _tracker_company_lookup()
        with open(csv_path, "r", encoding="utf-8", errors="replace") as f:
            rows = list(csv.reader(f))
        count = 0
        for row in rows:
            if len(row) < 4:
                continue
            date_str, _title, row_url, status = row[0], row[1], row[2].strip(), row[3].strip()
            canonical_status = (get_status(row_url) or "").lower() or status.lower()
            if canonical_status not in _COMPANY_STATUS_SET:
                continue
            dedup_key = row_url.split("?")[0].rstrip("/")
            row_company = company_lookup.get(dedup_key, "")
            if not row_company:
                try:
                    _norm = normalize_url(row_url).split("?")[0].rstrip("/")
                    row_company = company_lookup.get(_norm, "")
                except Exception:
                    row_company = ""
            if canonical_company_key(row_url, row_company) != company_key:
                continue
            if dedup_key in seen_urls:
                continue
            parsed = _parse_company_date(date_str)
            if parsed is None or parsed < cutoff:
                continue
            seen_urls.add(dedup_key)
            count += 1
        return count
    except FileNotFoundError:
        return 0
    except Exception as exc:
        print(f"[CompanyCap] Could not read {csv_path}: {exc}")
        # Propagate so check_company_cap can fail closed instead of silently
        # disabling the cap when the audit log is unreadable.
        raise


def today_applications(csv_path: str = "applied_jobs_log.csv") -> int:
    """Count distinct real applications recorded today (local calendar date).

    Only Applied / pipeline statuses count; Alerted, Skipped and Failed rows
    never consume the daily quota.
    """
    today = datetime.now().date()
    seen_urls = set()
    with open(csv_path, "r", encoding="utf-8", errors="replace") as f:
        rows = list(csv.reader(f))
    count = 0
    for row in rows:
        if len(row) < 4:
            continue
        date_str, _title, row_url, status = row[0], row[1], row[2].strip(), row[3].strip()
        canonical_status = (get_status(row_url) or "").lower() or status.lower()
        if canonical_status not in _COMPANY_STATUS_SET:
            continue
        dedup_key = row_url.split("?")[0].rstrip("/")
        if dedup_key in seen_urls:
            continue
        parsed = _parse_company_date(date_str)
        if parsed is None or parsed.date() != today:
            continue
        seen_urls.add(dedup_key)
        count += 1
    return count


def check_daily_cap(
    limit: int | None = None,
    csv_path: str = "applied_jobs_log.csv",
) -> tuple[bool, str]:
    """Return ``(allowed, reason)`` for today's overall application volume cap.

    Unlike ``check_company_cap`` (per employer), this bounds how many real
    applications the bot can submit in one day across *all* employers.
    ``DAILY_APPLY_CAP=0`` or ``DAILY_APPLY_CAP_ENABLED=0`` disables it.
    """
    try:
        enabled = os.getenv("DAILY_APPLY_CAP_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
        if not enabled:
            return True, ""
        if limit is None:
            limit = int(os.getenv("DAILY_APPLY_CAP", "25"))
        if limit <= 0:
            return True, ""
    except (TypeError, ValueError):
        limit = 25
    try:
        used = today_applications(csv_path)
    except FileNotFoundError:
        return True, ""
    except Exception as exc:
        return False, f"Daily cap check failed (CSV unreadable): {str(exc)[:80]}"
    if used >= limit:
        return False, f"Daily application cap reached ({used}/{limit} today)"
    return True, ""


def check_company_cap(
    url: str,
    company: str = "",
    max_apps: int | None = None,
    window_days: float | None = None,
    csv_path: str = "applied_jobs_log.csv",
) -> tuple[bool, str]:
    """Return ``(allowed, reason)`` for a proposed application to ``url``."""
    try:
        enabled = os.getenv("COMPANY_CAP_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
        if not enabled:
            return True, ""
        if max_apps is None:
            max_apps = int(os.getenv("COMPANY_CAP_MAX", "2"))
        if window_days is None:
            window_days = float(os.getenv("COMPANY_CAP_DAYS", "7"))
        if max_apps <= 0 or window_days <= 0:
            return True, ""
    except (TypeError, ValueError):
        max_apps, window_days = 2, 7.0
    key = canonical_company_key(url, company)
    if not key:
        return True, ""
    try:
        used = recent_company_applications(key, window_days, csv_path)
    except Exception as exc:
        return False, f"Company cap check failed (CSV unreadable): {str(exc)[:80]}"
    if used >= max_apps:
        return False, f"Company cap reached ({used} applications in last {int(window_days)} days)"
    return True, ""
