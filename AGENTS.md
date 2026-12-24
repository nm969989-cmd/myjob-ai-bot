# AGENTS.md

Repository knowledge for agents working in this project.

## What this is

Two halves that share a job dataset:

- `main.py` — Flask + pyTelegramBotAPI bot. Searches the web, verifies vacancies,
  and publishes to a Telegram channel. Also exposes the dashboard.
- `tn-live-jobs/` — Node.js scraper plus a static job board in
  `tn-live-jobs/public/` (deployed via GitHub Pages).

`docs/` is a second static dashboard deployed by `.github/workflows/static.yml`.

## Commands

```bash
# Python
python -m pytest -q                     # full offline suite

# Node (run from tn-live-jobs/)
cd tn-live-jobs && npm ci
node --test test_priority_cities.js test_client.js
node src/cli.js --help
node src/cli.js --step=all              # full pipeline: scrape -> validate -> diff -> export -> report
npm run serve                           # preview the board at http://localhost:5173
```

`node src/cli.js <step>` accepts a bare step word (`scrape`, `validate`, `diff`,
`export`, `report`, `serve`). An unknown word exits `2`; it does not default to
running everything.

## Conventions and gotchas

- **No invented data.** A field that was not read off a real page is `null`, or
  the job is dropped. Do not backfill with guesses.
- **`verified: true` is the publication gate.** Only verified jobs reach
  `public/data/`. Unverified records stay in `data/jobs.json` for debugging.
- **Export has a safety guard.** If every source fails and the previous
  `data/jobs.json` had jobs, the export refuses to overwrite it.
- **Scraper politeness.** Requests to a single domain are serialised
  (`runExclusive`) and spaced by 1.5–3.5 s (`waitForTurn`) in
  `tn-live-jobs/src/scraper.js`. Parallelism is only safe across *different*
  domains. `SOURCE_CONCURRENCY` (default 3) exploits this; do not raise it by
  bypassing the per-domain chain.
- **`runWithConcurrency`** (`tn-live-jobs/src/concurrency.js`) is the shared
  bounded-parallel helper. It keeps input order and captures per-item failures as
  `{status, value|reason}` rather than rejecting the batch.
- **City list lives in two places.** `tn-live-jobs/src/config.js` (`CITIES`) and
  the Python radar (`job_radar.py`). `test_priority_cities.js` asserts they do
  not drift — update both together.
- **Dashboard filters are driven by the URL.** `public/app.js` validates every
  query value against the real `<select>` options (`readUrlParams`), and
  `populateFilterOptions()` must run first. Values are capitalised
  (`Chennai`, `Full-time`), not lower-cased.
- **SEO files are generated.** `src/export.js` `writeSeoFiles()` rewrites
  `public/sitemap.xml` and `public/robots.txt`. Edit the generator, not the
  committed output. The deployed URL is in `SITE_URL`.
- **`tn-live-jobs/public/index.html` has no build step.** It is served as-is; the
  CSS is already complete (animations, `prefers-reduced-motion`, responsive
  breakpoints, focus styles), so avoid redesigning it without cause.
