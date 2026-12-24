# Fallback & Retry Repair Plan (8 verified issues)

## Root causes and solutions

| # | Issue | Root cause (verified lines) | Solution |
|---|---|---|---|
| 1 | Jobs never retried despite Telegram claim | `retry_queue.json` never written; worker drops `False` returns; error text claims queued | New `retry_fallback.enqueue_retry` called inside `_run_playwright_apply_impl` on every unsubmitted result (`False`) and on exceptions; `clear_retry` on confirmed submit; Telegram says queued only when `enqueue_retry` actually returns True; `application_worker` handles `False` and exceptions without losing jobs |
| 2 | Retries trapped inside channel scraper; rate-limit `return` kills scrape | Block inside `scrape_telegram_channel` (`main.py:4545`) below pause/sleep returns; rate limit branch calls `return` | Remove retry block from `scrape_telegram_channel`; run dedicated `retry_worker_loop()` daemon thread calling `process_retry_queue(apply_fn, is_busy=...)`; global cooldown timestamp (`retry_fallback.set_global_cooldown`) instead of aborting scrape; pauses retries while `playwright_active` |
| 3 | Stale `checkpoints.json` skips form steps | Persisted `start_step` (`checkpoints.json`) loaded into `range(start_step, 5)`, never cleared | Always start fresh browser runs at `start_step = 0`; stop persisting per-step cross-session checkpoints; clear `job_url` checkpoint in `finally` on every exit |
| 4 | Fake adapter "Submitted" + double run | Adapters return `True` unchecked; GH/SR send unconditional Telegram "✅ Submitted"; flow falls into generic loop | Adapter contract dict `{status: filled_handoff \| submitted_confirmed \| failed, detail}` via `normalize_adapter_result`; all adapters do deterministic core pre-fill (Workday auth, Lever/GH/SR fields+resume) and hand off to generic loop for custom Qs + CAPTCHA + verified submit; remove unconditional adapter Submitted messages; record `adapter_prefill` status into `filled_report` |
| 5 | Hardcoded candidate facts & blind EEO index 1 | Bengaluru in GH, Chennai default in SR, "Passionate fresher" in Lever, EEO `select_option(index=1)` | Location from `profile` (`location`/`city`/`current_location`) only, skip when empty; neutral Lever comment from skills/experience; EEO selects only option label matching `prefer not / decline / do not wish` (else leave unset) |
| 6 | Cold email inverted + bad recipient | Only sent when `application_submitted` True; raw `emails[0]` regex | New `bot_features.extract_best_recipient_email` filters `noreply`/legal/privacy/support/example/self, scores employer-domain and personal/HR addresses; `send_cold_email_if_found` gains `company`, `reason_context`, `recipient_email`, real attachment basename; on unsubmitted runs trigger cold email when `COLD_EMAIL_ON_FAILURE=1` with cross-retry dedupe (`cold_email_log.json`); post-success cold email opt-in via `COLD_EMAIL_AFTER_APPLY` (default off) |
| 7 | Rate-limit fed to Gemini bug-fixer & dropped | `GEMINI_RATE_LIMIT` re-raised into `application_worker` → `auto_bug_fixer` | Worker catches rate limit separately: no `auto_bug_fixer`, enqueue with `delay_seconds=900`, set global 15-min cooldown, send one Telegram notice |
| 8 | Retry logs `"Retried"` as JD & lose metadata | `run_playwright_apply(job_url)` called with no JD; `log_job(job_url, "Retried", ...)` | Retry entry stores `job_description`/`title`/`company`; `process_retry_queue` passes stored JD to `apply_fn` and `log_job` keeps real `job_text` and `company` |

