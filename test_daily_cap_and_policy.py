"""Tests for the daily volume cap and high-risk portal auto-submit policy."""
from __future__ import annotations

import csv
import importlib
from datetime import datetime, timedelta

import application_tracker as tracker
import instahyre_engine as ie


def _write_log(tmp_path, rows):
    path = tmp_path / "applied_jobs_log.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Job Title", "URL", "Status", "Notes"])
        for row in rows:
            w.writerow(row)
    return str(path)


def test_today_applications_counts_only_today_real_applications(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    today = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    rows = [
        (today, "A", "https://jobs.lever.co/acme/1", "Applied", ""),
        (today, "A dup", "https://jobs.lever.co/acme/1?utm=x", "Applied", ""),
        (today, "B", "https://jobs.lever.co/beta/2", "Interview", ""),
        (today, "C", "https://jobs.lever.co/gamma/3", "Skipped", ""),
        (today, "D", "https://jobs.lever.co/delta/4", "Failed", ""),
        (today, "E", "https://jobs.lever.co/eps/5", "Alerted", ""),
        (yesterday, "F", "https://jobs.lever.co/zeta/6", "Applied", ""),
    ]
    path = _write_log(tmp_path, rows)
    assert tracker.today_applications(path) == 2


def test_check_daily_cap_limits_and_disables(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    today = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    path = _write_log(tmp_path, [
        (today, "A", "https://jobs.lever.co/acme/1", "Applied", ""),
        (today, "B", "https://jobs.lever.co/beta/2", "Applied", ""),
    ])

    monkeypatch.setenv("DAILY_APPLY_CAP", "2")
    monkeypatch.setenv("DAILY_APPLY_CAP_ENABLED", "1")
    ok, reason = tracker.check_daily_cap(csv_path=path)
    assert not ok and "Daily application cap reached" in reason

    monkeypatch.setenv("DAILY_APPLY_CAP", "0")
    assert tracker.check_daily_cap(csv_path=path) == (True, "")

    monkeypatch.setenv("DAILY_APPLY_CAP", "2")
    monkeypatch.setenv("DAILY_APPLY_CAP_ENABLED", "0")
    assert tracker.check_daily_cap(csv_path=path) == (True, "")


def test_main_cap_check_enforces_daily_cap_and_force_bypasses(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MYJOB_SKIP_BG_WORKERS", "1")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    monkeypatch.setenv("DAILY_APPLY_CAP_ENABLED", "1")
    monkeypatch.setenv("DAILY_APPLY_CAP", "1")
    today = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _write_log(tmp_path, [(today, "A", "https://jobs.lever.co/acme/1", "Applied", "")])

    main = importlib.import_module("main")
    url = "https://job-boards.greenhouse.io/databricks/jobs/9"
    ok, reason = main._cap_check_url_and_canonical(url)
    assert not ok and "Daily application cap" in reason
    assert main._cap_check_url_and_canonical(url, force=True) == (True, "")


def test_auto_apply_domain_policy(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MYJOB_SKIP_BG_WORKERS", "1")
    monkeypatch.delenv("AUTO_APPLY_BLOCKED_DOMAINS", raising=False)
    main = importlib.import_module("main")

    blocked = [
        "https://www.linkedin.com/jobs/view/1",
        "https://www.naukri.com/job-listings/x",
        "https://sub.instahyre.com/opportunity/1",
    ]
    for url in blocked:
        ok, reason = main._auto_apply_domain_allowed(url)
        assert not ok and "Manual apply required" in reason
        assert main._auto_apply_domain_allowed(url, force=True) == (True, "")

    allowed = [
        "https://job-boards.greenhouse.io/databricks/jobs/1",
        "https://notlinkedin.com/careers/1",
    ]
    for url in allowed:
        assert main._auto_apply_domain_allowed(url) == (True, "")

    monkeypatch.setenv("AUTO_APPLY_BLOCKED_DOMAINS", "jobs.acme.com")
    assert not main._auto_apply_domain_allowed("https://jobs.acme.com/apply/1")[0]
    assert main._auto_apply_domain_allowed("https://www.linkedin.com/jobs/view/1")[0]

    monkeypatch.setenv("AUTO_APPLY_BLOCKED_DOMAINS", "")
    assert main._auto_apply_domain_allowed("https://www.linkedin.com/jobs/view/1")[0]


def test_instahyre_guard_honors_daily_cap(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APPLY_APPROVAL_REQUIRED", "0")
    monkeypatch.setenv("COMPANY_CAP_ENABLED", "0")
    monkeypatch.setenv("DAILY_APPLY_CAP_ENABLED", "1")
    monkeypatch.setenv("DAILY_APPLY_CAP", "1")
    today = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _write_log(tmp_path, [(today, "A", "https://jobs.lever.co/acme/1", "Applied", "")])

    allowed, reason = ie._default_instahyre_guard(
        "https://www.instahyre.com/opportunity/2", "Dev", "Acme")
    assert not allowed and "Daily application cap" in reason
