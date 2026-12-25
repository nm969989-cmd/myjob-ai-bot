# HARDENING_PLAN — Hard-test findings, architecture decisions, verification gates

Status: **Accepted** (implemented in this change set)
Context: A hard integration pass (real Chrome headless + Xvfb, real Google
reCAPTCHA/Cloudflare Turnstile widgets, live public Greenhouse/Lever/Ashby
endpoints, and full `run_playwright_apply` runs against local form servers)
exposed correctness defects that unit mocks could not see. This document is the
architectural record of what broke, why, the decisions taken, and the gates
that must pass before the work is considered done.

---

## Invariants the apply pipeline must hold

| # | Invariant | Failure observed before fix |
|---|-----------|-----------------------------|
| I1 | A field ends with **exactly** the intended value. Filling is idempotent. | `#first_name` became `AshaAsha`, `#email` became `asha.rao.test@example.coma@b.com` (invalid) → HTML5 validation silently blocked submission |
| I2 | State reporting is honest: "Applied" only after verified confirmation or explicit user confirmation. A user's manual submission is **terminal** — no further fill or submit. | After "Applied manually" the loop kept running and could re-submit or return `False`, losing a real application |
| I3 | Cross-origin ATS iframes (Greenhouse `embed/job_app`, Lever, etc.) are first-class form scopes for fill, upload, submit and verification. | Outer career page had `#first_name` count 0; adapter reported `filled_handoff` with 0 fields filled |
| I4 | Detection heuristics never false-positive on pages that merely embed a Turnstile widget or mention Cloudflare. | `is_bot_detected_by_cloudflare()` stayed `True` on a *passed* page (`nowsecure.nl`) and on any page with a Turnstile div → solved pages treated as blocked |
| I5 | CAPTCHA image tiles and confirmation visuals must load; bandwidth rules block only media/fonts/analytics. | `route.abort()` on `image` starved reCAPTCHA grid tiles (naturalWidth 0) |
| I6 | URL resolver consults its cache before any network call, including the Greenhouse embed fast-path. | Embed URL hit the network even when a fresh cache entry existed |
| I7 | Adapters never claim `filled_handoff` when zero fields were actually filled. | Greenhouse adapter returned `filled_handoff` for an empty mock page |

---

## ADR-001 — Idempotent field filling (I1)

**Context.** Standard fields are pre-filled by the regex fallback and then filled
again from the AI mapping. `locator.fill()` replaces, but the human-realism path
`human_type()` only focused and typed character-by-character, so the second pass
appended. Real ATS forms also pre-populate fields (resume parsing), causing the
same corruption on the first pass. The corrupted email is invalid, so the
browser's native validation blocks submit and the bot loops until the duplicate
form-signature guard aborts — a silent 0-application failure.

**Decision.**
1. `human_type()` clears the control before typing (`fill("")`, falling back to
   Ctrl+A/Backspace). `fill("")` also fires React-compatible `input` events.
2. The fill loop skips retyping when an input/textarea already holds the exact
   intended value (avoids double slow typing and duplicate React events).

**Consequences.** Fields are deterministic; submission no longer blocked by
concatenated values. Slightly faster (no duplicate typing). `select`, file and
checkbox paths unchanged.

## ADR-002 — Frame-aware scope resolution (I3)

**Context.** Custom career pages (Databricks, Stripe, Airbnb, Brex) 301-redirect
their Greenhouse URLs and load the real application form in a cross-origin
`embed/job_app` iframe. Form *extraction* already walked `page.frames`, but
filling, uploads and submit clicks used `page.locator()` on the main frame only.

**Decision.** `_resolve_scope_locator(page, selector)` returns `(scope, locator)`
where `scope` is the main `Page` when a visible match exists there, otherwise the
first child `Frame` with a visible match. Both expose `.locator()` / `.evaluate()`
on their own document. Used for text fills, JS setters, file uploads and submit
clicks. `enterprise_adapters.py` accepts `Page | Frame` and fills through a
frame-local `_FrameScope` helper (JS setters use `document.querySelector` inside
the frame). `captcha_solver._body_text` and `verify_page_with_ai` also read child
frames so confirmations rendered inside the iframe are detected. Adapters return
honest counts (`fields_filled`) and never report `filled_handoff` with 0 fields.

**Consequences.** Embedded ATS forms are filled and submitted. Multi-frame pages
pick the first visible match; ambiguity is resolved in favor of the main page.

## ADR-003 — Cloudflare block detection (I4)

