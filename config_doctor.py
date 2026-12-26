"""Startup configuration doctor.

Reports which optional safety/feature switches are actually configured in the
running environment, so "dormant" features (ATS feed with no boards, AI applier
without a Gemini key, approval gate off, ...) are visible instead of silent.

Usage::

    python3 config_doctor.py              # human-readable table
    python3 config_doctor.py --json       # machine-readable report
    python3 config_doctor.py --suggest-env  # .env lines to enable missing pieces

No secret values are ever returned or printed — only "set"/"unset" state.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
from typing import Any

_TRUTHY = ("1", "true", "yes", "on")


def _is_set(name: str) -> bool:
    return bool((os.getenv(name) or "").strip())


def _flag(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in _TRUTHY


def _ats_boards_configured() -> tuple[bool, int]:
    """Return (configured, board_count) from env or the JSON file."""
    inline = (os.getenv("ATS_BOARDS") or "").strip()
    if inline:
        boards = [b for b in inline.replace(";", ",").split(",") if b.strip()]
        return bool(boards), len(boards)
    path = (os.getenv("ATS_BOARDS_FILE") or "ats_boards.json").strip()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data = data.get("boards", [])
            if isinstance(data, list):
                return bool(data), len(data)
        except Exception:
            return False, 0
    return False, 0


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _feature(fid: str, label: str, status: str, detail: str, fix: str = "") -> dict[str, str]:
    return {"id": fid, "label": label, "status": status, "detail": detail, "fix": fix}


def build_report() -> dict[str, Any]:
    """Build the configuration report. Never includes secret values."""
    features: list[dict[str, str]] = []

    # Dashboard auth (required — server refuses to serve without it)
    if _is_set("DASHBOARD_TOKEN"):
        features.append(_feature("dashboard", "Dashboard auth", "ok",
                                 "DASHBOARD_TOKEN is set"))
    else:
        features.append(_feature(
            "dashboard", "Dashboard auth", "error",
            "DASHBOARD_TOKEN is unset — all dashboard routes return 503",
            "Set DASHBOARD_TOKEN to a long random string in .env",
        ))

    # Telegram bot
    if _is_set("TELEGRAM_TOKEN") and _is_set("TELEGRAM_CHAT_ID"):
        features.append(_feature("telegram", "Telegram bot", "ok",
                                 "token and chat id are set"))
    else:
        missing = [n for n in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID") if not _is_set(n)]
        features.append(_feature(
            "telegram", "Telegram bot", "warn",
            "missing " + ", ".join(missing),
            "Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID to receive alerts/approvals",
        ))

    # LLM providers
    if _is_set("GEMINI_API_KEY") or _is_set("GROQ_API_KEY"):
        providers = [n for n in ("GEMINI_API_KEY", "GROQ_API_KEY") if _is_set(n)]
        features.append(_feature("llm", "LLM providers", "ok",
                                 "configured: " + ", ".join(providers)))
    else:
        features.append(_feature(
            "llm", "LLM providers", "warn",
            "neither GEMINI_API_KEY nor GROQ_API_KEY is set",
            "Set GEMINI_API_KEY (preferred) for form mapping and the AI applier",
        ))

    # ATS direct-board feed
    if not _flag("ATS_FEED_ENABLED", True):
        features.append(_feature("ats_feed", "ATS board feed", "off",
                                 "ATS_FEED_ENABLED=0"))
    else:
        configured, count = _ats_boards_configured()
        if configured:
            features.append(_feature("ats_feed", "ATS board feed", "ok",
                                     f"{count} board(s) configured"))
        else:
            features.append(_feature(
                "ats_feed", "ATS board feed", "warn",
                "enabled but no boards configured — worker polls nothing",
                "Set ATS_BOARDS=greenhouse:databricks|anthropic,lever:binance "
                "or copy ats_boards.example.json -> ats_boards.json",
            ))

    # Per-company cap
    if _flag("COMPANY_CAP_ENABLED", True):
        max_apps = (os.getenv("COMPANY_CAP_MAX") or "2").strip()
        days = (os.getenv("COMPANY_CAP_DAYS") or "7").strip()
        features.append(_feature("company_cap", "Company cap", "ok",
                                 f"max {max_apps} per company / {days} days"))
    else:
        features.append(_feature(
            "company_cap", "Company cap", "warn",
            "COMPANY_CAP_ENABLED=0 — duplicate applications are not limited",
            "Set COMPANY_CAP_ENABLED=1",
        ))

    # Overall daily application volume cap
    if _flag("DAILY_APPLY_CAP_ENABLED", True) and (os.getenv("DAILY_APPLY_CAP") or "25").strip() not in ("0", ""):
        limit = (os.getenv("DAILY_APPLY_CAP") or "25").strip()
        features.append(_feature("daily_cap", "Daily apply cap", "ok",
                                 f"max {limit} applications per day"))
    else:
        features.append(_feature(
            "daily_cap", "Daily apply cap", "warn",
            "no overall daily application limit is active",
            "Set DAILY_APPLY_CAP_ENABLED=1 and DAILY_APPLY_CAP=25",
        ))

    # High-risk portal auto-submit policy
    if "AUTO_APPLY_BLOCKED_DOMAINS" in os.environ:
        blocked = os.getenv("AUTO_APPLY_BLOCKED_DOMAINS", "")
        count = len([d for d in blocked.split(",") if d.strip()])
    else:
        blocked = "linkedin.com,naukri.com,instahyre.com,foundit.in,glassdoor.com"
        count = 5
    if count:
        features.append(_feature("apply_policy", "Auto-apply domain policy", "ok",
                                 f"{count} portal(s) require manual apply"))
    else:
        features.append(_feature(
            "apply_policy", "Auto-apply domain policy", "warn",
            "auto-apply blocked list is empty — bot may submit on any portal",
            "Set AUTO_APPLY_BLOCKED_DOMAINS=linkedin.com,naukri.com,instahyre.com",
        ))

    # Pre-submit approval
    if _flag("APPLY_APPROVAL_REQUIRED", False):
        timeout = (os.getenv("APPLY_APPROVAL_TIMEOUT") or "180").strip()
        features.append(_feature("apply_approval", "Pre-submit approval", "ok",
                                 f"approval required before Submit (timeout {timeout}s)"))
    else:
        features.append(_feature(
            "apply_approval", "Pre-submit approval", "warn",
            "APPLY_APPROVAL_REQUIRED=0 — applications submit without review",
            "Set APPLY_APPROVAL_REQUIRED=1 to review filled forms before Submit",
        ))

    # Browser-use AI applier
    bu_installed = _has_module("browser_use")
    bu_dry = _flag("BROWSER_USE_DRY_RUN", True)
    if not bu_installed:
        features.append(_feature(
            "browser_use", "AI browser applier", "off",
            "browser-use package is not installed",
            "Run scripts/setup_applier.sh to install browser-use + Chromium",
        ))
    elif not _is_set("GEMINI_API_KEY"):
        features.append(_feature(
            "browser_use", "AI browser applier", "warn",
            "browser-use installed but GEMINI_API_KEY is unset",
            "Set GEMINI_API_KEY",
        ))
    elif bu_dry:
        features.append(_feature(
            "browser_use", "AI browser applier", "ok",
            "installed; dry-run ON (fills forms, never clicks final Submit)",
            "Set BROWSER_USE_DRY_RUN=0 only after reviewing dry-run output",
        ))
    else:
        features.append(_feature(
            "browser_use", "AI browser applier", "ok",
            "installed; live submission enabled",
        ))

    # Instahyre engine
    if _is_set("INSTAHYRE_EMAIL") and _is_set("INSTAHYRE_PASSWORD"):
        features.append(_feature("instahyre", "Instahyre engine", "ok",
                                 "INSTAHYRE_EMAIL and INSTAHYRE_PASSWORD are set"))
    elif _is_set("INSTAHYRE_EMAIL"):
        features.append(_feature(
            "instahyre", "Instahyre engine", "warn",
            "INSTAHYRE_EMAIL set but INSTAHYRE_PASSWORD unset",
            "Set INSTAHYRE_PASSWORD or run /instahyre email | password",
        ))
    else:
        features.append(_feature(
            "instahyre", "Instahyre engine", "off",
            "not configured (use /instahyre email | password to run on demand)",
        ))

    # Retry worker
    if _flag("AUTO_RETRY_ENABLED", True):
        features.append(_feature("retry_worker", "Retry worker", "ok", "enabled"))
    else:
        features.append(_feature("retry_worker", "Retry worker", "off",
                                 "AUTO_RETRY_ENABLED=0"))

    summary = {"ok": 0, "warn": 0, "off": 0, "error": 0}
    for f in features:
        summary[f["status"]] = summary.get(f["status"], 0) + 1
    return {
        "generated_at": int(time.time()),
        "summary": summary,
        "features": features,
        "warnings": [f["id"] for f in features if f["status"] in ("warn", "error")],
    }


def suggest_env() -> list[str]:
    """Return .env lines for the switches that are currently unset/dormant."""
    lines: list[str] = []
    if not _is_set("DASHBOARD_TOKEN"):
        lines.append("DASHBOARD_TOKEN=")
    if not _is_set("TELEGRAM_TOKEN"):
        lines.append("TELEGRAM_TOKEN=")
    if not _is_set("TELEGRAM_CHAT_ID"):
        lines.append("TELEGRAM_CHAT_ID=")
    if not _is_set("GEMINI_API_KEY"):
        lines.append("GEMINI_API_KEY=")
    configured, _ = _ats_boards_configured()
    if _flag("ATS_FEED_ENABLED", True) and not configured:
        lines.append("ATS_BOARDS=greenhouse:databricks|anthropic,lever:binance,ashby:linear")
    if not _flag("COMPANY_CAP_ENABLED", True):
        lines.append("COMPANY_CAP_ENABLED=1")
    if _flag("DAILY_APPLY_CAP_ENABLED", True) and not _is_set("DAILY_APPLY_CAP"):
        lines.append("DAILY_APPLY_CAP=25")
    if "AUTO_APPLY_BLOCKED_DOMAINS" not in os.environ:
        lines.append("AUTO_APPLY_BLOCKED_DOMAINS=linkedin.com,naukri.com,"
                     "instahyre.com,foundit.in,glassdoor.com")
    if not _flag("APPLY_APPROVAL_REQUIRED", False):
        lines.append("APPLY_APPROVAL_REQUIRED=1")
    if not _flag("BROWSER_USE_DRY_RUN", True):
        lines.append("BROWSER_USE_DRY_RUN=1")
    if not _is_set("INSTAHYRE_EMAIL"):
        lines.append("INSTAHYRE_EMAIL=")
    return lines


def log_startup_report() -> dict[str, Any]:
    """Log a compact one-line-per-warning summary at worker startup."""
    try:
        report = build_report()
    except Exception as exc:  # never block startup on the doctor
        print(f"[ConfigDoctor] skipped: {str(exc)[:120]}")
        return {"summary": {}, "features": [], "warnings": []}
    warn = [f for f in report["features"] if f["status"] in ("warn", "error")]
    if warn:
        print(f"[ConfigDoctor] {len(warn)} feature(s) need attention "
              f"(run `python3 config_doctor.py` or GET /api/config_doctor):")
        for f in warn:
            print(f"  - {f['label']}: {f['detail']}")
    else:
        print("[ConfigDoctor] All feature flags look healthy.")
    return report


def _render_table(report: dict[str, Any]) -> str:
    lines = ["Feature              Status  Detail"]
    lines.append("-" * 72)
    for f in report["features"]:
        lines.append(f"{f['label']:<20} {f['status'].upper():<7} {f['detail']}")
        if f.get("fix") and f["status"] in ("warn", "error"):
            lines.append(f"{'':<20} {'':<7} -> {f['fix']}")
    s = report["summary"]
    lines.append("-" * 72)
    lines.append(f"Summary: {s.get('ok', 0)} ok, {s.get('warn', 0)} warn, "
                 f"{s.get('off', 0)} off, {s.get('error', 0)} error")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report feature-flag configuration health")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--suggest-env", action="store_true",
                        help="print .env lines for missing switches")
    args = parser.parse_args(argv)

    if args.suggest_env:
        for line in suggest_env():
            print(line)
        return 0
    report = build_report()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_render_table(report))
    return 1 if report["summary"].get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
