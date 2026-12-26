"""Persistent proof screenshots linked to job URLs without changing CSV schema.

Maps ``job_url -> {file, ts}`` in ``proof_screenshots.json`` and copies PNGs into
``screenshots/``. All writes are atomic; lookups validate basenames strictly.
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time

MAP_FILE = "proof_screenshots.json"
SCREENSHOT_DIR = "screenshots"
MAX_ENTRIES = 200

_LOCK = threading.RLock()
_SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.png$")


def _safe_file(name) -> bool:
    return isinstance(name, str) and bool(_SAFE_FILE_RE.fullmatch(name)) and ".." not in name


def _load_map() -> dict:
    try:
        with open(MAP_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _atomic_save_json(path: str, data) -> None:
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _write_map(data: dict) -> None:
    try:
        from main import file_lock as lock_ctx  # reuse shared state lock when available
    except Exception:
        lock_ctx = None
    if lock_ctx is not None:
        with lock_ctx:
            _atomic_save_json(MAP_FILE, data)
    else:
        _atomic_save_json(MAP_FILE, data)


def _prune_map_unlocked(data: dict, max_entries: int = MAX_ENTRIES) -> dict:
    valid = []
    for url, meta in data.items():
        fname = (meta or {}).get("file") if isinstance(meta, dict) else None
        if not _safe_file(fname):
            continue
        full = os.path.join(SCREENSHOT_DIR, fname)
        if not os.path.exists(full):
            continue
        valid.append((float(meta.get("ts") or 0.0), url, fname))
    valid.sort(key=lambda x: x[0], reverse=True)
    keep = {url: meta for url, meta in ((u, data[u]) for _, u, _ in valid[:max_entries])}
    kept_files = {meta["file"] for meta in keep.values()}
    # Active approval previews are advertised by /api/pending_approvals even
    # before they become the final applied_ proof for a URL — never prune them.
    protected_files = set()
    try:
        import apply_approval
        for _pending in apply_approval.list_pending():
            _purl = str(_pending.get("proof_url") or "")
            if _purl.startswith("/screenshots/"):
                _base = os.path.basename(_purl)
                if _safe_file(_base):
                    protected_files.add(_base)
    except Exception:
        pass
    # Remove PNG files previously managed by the map that fell outside the cap.
    now = time.time()
    try:
        for name in os.listdir(SCREENSHOT_DIR):
            if not _safe_file(name) or not name.lower().endswith(".png"):
                continue
            if name in protected_files:
                continue
            full = os.path.join(SCREENSHOT_DIR, name)
            if name not in kept_files and name.startswith(("applied_", "failed_", "preview_", "ai_", "bu_")):
                try:
                    os.remove(full)
                except OSError:
                    pass
            elif name not in kept_files and name.startswith("submit_"):
                try:
                    if now - os.path.getmtime(full) > 30 * 86400:
                        os.remove(full)
                except OSError:
                    pass
            elif name not in kept_files and name.startswith("apply_"):
                # Raw AI-applier screenshots are not map-managed; prune old ones.
                try:
                    if now - os.path.getmtime(full) > 7 * 86400:
                        os.remove(full)
                except OSError:
                    pass
    except OSError:
        pass
    return keep


def record_screenshot(job_url: str, src_path: str, keep_name_prefix: str = "applied",
                      alias_urls=None) -> str | None:
    """Copy ``src_path`` into ``screenshots/`` and associate it with ``job_url``.

    ``alias_urls`` maps additional URLs (e.g. the original aggregator link and
    its canonical ATS URL) to the same stored file without duplicating it.
    Returns the stored basename, or None when the source file is missing/invalid.
    """
    if not job_url or not src_path or not os.path.isfile(src_path):
        return None
    prefix = re.sub(r"[^a-z0-9]", "", str(keep_name_prefix).lower()) or "shot"
    digest = hashlib.sha1(str(job_url).encode("utf-8")).hexdigest()[:12]
    fname = f"{prefix}_{digest}.png"
    if not _safe_file(fname):
        return None
    try:
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        dest = os.path.join(SCREENSHOT_DIR, fname)
        tmp_dest = os.path.join(SCREENSHOT_DIR, f".{fname}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            shutil.copyfile(src_path, tmp_dest)
            os.chmod(tmp_dest, 0o644)
            os.replace(tmp_dest, dest)
        finally:
            if os.path.exists(tmp_dest):
                try:
                    os.remove(tmp_dest)
                except OSError:
                    pass
        with _LOCK:
            data = _load_map()
            ts = time.time()
            data[str(job_url)] = {"file": fname, "ts": ts}
            for _alias in (alias_urls or []):
                if _alias and str(_alias) != str(job_url):
                    data[str(_alias)] = {"file": fname, "ts": ts}
            try:
                data = _prune_map_unlocked(data, MAX_ENTRIES)
            except Exception:
                pass
            _write_map(data)
        return fname
    except Exception as exc:
        print(f"[Proof] Failed to record screenshot: {exc}")
        return None


def get_screenshot_filename(job_url: str) -> str | None:
    if not job_url:
        return None
    with _LOCK:
        data = _load_map()
    meta = data.get(str(job_url))
    fname = (meta or {}).get("file") if isinstance(meta, dict) else None
    if not _safe_file(fname):
        return None
    if not os.path.isfile(os.path.join(SCREENSHOT_DIR, fname)):
        return None
    return fname


def get_screenshot_url_for(job_url: str) -> str | None:
    fname = get_screenshot_filename(job_url)
    return f"/screenshots/{fname}" if fname else None


def prune_screenshots(max_entries: int = MAX_ENTRIES) -> int:
    with _LOCK:
        data = _load_map()
        before = len(data)
        data = _prune_map_unlocked(data, max_entries)
        _write_map(data)
        return before - len(data)