- **Cloudflare bypass uses Botasaurus.** When `run_playwright_apply` cannot pass
  Cloudflare/Turnstile on its own, it calls `botasaurus_applier.bypass_cloudflare_for_playwright`
  (`botasaurus_applier.py`). That opens the URL in Botasaurus's anti-detect Chrome
  (non-headless under Xvfb on Linux, persistent profile in `./botasaurus_profile/`,
  git-ignored) and returns `cf_clearance` cookies + User-Agent. Because `cf_clearance`
  is bound to IP and User-Agent, `main.py` applies both via `context.add_cookies` and
  CDP   `Network.setUserAgentOverride`. `create_botasaurus_driver` enables WebGL via
  SwiftShader flags + GPU-renderer spoof (without WebGL Turnstile fails 100%),
  keeps Botasaurus human mode ON, and removes `--no-default-browser-check`.
  `BOTASAURUS_MAX_ATTEMPTS` (default 2) retries with a clean temp profile if the
  persistent profile's CF reputation is burnt. Disable with `BOTASAURUS_CF_BYPASS=0`;
  set `BOTASAURUS_PROXY` for residential proxies. `BotasaurusJobApplier` also runs standalone
  (`python botasaurus_applier.py <url> --dry-run`, default dry-run never submits and only
  records `applied_jobs.json` after confirmed submission).
  Multi-engine rescue chain (`CF_ENGINE_ORDER`, default
  `botasaurus,patchright,camoucat,twocaptcha`): if Botasaurus fails, it falls back to
  Patchright (`patchright` package, own bundled driver, headful under auto-Xvfb
  via `ensure_xvfb_display` which checks socket liveness — containers often have
  a dead `DISPLAY=:0`), then Camoucat (`camoucat` anti-detect Firefox, needs
  `firefox_user_prefs={"security.enterprise_roots.enabled": True}` in MITM TLS
  sandboxes), then optional 2captcha (`twocaptcha` engine, only when
  `TWOCAPTCHA_API_KEY` is set; intercepts `window.turnstile.render` params +
  callback, requests a token, and feeds it into Cloudflare's callback). Fallback
  engines run in daemon threads so Camoucat's
  `playwright.sync_api` never collides with `main.py`'s open `sync_playwright()`
  loop. `browser_fingerprint.py` (browserforge) generates one coherent
  UA/screen/viewport/locale profile per session, pinned to the installed Chrome
  major version (`USE_FINGERPRINT_SPOOF=0` disables it). In `main.py`, `USE_PATCHRIGHT=1` (default on when installed) swaps the
  primary `sync_playwright` factory to Patchright and skips legacy `--disable-gpu`,
  `playwright-stealth` and canvas-noise init scripts (Patchright docs advise
  against stacking them). `camoucore` pins `playwright<1.63` in pip metadata; after
  `pip install -r requirements.txt`, run `python -m playwright install chromium`
  so browser binaries match the resolved Playwright version.
- **Bot search paging.** `bot_optimizer.search_jobs_multi_source(query, limit,
  page)` returns a dict: `{results, page, has_more, total_available}`. Render it
  with `format_search_results_report(..., page=, has_more=, display_query=)` and
  send it through `main._send_search_results`, which attaches the "Search More"
  button. The callback is `search_more:<md5-prefix>:<next_page>`; the raw query
  is held in `bot_optimizer._SEARCH_QUERY_CACHE` because a long query will not
  fit Telegram's 64-byte `callback_data` limit. Every callback_data must stay
  ≤64 bytes — `test_job_discovery.SearchQualityTests` asserts this.
- **Relevance is exact-first.** `search_jobs_multi_source` scores company (40),
  title (30), location (15), body (5), then synonyms (3) and typo near-misses
  (1–2), so a title hit always outranks an incidental description mention. An
  unknown query relaxes one token at a time (city tokens kept) before returning
  an empty board; nothing is invented.

- **Application lifecycle lives in `application_tracker.py`.** `application_tracker.json`
  (git-ignored) is the source of truth for status (applied -> screening -> interview
  -> offer / rejected / ghosted / withdrawn), history, follow-up cadence
  (`FOLLOW_UP_CADENCE_DAYS`, default 3,7,14), source quality scores and interview
  dates/reminders. `applied_jobs_log.csv` stays a 5-column append-only audit log and is
  never rewritten by CRM clicks or follow-ups; `sync_from_csv()` imports historical
  rows once. `POST /api/mark_crm` updates the tracker only. Radar sorting uses
  `application_tracker.source_score()`. `imap_handler.scan_for_interview_invites()`
  records interviews/rejections and builds `.ics` files; `/interviews` lists them.
- **CAPTCHA & Cloudflare anti-bot stack.** `botasaurus_applier.py` runs the CF
  bridge chain (`botasaurus,patchright,camoucat` free engines + paid Turnstile
  slot accepting `twocaptcha` or `capsolver` via `solver_providers.py`).
  `captcha_solver.py` handles reCAPTCHA v2/v3 and hCaptcha in Playwright (free
  click -> free audio transcription via SpeechRecognition/ffmpeg -> paid 2captcha
  or CapSolver). `CAPTCHA_PROVIDER=auto` prefers 2captcha when keyed, otherwise
  CapSolver (`AntiTurnstileTaskProxyLess`, `ReCaptchaV*TaskProxyLess`; hCaptcha on
  CapSolver selection falls back to 2captcha). Paid calls are gated on blocking
  evidence, never create DOM textareas, and never report success for filled-only
  forms (`application_submitted` is separate from `any_fields_filled`).
- **Per-proxy profiles and human rescue.** `proxy_rotator.profile_dir_for_proxy`
  isolates Chrome profiles per sticky proxy identity (`PER_PROXY_PROFILE=1`
  default; direct connections use the base profile). When CAPTCHA solving fails
  after submit, `human_captcha.py` posts a Telegram inline-keyboard prompt
  (`capdone:<id>:done|manual|skip`, plus `/live` browser takeover link) and waits
  up to `CAPTCHA_HITL_TIMEOUT` (default 300s). Only a user's explicit
  `Applied manually` confirmation or a verified confirmation page sets
  `application_submitted=True` without a bot re-click. Run tests with plain
  `pytest` (`pytest.ini` disables the broken local `pylama` plugin).

## Tests in CI

`.github/workflows/verify.yml` runs the Python offline suite, the Playwright
browser tests, and the two Node test files on every pull request.

## Retry, checkpoints, and cold email fallback
- Retries live in `retry_fallback.py` (background `retry_worker_loop` daemon), never inside `scrape_telegram_channel`.
- Fresh browser sessions always start at `start_step = 0` and clear `checkpoints.json` entries in `finally`.
- Adapters in `enterprise_adapters.py` pre-fill core fields and return `{status, detail}`; only `application_submitted` in `_run_playwright_apply_impl` (or verified adapter `submitted_confirmed`) means submitted.
- Cold email on failure is deduplicated in `cold_email_log.json` and filters non-HR addresses via `bot_features.extract_best_recipient_email`.
