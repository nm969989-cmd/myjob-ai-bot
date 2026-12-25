# -*- coding: utf-8 -*-
"""
GitHub Actions Cloud Runner — High-Speed 100% Cloud Job Engine.
Optimized for GitHub Actions execution with intelligent timeouts, multi-platform radar,
channel scraper, auto-applying via Playwright, and real-time Telegram status reports.
"""
import os
import sys
import time
import json
import random
from datetime import datetime
from dotenv import load_dotenv

# Mark script start time
START_TIME = time.time()
# 25-minute execution budget for twice-daily runs (11:00 AM & 7:00 PM IST).
# Ends gracefully before the workflow's 30-minute hard timeout.
MAX_EXECUTION_SECONDS = 25 * 60

# Ensure environment is loaded
# override=False: a real environment variable (CI secret) must always win over a
# stray local .env file, otherwise a developer's checkout silently shadows prod.
load_dotenv(override=False)


def _import_main_module():
    """Import main without spawning background apply/retry/ATS worker threads.

    The flag is scoped strictly to main's one-time module import and then restored
    so callers (and test suites) never inherit MYJOB_SKIP_BG_WORKERS.
    """
    prev = os.environ.get("MYJOB_SKIP_BG_WORKERS")
    os.environ["MYJOB_SKIP_BG_WORKERS"] = "1"
    try:
        import main
        return main
    finally:
        if prev is None:
            os.environ.pop("MYJOB_SKIP_BG_WORKERS", None)
        else:
            os.environ["MYJOB_SKIP_BG_WORKERS"] = prev

# Ensure UTF-8 output
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

print("=" * 60)
print(f"🚀 GITHUB ACTIONS CLOUD RUNNER — {datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")
print("=" * 60)

import telebot
from job_radar import run_radar, escape_md
from job_discovery import PRIORITY_LABEL, priority_city, source_lines

# Load credentials with smart sanitization
_raw_token = os.getenv("TELEGRAM_TOKEN", os.getenv("TELEGRAM_BOT_TOKEN", ""))
token = str(_raw_token).strip().strip('"').strip("'")
if token.lower().startswith("bot"):
    token = token[3:]

_raw_chat = os.getenv("TELEGRAM_CHAT_ID", "")
chat_id = str(_raw_chat).strip().strip('"').strip("'")
if not chat_id and os.path.exists("chat_id.json"):
    try:
        with open("chat_id.json", "r") as f:
            data = json.load(f)
            chat_id = str(data.get("chat_id", "")).strip()
    except Exception:
        pass

bot = telebot.TeleBot(token, parse_mode=None) if token else None

# Telegram flood-control resilience: retry with backoff on 429s instead of dropping alerts
# (main.py only sets this in local bot mode, so it must be set for the cloud path too)
from telebot import apihelper
apihelper.MAX_RETRIES = 5
apihelper.RETRY_TIMEOUT = 2

radar_jobs_count = 0
radar_alerts_sent = 0
tn_alerts_sent = 0
channels_scanned = 0
channel_jobs_found = 0
channel_attempts = 0
follow_up_count = 0
new_radar_jobs = []
step_errors = []  # Tracks silent failures so the status report can never hide a broken stage
stage_times = {}  # Per-stage duration breakdown for the status report
stage_notes = []  # Non-fatal operational notes (budget skips, partial runs)


def _send_status_summary(bot_obj, chat_id_value, status_msg):
    """Send the cycle summary with Markdown, falling back to plain text on 400 parse errors.

    Scraped/dynamic strings occasionally defeat lightweight escaping; a rejected
    summary format must never fail an otherwise healthy cloud run. If delivery
    itself fails (network, bot blocked, bad token), the exception propagates so
    run_cloud still reports a real Status delivery failure.
    """
    try:
        return bot_obj.send_message(
            chat_id_value, status_msg, parse_mode="Markdown", disable_web_page_preview=True
        )
    except Exception as first_err:
        print(f"[StatusSummary] Markdown delivery failed ({first_err}); retrying as plain text.")
        return bot_obj.send_message(
            chat_id_value, status_msg, parse_mode=None, disable_web_page_preview=True
        )

