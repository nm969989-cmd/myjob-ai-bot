"""Regression tests for the application lifecycle tracker and the CRM/follow-up fixes."""
import csv
import importlib
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

import application_tracker as tracker


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APPLICATION_TRACKER_FILE", raising=False)
    monkeypatch.delenv("FOLLOW_UP_CADENCE_DAYS", raising=False)
    return tmp_path


def _write_csv(rows):
    with open("applied_jobs_log.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Date", "Job Title", "URL", "Status", "Notes"])
        writer.writerows(rows)


def test_canonical_identity_dedupes_url_variants_and_mirrors(workdir):
    k1 = tracker.canonical_job_key(
        "https://www.linkedin.com/jobs/123/?utm_source=x&trk=y", "Software Engineer", "Acme Corp"
    )
    k2 = tracker.canonical_job_key(
        "https://acme.com/careers/software-engineer", "software engineer", "ACME CORP"
    )
    assert k1 == k2
    tracker.record_application("https://www.linkedin.com/jobs/123/?utm_source=x",
                               title="Software Engineer", company="Acme Corp")
    assert tracker.is_duplicate("https://www.linkedin.com/jobs/123",
                                title="Software Engineer", company="Acme Corp")
    assert tracker.is_duplicate("https://acme.com/careers/software-engineer",
                                "software engineer", "ACME CORP")
    assert not tracker.is_duplicate("https://acme.com/careers/data-engineer",
                                    "Data Engineer", "Acme Corp")


def test_url_normalization_and_shorteners(workdir):
    assert tracker.normalize_url("https://pdlink.in/3WqXzfU?utm_source=tg") == "pdlink.in/3WqXzfU"
    assert tracker.normalize_url("https://www.Example.com/job/1/?utm_source=x&b=2#frag") == "https://example.com/job/1?b=2"
    assert tracker.normalize_url("javascript:alert(1)") == ""
    assert tracker.source_bucket("https://www.linkedin.com/jobs/1") == "linkedin"
    assert tracker.source_bucket("Foundit India") == "foundit"


def test_status_history_preserves_original_status(workdir):
    tracker.record_application("https://example.com/job/1", title="Backend Dev", company="Acme")
    tracker.update_status(url="https://example.com/job/1", status="Interview", note="email")
    rec = tracker.get_application("https://example.com/job/1")
    assert rec["status"] == "interview"
    assert [h["status"] for h in rec["history"]] == ["applied", "interview"]
    assert rec["applied_at"]


def test_csv_migration_imports_applied_rows_and_legacy_followup(workdir):
    recent = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    _write_csv([
        [recent, "Dev", "https://example.com/a", "Applied", "Alerted to user (Direct apply)"],
        [recent, "QA", "https://example.com/b", "Skipped", "AI Rejected: not fit"],
        [recent, "Ops", "https://example.com/c", "Interview (Manually Updated)", "Interview"],
        ["2020-01-01 10:00:00", "Old", "https://example.com/d", "Applied", "Followed Up"],
    ])
    added = tracker.sync_from_csv()
    assert added == 3
    recs = {r["url"]: r for r in tracker.list_applications()}
    assert "https://example.com/b" not in recs
    assert recs["https://example.com/c"]["status"] == "interview"
    assert recs["https://example.com/d"]["follow_ups"]
    assert tracker.due_follow_ups() == []


def test_follow_up_cadence_and_csv_never_mutated(workdir):
    now = datetime(2026, 3, 10, 9, 0, tzinfo=tracker.IST)
    applied = now - timedelta(days=4)
    tracker.record_application("https://example.com/job/1", title="Dev", company="Acme", applied_at=applied)
    _write_csv([[applied.strftime("%Y-%m-%d %H:%M:%S"), "Dev", "https://example.com/job/1",
                 "Applied", "Alerted to user (Direct apply)"]])
    before = open("applied_jobs_log.csv", "rb").read()

    due = tracker.due_follow_ups(now=now)
    assert len(due) == 1 and due[0]["stage"] == 1

    bot = Mock()
    assert tracker.dispatch_follow_ups(bot, 123, now=now) == 1
    assert bot.send_message.call_count == 1
    assert open("applied_jobs_log.csv", "rb").read() == before
    assert tracker.due_follow_ups(now=now) == []

    due2 = tracker.due_follow_ups(now=now + timedelta(days=4))
    assert due2 and due2[0]["stage"] == 2

    tracker.update_status(url="https://example.com/job/1", status="interview")
    assert tracker.due_follow_ups(now=now + timedelta(days=30)) == []


def test_record_application_enriches_csv_migrated_title(workdir):
    recent = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    _write_csv([[recent, "Hiring Python Dev at Acme Corp", "https://example.com/job/1",
                 "Applied", "Alerted to user (Direct apply)"]])
    rec = tracker.record_application("https://example.com/job/1", title="Python Developer", company="Acme Corp")
    assert rec["title"] == "Python Developer"
    assert rec["company"] == "Acme Corp"
    assert rec["content_key"] == "acme corp|python developer"
    assert tracker.is_duplicate("https://acme.com/careers/python-developer", "Python Developer", "Acme Corp")