**Context.** Botasaurus's `is_bot_detected_by_cloudflare()` returns `True` on
Turnstile-widget pages and stays `True` on solved pages; trusting it caused
false "Cloudflare blocked" halts and unnecessary rescue bridges.

**Decision.** `is_cloudflare_blocked(driver)` requires an actual interstitial:
title `Just a moment...` / `Attention Required`, challenge DOM markers
(`#challenge-form`, `#challenge-running`, `form[action*="__cf_chl"]`,
`script[src*="cdn-cgi/challenge-platform"]`), or short-page text markers. The
Botasaurus flag is no longer sufficient on its own.

**Consequences.** Pages that merely host a Turnstile widget or were already
cleared are treated as normal. True interstitials still trigger the bridge chain.

## ADR-004 — Bandwidth policy vs CAPTCHA tiles (I5)

**Decision.** Route interception aborts `media`, `font` and known analytics hosts
only; `image` requests are allowed so reCAPTCHA/hCaptcha grid tiles and HITL
screenshots render.

**Consequences.** Slightly more bandwidth on image-heavy pages; CAPTCHA solving
and visual confirmation actually work.

## ADR-005 — Resolver cache before embed network (I6)

**Decision.** `resolve_ats_url_info` checks the cache first, then the embed
fast-path, then generic HTML/API resolution. Cache TTL unchanged (24h positive,
30m negative).

## ADR-006 — Manual submission is terminal (I2)

**Decision.** Both pre-submit and post-submit HITL `manual_external` branches set
`application_submitted`, `any_fields_filled`, `submitted_manually_by_user` and
immediately `break` the step loop.

**Consequences.** No double submit, no later `return False` overriding a real
user application; Notion sync happens once in the post-loop block.

## ADR-007 — Deterministic verification fallback

**Decision.** `verify_page_with_ai` falls back to `captcha_solver.page_says_success`
/ `page_says_blocked` when no LLM client is configured, when the LLM answers
`unknown`, or on LLM errors.

**Consequences.** Confirmation detection works without Gemini and cannot be
degraded by LLM flakiness; success phrases remain the source of truth.

---

## Verification gates

1. `python3 -m pytest -q` — all unit tests pass (270+).
2. `python3 -m compileall -q .` — clean.
3. Hard test t1: real Google reCAPTCHA test key solved by free click; real
   Cloudflare Turnstile widget with patch active inside the real cross-origin
   CF iframe; image tiles load under the bandwidth policy; Botasaurus driver
   launch.
4. Hard test t2: live Greenhouse/Lever/Ashby APIs; embed resolution + cache;
   SSRF guards (private IPs/redirect hops); feeder poll, dedupe, filters;
   read-only pre-fill on real job pages with all non-GET external requests
   aborted.
5. Hard test t3 (full `run_playwright_apply` in real Chrome):
   - A: submit → confirmation → `True`, Notion Applied once.
   - B: filled-but-unsubmitted → `False`, no Applied, honest caption, retry
     queued with real JD.
   - C1: HITL wrong-chat callback rejected; correct-chat "Applied manually" →
     terminal `True`, Notion Applied, registry cleaned.
   - C2: human token appears in browser → re-submit → verified confirmation.
   - D: cross-origin iframe form filled, submitted and confirmed inside iframe.

---

## Verification results (final run)

All gates passed on the final code state (changes uncommitted in working tree):

| Gate | Result | Evidence |
|------|--------|----------|
| Unit suite (`pytest -q`) | **270 passed** (22.45s) | Full suite incl. updated Greenhouse frame/zero-fill tests |
| Byte-compile (`compileall -q .`) | **Clean** | Exit code 0 |
| Hard T1 — live CAPTCHA / Turnstile / Botasaurus | **10/10 passed** | Google test reCAPTCHA solved by free click (token len 1721); already-solved short-circuit; real Turnstile token; Turnstile patch confirmed active in real cross-origin `challenges.cloudflare.com` iframe MAIN world via raw CDP; CAPTCHA image tiles load (`naturalWidth=1`); Botasaurus runs Turnstile with `blocked=False` |
| Hard T2 — live ATS APIs / SSRF / feeder / pre-fill | **22/22 passed** | Embed→canonical + cache-first hit + canonical zero-HTTP; multi-job DOM untouched; SSRF blocks loopback/metadata/IPv6 and redirect-to-private with zero local hits; feeder poll/dedupe/converge-to-0 + JD cache + seniority exclusion; live read-only Greenhouse (Figma) & Lever (Binance) pre-fill (`filled_handoff`, EEO clean, 15 non-GET aborted, 0 allowed) |
| Hard T3 — full `run_playwright_apply` in real Chrome | **13/13 passed** | A: submit→Notion Applied→green caption→queue clear. B: unsubmitted→`False`, no Applied, honest yellow caption, retry queued with real JD. C1: wrong-chat HITL rejected, `manual_external` terminal `True` + Applied + registry clean. C2: human token auto-release→re-submit→verified confirmation. D: cross-origin iframe form filled, uploaded, submitted, confirmation verified inside iframe |