def run_cloud():
    global radar_jobs_count, radar_alerts_sent, tn_alerts_sent
    global channels_scanned, channel_jobs_found, channel_attempts
    global follow_up_count, new_radar_jobs, step_errors, stage_times, stage_notes

    if not bot or not chat_id:
        print("ERROR: Cloud delivery requires TELEGRAM_TOKEN and TELEGRAM_CHAT_ID.")
        return 2

    # Send preferred-city discoveries before long channel scans can consume the budget.
    print(f'\n🌟 [0/3] Automatic priority-city search: {PRIORITY_LABEL}')
    try:
        if bot and chat_id:
            from job_radar import dispatch_tamil_nadu_alerts
            _tn_start = time.time()
            sent = dispatch_tamil_nadu_alerts(bot=bot, chat_id=chat_id, limit=6, force_refresh=True, only_unseen=True)
            tn_alerts_sent = int(sent) if isinstance(sent, (int, float)) else 0
            stage_times['priority_city_search'] = int(time.time() - _tn_start)
            print(f'✅ Automatic regional search finished. Telegram alerts sent: {tn_alerts_sent}')
        else:
            step_errors.append('Automatic search requires TELEGRAM_TOKEN and TELEGRAM_CHAT_ID secrets')
    except Exception as tn_auto_err:
        step_errors.append(f'Priority-city search: {tn_auto_err}')
        print(f'⚠️ Automatic priority-city search error: {tn_auto_err}')

    # -------------------------------------------------------------
    # STEP 1: Telegram Channel Scrape & Direct Link Extraction
    # -------------------------------------------------------------
    # Channels follow the priority search; reserve runway for radar and reporting.
    print("\n📢 [1/3] Scraping Telegram Channels & Extracting Direct Links...")
    try:
        _m = _import_main_module()
        scrape_single_channel, load_applied_jobs, TARGET_CHANNELS = _m.scrape_single_channel, _m.load_applied_jobs, _m.TARGET_CHANNELS

        applied_jobs = load_applied_jobs()
        priority_channels = ["KickCharm", "OffCampusJobs4u", "Freshershunt", "fresheroffcampus", "JobSkull", "Foundthejob", "chennaijobsofficial", "tech_jobs_india", "freshersvoice", "engineering_jobs_india", "placementjobs", "DailyJobs4You", "jobopenings_india"]

        # Shuffle priority channels so no single slow channel blocks others
        random.shuffle(priority_channels)
        raw_env_channels = os.getenv("TARGET_CHANNEL", "")
        env_channels = [c.strip().replace("@", "") for c in raw_env_channels.split(",") if c.strip()]
        channels_to_scan = list(dict.fromkeys(priority_channels + env_channels + list(TARGET_CHANNELS)))

        channel_deadline = START_TIME + (MAX_EXECUTION_SECONDS - 5 * 60)
        _stage_start = time.time()
        for ch in channels_to_scan:
            if time.time() > channel_deadline:
                print(f"⏱️ Channel deadline reached ({int(time.time() - START_TIME)}s). Concluding channel scans gracefully.")
                stage_notes.append("Channel scan hit deadline")
                break

            if ch:
                clean_ch = ch.replace("@", "").strip()
                print(f"  🔍 Checking @{clean_ch}...")
                try:
                    found, attempts = scrape_single_channel(clean_ch, applied_jobs, chat_id, max_jobs=2)
                    channels_scanned += 1
                    channel_jobs_found += (found or 0)
                    channel_attempts += (attempts or 0)
                except Exception as ch_err:
                    stage_notes.append(f"Channel @{clean_ch} unavailable")
                    print(f"  ⚠️ Error scanning @{clean_ch}: {ch_err}")
        stage_times["channels"] = int(time.time() - _stage_start)
    except Exception as e:
        step_errors.append(f"Channel stage: {e}")
        print(f"⚠️ Channel Scraper error: {e}")

    # -------------------------------------------------------------
    # STEP 2: Multi-Platform Job Radar Scan & Direct Telegram Dispatch
    # -------------------------------------------------------------
    print("\n📡 [2/3] Running Multi-Platform Job Radar...")
    try:
        if MAX_EXECUTION_SECONDS - (time.time() - START_TIME) < 150:
            stage_notes.append("Radar skipped (time budget)")
            print("⏱️ Less than 2.5 min of budget left — skipping radar this cycle.")
        else:
            _m = _import_main_module()
            load_applied_jobs, save_applied_job, load_profile = _m.load_applied_jobs, _m.save_applied_job, _m.load_profile
            from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
            import html
            import urllib.parse

            applied_jobs = load_applied_jobs()
            profile = load_profile()

            _stage_start = time.time()
            new_radar_jobs = run_radar() or []
            stage_times["radar_scan"] = int(time.time() - _stage_start)
            radar_jobs_count = len(new_radar_jobs)
            print(f"✅ Job Radar scan finished. Found {radar_jobs_count} new opportunities.")

            # Dispatch top fresh radar opportunities directly to Telegram
            if new_radar_jobs and bot and chat_id:
                print("🚀 Dispatching top verified Radar opportunities to Telegram...")
                _stage_start = time.time()
                for job in new_radar_jobs:
                    if radar_alerts_sent >= 5:  # Send up to 5 top fresh opportunities per cycle
                        break
                    # Keep runway for follow-ups + status report (never die mid-send)
                    if MAX_EXECUTION_SECONDS - (time.time() - START_TIME) < 90:
                        stage_notes.append(f"Radar dispatch cut short ({radar_alerts_sent}/5)")
                        print("⏱️ Budget runway low — stopping radar dispatch.")
                        break
                    j_link = job.get("link") or job.get("raw_link")
                    if not j_link or j_link in applied_jobs:
                        continue

                    try:
                        _m = _import_main_module()
                        unwrapped = _m.bypass_blog_redirect(j_link)
                        if unwrapped:
                            j_link = unwrapped
                    except Exception:
                        pass

                    j_title = str(job.get("title", "Software Engineer")).strip()
                    j_company = str(job.get("company", "Verified Company")).strip()
                    j_location = str(job.get("location", "India (PAN India)")).strip()
                    j_source = str(job.get("source", "Multi-Platform Radar")).strip()
                    is_tn = job.get("is_tamil_nadu", False)

                    banner = '⭐ <b>PREFERRED CITY MATCH</b> 🇮🇳' if priority_city(j_location) else ('🌟 <b>TAMIL NADU MATCH</b> 🇮🇳' if is_tn else '📡 <b>RADAR MATCH</b> 🇮🇳')

                    share_text = urllib.parse.quote(f"🚀 Job Alert: {j_company} - {j_title}\nApply Link: {j_link}")
                    share_url = f"https://t.me/share/url?url={urllib.parse.quote(j_link)}&text={share_text}"

                    j_batch = str(job.get("batch", "")).strip()
                    j_exp = str(job.get("experience", "")).strip()
                    j_sal = str(job.get("salary", "")).strip()

                    meta_lines = []
                    if j_batch:
                        meta_lines.append(f"🎓 <b>Batch:</b> {html.escape(j_batch)}")
                    if j_exp:
                        meta_lines.append(f"💼 <b>Experience:</b> {html.escape(j_exp)}")
                    if j_sal:
                        meta_lines.append(f"💰 <b>Salary:</b> {html.escape(j_sal)}")
                    meta_block = "\n".join(meta_lines) + "\n" if meta_lines else ""

                    card = (
                        f"{banner}\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"🏢 <b>{html.escape(j_company)}</b> • <i>{html.escape(j_title)}</i>\n\n"
                        f"📍 <b>Location:</b> {html.escape(j_location)}\n"
                        f"{meta_block}"
                        f"{source_lines(job)}\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━"
                    )

                    kb = InlineKeyboardMarkup()
                    kb.row(
                        InlineKeyboardButton("🔗 Open listing / Apply", url=j_link)
                    )
                    kb.row(
                        InlineKeyboardButton("📤 Share Alert", url=share_url)
                    )

                    try:
                        bot.send_message(chat_id, card, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
                        applied_jobs.add(j_link)
                        save_applied_job(j_link)
                        radar_alerts_sent += 1
                        print(f"  [Radar Alert Sent] {j_company} - {j_title}")
                        time.sleep(1.5)
                    except Exception as send_err:
                        step_errors.append(f"Radar delivery: {send_err}")
                        print(f"  ⚠️ Failed to send radar job: {send_err}")
                stage_times["radar_send"] = int(time.time() - _stage_start)
    except Exception as e:
        step_errors.append(f"Radar stage: {e}")
        print(f"⚠️ Radar Scan error: {e}")


    # -------------------------------------------------------------
    # STEP 2C: Automated Weekend Walk-In Tracker Dispatch (Once per day)
    # -------------------------------------------------------------
    try:
        if bot and chat_id:
            from bot_optimizer import dispatch_walkin_alerts
            print("🚶‍♂️ [Cloud Runner] Automatically checking Weekend Walk-In Drives...")
            dispatch_walkin_alerts(bot=bot, chat_id=chat_id, once_per_day=True, limit=5)
    except Exception as walkin_auto_err:
        step_errors.append(f"Walk-in dispatch: {walkin_auto_err}")
        print(f"⚠️ Automated Walk-In dispatch error: {walkin_auto_err}")

    # -------------------------------------------------------------
    # STEP 3: Follow-up cadence (day 3 / 7 / 14, configurable)
    # -------------------------------------------------------------
    print("\n👻 [3/3] Checking follow-up cadence...")
    try:
        if chat_id:
            from application_tracker import dispatch_follow_ups
            follow_up_count = dispatch_follow_ups(bot, chat_id)
    except Exception as e:
        step_errors.append(f"Follow-up stage: {e}")
        print(f"⚠️ Follow-up check error: {e}")

    # -------------------------------------------------------------
    # STEP 4: Cloud Status Update to Telegram (Always sent!)
    # -------------------------------------------------------------
    total_elapsed = int(time.time() - START_TIME)
    print(f"\n📊 Cycle summary: Duration={total_elapsed}s, Channels={channels_scanned} ({channel_jobs_found} alerts), Radar={radar_jobs_count} ({radar_alerts_sent} alerts)")

    try:
        tn_found = 0
        if os.path.exists("tn_jobs_cache.json"):
            try:
                with open("tn_jobs_cache.json", "r", encoding="utf-8") as f:
                    tn_found = json.load(f).get("total", 0)
            except Exception:
                pass
        if not tn_found and new_radar_jobs:
            tn_found = sum(1 for j in new_radar_jobs if j.get('is_tamil_nadu', False))

        if step_errors:
            health_line = f"🔴 *Engine Health: {len(step_errors)} stage error(s)*\n"
            health_line += "\n".join(f"⚠️ {escape_md(str(e)[:90])}" for e in step_errors[:3]) + "\n"
        else:
            health_line = "🟢 *Engine Health: All stages OK*\n"
        if stage_notes:
            health_line += "📝 " + escape_md(" | ".join(stage_notes)) + "\n"
        breakdown = " • ".join(f"{escape_md(k)} {v}s" for k, v in stage_times.items())
        duration_line = f"⏱️ Duration: *{total_elapsed}s*"
        if breakdown:
            duration_line += f" (_{breakdown}_)"
        duration_line += "\n"
        status_msg = (
            f"☁️ *GitHub Actions Cloud Cycle Complete*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🕒 Time: {datetime.now().strftime('%d %b %Y, %I:%M %p UTC')}\n"
            f"{duration_line}"
            f"📢 Channels Scanned: *{channels_scanned}*\n"
            f"🚀 Direct Channel Alerts Sent: *{channel_jobs_found}*\n"
            f"📡 Radar Jobs (India): *{radar_jobs_count}* (_{radar_alerts_sent} alerts sent_)\n"
            f"🌟 Regional Listings: *{tn_found}* available (_{tn_alerts_sent} automatic alerts sent_)\n"
            f"⭐ Priority: {escape_md(PRIORITY_LABEL)}\n"
            "⏰ Scheduled GitHub searches: 11 AM & 7 PM IST\n"
            f"👻 Follow-ups Sent: *{follow_up_count}*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{health_line}"
            f"🟢 _Search & Direct Link Extraction Mode Active_"
        )
        if bot and chat_id:
            _send_status_summary(bot, chat_id, status_msg)
            print("✅ Status summary sent to Telegram.")
    except Exception as e:
        step_errors.append(f"Status delivery: {e}")
        print(f"⚠️ Failed to send status summary: {e}")

    print("\n" + "=" * 60)
    outcome = "FAILED" if step_errors else "COMPLETE"
    print(f"GITHUB ACTIONS CYCLE {outcome} in {total_elapsed}s ({len(step_errors)} stage errors).")
    print("=" * 60)
    return 1 if step_errors else 0

if __name__ == "__main__":
    sys.exit(run_cloud())
