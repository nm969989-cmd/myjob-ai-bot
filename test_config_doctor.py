"""Tests for the configuration doctor (dormant feature-flag visibility)."""
from __future__ import annotations

import importlib
import json

import pytest

import config_doctor


def _clean_env(monkeypatch):
    for key in (
        "DASHBOARD_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID",
        "GEMINI_API_KEY", "GROQ_API_KEY", "ATS_FEED_ENABLED", "ATS_BOARDS",
        "ATS_BOARDS_FILE", "COMPANY_CAP_ENABLED", "APPLY_APPROVAL_REQUIRED",
        "BROWSER_USE_DRY_RUN", "INSTAHYRE_EMAIL", "INSTAHYRE_PASSWORD",
        "AUTO_RETRY_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)


def _status(report, fid):
    return next(f for f in report["features"] if f["id"] == fid)["status"]


def test_report_flags_dormant_features(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _clean_env(monkeypatch)
    report = config_doctor.build_report()

    assert _status(report, "dashboard") == "error"
    assert _status(report, "ats_feed") == "warn"
    assert _status(report, "apply_approval") == "warn"
    assert _status(report, "telegram") == "warn"
    assert _status(report, "llm") == "warn"
    assert _status(report, "company_cap") == "ok"
    assert _status(report, "retry_worker") == "ok"
    assert "dashboard" in report["warnings"]
    assert "ats_feed" in report["warnings"]


def test_report_ok_when_flags_configured(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _clean_env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TOKEN", "super-secret-token-value")
    monkeypatch.setenv("TELEGRAM_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    monkeypatch.setenv("ATS_BOARDS", "greenhouse:databricks|anthropic,lever:binance")
    monkeypatch.setenv("APPLY_APPROVAL_REQUIRED", "1")
    monkeypatch.setenv("INSTAHYRE_EMAIL", "a@b.c")
    monkeypatch.setenv("INSTAHYRE_PASSWORD", "pw")

    report = config_doctor.build_report()
    assert _status(report, "dashboard") == "ok"
    assert _status(report, "telegram") == "ok"
    assert _status(report, "llm") == "ok"
    assert _status(report, "ats_feed") == "ok"
    assert _status(report, "apply_approval") == "ok"
    assert _status(report, "instahyre") == "ok"

    # Secret values must never be serialized into the report.
    blob = json.dumps(report)
    for secret in ("super-secret-token-value", "gem-key", "123:abc", "pw"):
        assert secret not in blob


def test_ats_boards_file_counts_boards(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _clean_env(monkeypatch)
    (tmp_path / "ats_boards.json").write_text(json.dumps([
        {"ats_type": "greenhouse", "slug": "databricks"},
    ]), encoding="utf-8")
    report = config_doctor.build_report()
    feed = next(f for f in report["features"] if f["id"] == "ats_feed")
    assert feed["status"] == "ok"
    assert "1 board" in feed["detail"]


def test_suggest_env_lists_missing_switches(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _clean_env(monkeypatch)
    lines = config_doctor.suggest_env()
    joined = "\n".join(lines)
    assert "DASHBOARD_TOKEN=" in joined
    assert "GEMINI_API_KEY=" in joined
    assert "APPLY_APPROVAL_REQUIRED=1" in joined
    assert "ATS_BOARDS=" in joined


def test_cli_json_and_suggest_env(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    _clean_env(monkeypatch)
    assert config_doctor.main(["--json"]) == 1  # dashboard error
    data = json.loads(capsys.readouterr().out)
    assert "features" in data and "summary" in data

    assert config_doctor.main(["--suggest-env"]) == 0
    out = capsys.readouterr().out
    assert "DASHBOARD_TOKEN=" in out


def test_route_requires_auth_and_reports(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MYJOB_SKIP_BG_WORKERS", "1")
    _clean_env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TOKEN", "offline-admin")
    module = importlib.import_module("main")
    monkeypatch.setattr(module, "DASHBOARD_TOKEN", "offline-admin")
    client = module.app.test_client()

    assert client.get("/api/config_doctor").status_code == 401
    resp = client.get("/api/config_doctor", headers={"X-Admin-Token": "offline-admin"})
    assert resp.status_code == 200
    body = resp.get_json()
    ids = {f["id"] for f in body["features"]}
    assert {"dashboard", "ats_feed", "apply_approval", "browser_use"} <= ids
    assert resp.headers["Cache-Control"] == "no-store"