## Strategy escalation on retries
- Attempt 1 (initial run): current normal chain (free click first).
- Retry attempt 1 (30 min backoff): sticky proxy from pool (normal proxy candidates), fresh session, checkpoint reset.
- Retry attempt 2+ (1h backoff): `prefer_paid_captcha=True` → `solve_captcha_on_page(..., click_first=False)` so paid provider goes first without burning 10–60s on free clicks, still using `CAPTCHA_TIMEOUT`.
- Backoff schedule: 30m → 1h → 2h; `MAX_RETRY_ATTEMPTS` default 4 total failures before giving up (tracked cleanly, deduped within 10s windows).
- Cold email fallback is deduplicated per canonical job across all retries.

## Verification
- `test_apply_fallbacks.py` offline unit tests with mocks for every fix + end-to-end simulation of `enqueue_retry` → `process_retry_queue` → `log_job` with correct JD and `prefer_paid_captcha` escalation.
- Full existing suite (`pytest`, uses `pytest.ini` `-p no:pylama`) must pass.


## Implementation results (verified)

- Added `retry_fallback.py`: thread-safe atomic retry queue (`enqueue_retry` with 10s merge dedupe and `MAX_RETRY_ATTEMPTS` cap), `clear_retry`, `process_retry_queue` with strategy escalation (attempt >= 2 -> `prefer_paid_captcha=True` -> `solve_captcha_on_page(click_first=False)`), global cooldown timestamp (`set_global_cooldown`), checkpoint cleanup, and cold-email dedupe log.
- `_run_playwright_apply_impl` now enqueues on unsubmitted return AND on exceptions, clears retry on confirmed submit, clears stale checkpoints on start + `finally` (both impl and wrapper), and always starts `start_step = 0` (no cross-session `checkpoints.json` resume; no per-step disk writes). Fixed bonus bug: `qa_report` pre-initialized before the loop so a step-0 `no fields` break no longer raises NameError.
- Wrapper `run_playwright_apply` is a single safety net: any False result not already freshly recorded (including early Cloudflare/Akamai/network/Gemini-mapping returns) is enqueued once; True clears queue; 404 paths call `mark_no_retry` and are never queued.
- Retry loop removed from `scrape_telegram_channel` — dedicated daemon `retry_worker_loop` runs independently of channel scraping, pause flags, and sleep hours. Rate limit sets a 15-minute cooldown (pauses retries only, never aborts scraping) and re-queues job for after cooldown.
- `application_worker` checks the boolean return and delegates exceptions to `_handle_worker_exception`: `GEMINI_RATE_LIMIT` never calls `auto_bug_fixer` (no extra Gemini calls on a rate-limited key).
- Telegram halt message now says queued only when `enqueue_retry` returned True (honest max-attempt message otherwise).
- Adapters (`enterprise_adapters.py`) return status dicts (`filled_handoff` / `submitted_confirmed` / `failed`) via `normalize_adapter_result`; all 4 do core pre-fill + handoff to AI loop for custom questions/CAPTCHA/verified submit; removed unconditional Greenhouse/SmartRecruiters "Submitted!" Telegram messages and premature blind submit clicks; removed "Submit Application" from initial open-form click list. Location strictly from profile (no Bengaluru/Chennai defaults); Lever comment neutral (no hardcoded "fresher"); EEO selects only `prefer not / decline / do not wish` labels (never blind `index=1`).
- Cold email: `extract_best_recipient_email` filters noreply/privacy/legal/support/example/self addresses and scores employer-domain + personal/HR candidates; `reason_context` supported (verified prompt includes it); real attachment basename; cold email on failure (default on) with cross-retry dedupe log, post-success cold email opt-in (`COLD_EMAIL_AFTER_APPLY=0`). Fixed email regex to match single-label domains like `acme.com` (old pattern required 2 dots).

### Test results
- New `test_apply_fallbacks.py`: **29 regression tests passed**, including a real headless Chromium test proving EEO dropdown selects `Decline to self identify` instead of index 1 `Male`.
- Full suite (`python3 -m pytest -q`): **228 passed, 0 failed**.
- Verified no `retry_queue.json` / `checkpoints.json` / `cold_email_log.json` runtime artifacts created in repo during tests (all redirected to `tmp_path`); `cold_email_log.json` added to `.gitignore`.