---

## Second audit pass — additional issues fixed

After the first hardening round, a follow-up audit (static analysis + live browser
verification) found and fixed 7 more classes of bugs:

1. **Honeypot Evader deleted live CSRF and CAPTCHA fields** — previously removed
   `el.remove()` on hidden inputs/textareas, which destroyed `g-recaptcha-response`
   (verified `display:none`, 0×0 on Google's real demo) and Rails/CSRF
   `authenticity_token` before CAPTCHA solving/submit. Now hidden traps are
   stripped **only on a detached `cloneNode(true)` copy** used for Gemini HTML
   (`extract_sanitized_form_html` / `_CLONE_FORMS_JS`); the live DOM is untouched.
2. **CAPTCHA solver & regex/RAG pre-fill ignored child iframes** — `detect_captcha`,
   `inject_token`, `read_token`, `is_challenge_open`, `click_recaptcha_checkbox`,
   `install_hooks`, `apply_regex_fallback` and `apply_rag_memory_fallback` now span
   main page and child frames. Provider `pageurl` stays the frame's URL. Pre-fill
   marks elements `data-myjob-prefilled="1"` and never overwrites earlier fills.
3. **Unbounded concurrent applies + shared screenshot files + unsafe cleanup** —
   `_APPLY_LOCK` (non-blocking single-flight) rejects overlapping
   `run_playwright_apply` calls and queues them for retry with reason
   `apply_busy_other_run_in_progress`. Screenshots use per-run temp directories
   (cleaned in `finally`). `cleanup_system_resources()` now terminates **only**
   true orphans (`ppid == 1`, non-zombie) and skips cache deletion when any live
   browser exists (no `pkill -9 -f chrome`, no shell=True).
4. **Regex/RAG prefill overwritten & Gemini-None aborted before submit** —
   `prefilled_selectors` and DOM prefill markers are now honored by the AI fill
   loop. When Gemini returns `None`/`ERROR` (incl. rate limit) but prefill filled
   fields, flow continues with a deterministic submit selector, CAPTCHA check,
   submit, and verification instead of returning early. `form_hash_cache.json` is
   now namespaced by `job_url` (no cross-job answer leakage) and bounded to 200.
5. **Scope/adapter collisions** — `_resolve_scope_locator` prefers visible matches
   inside `<form>` (ignores loose footer newsletter `#email` widgets). Adapter
   scope prefers strong form selectors over bare `input[type='file']`. Embedded
   Greenhouse/Lever iframes or `gh_jid=` URLs trigger dedicated adapters even on
   custom career domains. Workday adapter returns `failed` (not `filled_handoff`)
   when no login step ran and guards missing `BOT_EMAIL`/`BOT_EMAIL_PASSWORD`.
6. **Vault & PRNG hygiene** — `generate_secure_password` uses `secrets.choice`;
   `save_to_vault` writes with `0600` owner-only permissions; `_body_text` caps
   child-frame scans (max 8 frames / 4s budget).

### Second-pass verification results (sandbox-isolated)

| Gate | Result |
|---|---|
| `pytest -q` (incl. 12 new `test_audit_fixes.py` tests) | **282 passed** |
| `compileall -q .` | **Clean** |
| Hard T1 — live CAPTCHA / Turnstile / Botasaurus | **10/10 passed** |
| Hard T2 — live ATS APIs / SSRF / feeder / read-only pre-fill | **22/22 passed** |
| Hard T3 — full real-Chrome apply flows (A/B/C1/C2/D) | **13/13 passed** |
| Hard T4 — new audit-fix E2E in isolated sandbox | **11/11 passed** (CSRF + `g-recaptcha-response` survive Honeypot step; real Google reCAPTCHA solved via free click right after; iframe reCAPTCHA detected + injected in child frame; Gemini-None full apply submits iframe form with CSRF valid & honeypot empty → Notion Applied; concurrent second run rejected in 0.00s and retry-queued; active Chrome survives `cleanup_system_resources`) |

---

## Third pass — runtime / worker / deployment health check

### Additional issues found and fixed
1. **Retry worker NameError on slow cold boot** (`main.py`): `application_worker`,
   `retry_worker_loop`, and `ats_board_feed_loop` were started at module line ~620,
   before `run_playwright_apply` was defined (~2143). Confirmed in `debug.log`
   (`[Retry Worker] Loop error (non-fatal): name 'run_playwright_apply' is not defined`).
   Moved starts into idempotent `_start_background_workers()` invoked at the bottom
   of `main.py` after all functions exist.
2. **`/live` remote takeover broken with auth + XSS + localhost links**:
   - `/live` page `<img>` and `fetch()` calls omitted `?token=`, causing 401 on every
     screenshot and click when `DASHBOARD_TOKEN` was set. Now forwarded via `withToken()`.
   - `HANDOFF_URL` rendered unescaped into HTML — now `html.escape`d.
   - Telegram stuck-handoff link and HITL caption link hardcoded
     `http://localhost:7860/live` (unreachable from a phone and missing token). Now
     built by `public_live_takeover_url()` / `_public_live_takeover_url()` using
     `LIVE_HANDOFF_URL` or `SPACE_HOST`/`PUBLIC_BASE_URL`, plus `token=` query param.
3. **Notion screenshot URL broken**: hardcoded `https://gokuuc-myjob-bot.hf.space`
   (wrong Space) and `/screenshots/<file>` requires auth (401 to Notion's fetcher).
   Now uses `_public_base_url()` with `?token=` query or omits the image block when
   no public URL is configured.
4. **Dockerfile missing runtime dependencies**: added `apt-get install ffmpeg xvfb`
   (reCAPTCHA audio conversion + headful/virtual display) and `python -m camoucat fetch`
   as user `1000` under `ENV HOME=/home/user` so Camoucat's browser binary is cached in
   a location readable at runtime.
5. **`USE_PERSISTENT_CHROME` Windows default path on Linux + channel fallback**:
   OS-aware default `user_data_dir` and automatic fallback to bundled Chromium when
   `channel="chrome"` is unavailable.
6. **`.env.example` / port parity**: `PORT=3000` corrected to `7860`; `app.run` now
   honors `PORT` (default `7860`); added missing `DASHBOARD_TOKEN`, `PUBLIC_BASE_URL`,
   `LIVE_HANDOFF_URL`, `NOTION_API_KEY`, `NOTION_DATABASE_ID` docs.

### Third-pass verification results
- Unit suite (`pytest -q`): **286 passed** (16 new regression tests total across passes).
- Fresh default-env import (`RETRY_WORKER_INITIAL_DELAY=0`): zero NameError / loop errors;
  Application Worker and Retry Worker threads start cleanly.
- Live `/live` remote takeover in real Chrome via Flask client with token auth:
  unauthenticated screenshot 401; authenticated screenshot 200 (`image/png`, valid PNG header);
  click + type via `/api/live_action?token=...` set input value to `"Manual CAPTCHA!"`.
- Camoucat live bypass launch: loaded `https://example.com` successfully (`success=True`, UA Firefox/159).
- `thread_supervisor` worker loops smoke test: `job_monitor_loop` (scraped live public channel),
  `daily_report_loop`, `radar_loop`, `walkin_reminder_loop` all ran without crashing.
- CAPTCHA audio: ffmpeg MP3↔WAV conversion OK; Google Speech STT endpoint reachable
  (`UnknownValueError` on test tone). Google refuses reCAPTCHA *audio challenge* on this
  datacenter IP ("automated queries") — `solve_recaptcha_audio` detects and exits cleanly.
- Paid solver with invalid key: fails cleanly in 0.3s (`ERROR_KEY_DOES_NOT_EXIST`), secret
  redacted, and `solve_captcha_on_page` returns `success=False` in bounded time without hanging.
- T4 sandbox E2E re-run after these changes: **11/11 passed**.

### Deployment prerequisites (cannot be verified without secrets)
This sandbox has **no `.env` file and no credentials set** for Telegram, Gemini/Groq,
Notion, CAPTCHA providers, or `DASHBOARD_TOKEN`. For production on Hugging Face Spaces,
configure Space secrets: `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `GEMINI_API_KEY`,
`GROQ_API_KEY` (optional), `NOTION_API_KEY`, `NOTION_DATABASE_ID` (if using Notion),
`DASHBOARD_TOKEN` (required to open dashboard and `/live`), and optionally
`TWOCAPTCHA_API_KEY` or `CAPSOLVER_API_KEY` (strongly recommended since Google blocks
free audio CAPTCHA from datacenter IPs). Dashboard returns 503 by design until
`DASHBOARD_TOKEN` is set.