def test_funnel_and_source_quality(workdir):
    now = datetime(2026, 3, 10, tzinfo=tracker.IST)
    for url, title, company, source in (
        ("https://linkedin.com/jobs/1", "A", "Alpha", "LinkedIn"),
        ("https://linkedin.com/jobs/2", "B", "Beta", "LinkedIn"),
        ("https://foundit.in/job/3", "C", "Gamma", "Foundit"),
        ("https://foundit.in/job/4", "D", "Delta", "Foundit"),
    ):
        tracker.record_application(url, title=title, company=company, source=source, applied_at=now)
    tracker.update_status(url="https://linkedin.com/jobs/1", status="interview")
    tracker.update_status(url="https://linkedin.com/jobs/2", status="offer")
    tracker.update_status(url="https://foundit.in/job/3", status="rejected")
    tracker.update_status(url="https://foundit.in/job/4", status="rejected")

    funnel = tracker.funnel_stats()
    assert funnel["total"] == 4
    assert funnel["reached_interview"] == 2
    assert funnel["reached_offer"] == 1
    assert funnel["interview_rate"] == 50.0
    assert tracker.source_score("LinkedIn") > tracker.source_score("Foundit")
    assert tracker.source_score("UnknownBoard") == 0.5


def test_interview_parsing_ics_and_reminders(workdir):
    parsed = tracker.parse_interview_datetime("Your interview is on 24 December 2026 at 10:30 AM IST")
    assert parsed["date"] == "2026-12-24" and parsed["has_time"] is True
    date_only = tracker.parse_interview_datetime("Interview on 24 Dec 2026")
    assert date_only["has_time"] is False and date_only["at"] is None
    assert tracker.parse_interview_datetime("no date here") is None

    tracker.record_application("https://example.com/job/9", title="Backend", company="Acme")
    when = {"at": "2026-12-24T10:30:00+05:30", "date": "2026-12-24", "has_time": True}
    rec = tracker.record_interview(company="Acme", subject="Interview invitation", when=when)
    assert rec["status"] == "interview"
    ics = tracker.build_interview_ics(rec, rec["interviews"][-1])
    assert b"BEGIN:VEVENT" in ics
    for line in ics.decode("utf-8").split("\r\n"):
        assert len(line.encode("utf-8")) <= 75

    now = datetime(2026, 12, 23, 12, 0, tzinfo=tracker.IST)  # ~22.5h before
    due = tracker.due_interview_reminders(now=now)
    assert len(due) == 1 and due[0]["kind"] == "24h"
    bot = Mock()
    assert tracker.dispatch_interview_reminders(bot, 123, now=now) == 1
    assert tracker.due_interview_reminders(now=now) == []

    now2 = datetime(2026, 12, 24, 9, 45, tzinfo=tracker.IST)
    due2 = tracker.due_interview_reminders(now=now2)
    assert len(due2) == 1 and due2[0]["kind"] == "1h"


def test_outcome_skill_feedback(workdir):
    profile = {"skills": ["Python", "SQL"], "projects": [], "experience": "", "bio": ""}
    now = datetime(2026, 3, 10, tzinfo=tracker.IST)
    tracker.record_application("https://example.com/1", title="Dev", company="A",
                               jd_text="Required: Python, Kubernetes, Docker", applied_at=now)
    tracker.update_status(url="https://example.com/1", status="rejected")
    tracker.record_application("https://example.com/2", title="Dev", company="B",
                               jd_text="Required: Python, Kubernetes, SQL", applied_at=now)
    tracker.update_status(url="https://example.com/2", status="interview")
    feedback = tracker.outcome_skill_feedback(profile=profile)
    assert feedback["samples"] == 2
    assert any("Kubernetes" in s for s in feedback["suggestions"])


def test_analytics_report_includes_funnel_and_sources(workdir):
    from bot_optimizer import generate_market_analytics_report
    tracker.record_application("https://linkedin.com/jobs/1", title="Dev", company="Acme",
                               source="LinkedIn", jd_text="Required: Python, Docker")
    tracker.update_status(url="https://linkedin.com/jobs/1", status="interview")
    report = generate_market_analytics_report(".")
    assert "CAREER & MARKET INTELLIGENCE REPORT" in report
    assert "APPLICATION FUNNEL" in report
    assert "SOURCE QUALITY" in report


def test_mark_crm_preserves_csv_and_dashboard_shows_applied(workdir, monkeypatch):
    _write_csv([
        ["2026-03-01 10:00:00", "Backend Dev", "https://example.com/job/1", "Applied",
         "Alerted to user (Direct apply)"],
        ["2026-03-01 10:05:00", "BPO Role", "https://example.com/job/2", "Skipped",
         "AI Rejected: non-engineering"],
    ])
    tracker.sync_from_csv()

    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("NOTION_API_KEY", raising=False)
    module = importlib.import_module("main")
    monkeypatch.setattr(module, "DASHBOARD_TOKEN", "offline-admin")
    client = module.app.test_client()

    html = client.get("/?token=offline-admin").get_data(as_text=True)
    assert "✅ APPLIED" in html
    assert "⏭ SKIPPED" in html

    before = open("applied_jobs_log.csv", "rb").read()
    response = client.post("/api/mark_crm", headers={"X-Admin-Token": "offline-admin"},
                           json={"url": "https://example.com/job/1", "status": "Interview"})
    assert response.get_json()["status"] == "success"
    assert open("applied_jobs_log.csv", "rb").read() == before
    assert tracker.get_status("https://example.com/job/1") == "interview"

    html2 = client.get("/?token=offline-admin").get_data(as_text=True)
    assert "📞 INTERVIEW" in html2

    skipped = client.post("/api/mark_crm", headers={"X-Admin-Token": "offline-admin"},
                          json={"url": "https://example.com/job/2", "status": "Interview"})
    assert skipped.get_json()["status"] == "error"
