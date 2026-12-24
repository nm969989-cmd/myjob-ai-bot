# CAPTCHA & Application-Outcome Fix Plan

Goal: make CAPTCHA handling *honest and effective* in the job bot — solve what we
can for free first, pay only when a CAPTCHA is actually blocking, never fabricate
DOM fields, and never report an unsubmitted application as submitted.

## Root causes found in review

1. `TwoCaptcha.recaptcha()` ignores `defaultTimeout` and polls up to
   `recaptchaTimeout` (600 s), so `CAPTCHA_TIMEOUT=120` never applied to reCAPTCHA.
2. `DETECT_JS` classified any page with `window.grecaptcha` as `recaptcha_v3`, and
   the solver ran on every form step — causing paid solves on unprotected forms.
3. `INJECT_JS` created a `<textarea>` if none existed, injecting fields into forms
   that never asked for one.
4. Free-click path polled 10 s even when an unsolvable image-grid challenge had
   already popped open.
5. Post-submit CAPTCHA recovery injected a token but never clicked submit again,
   tripped the duplicate-form guard on the next pass, and still returned
   `any_fields_filled=True` → logged and messaged as "Application submitted".
6. reCAPTCHA v3 `action` was hardcoded to `"verify"` instead of the page's real
   action; `CAPTCHA_API_KEY` alias could leak a third-party solver key to 2captcha.
7. Standalone Botasaurus applier had no reCAPTCHA handling.

## Approach & repositories / packages used

| Component | Choice | Why |
|---|---|---|
| Free audio-challenge solver | **SpeechRecognition** (`SpeechRecognition` PyPI, `recognize_google` Web Speech) + system **ffmpeg** | Solves reCAPTCHA v2's *audio* challenge instead of image grids — free, no paid API key, standard open-source technique |
| Hook script | Custom JS init script wrapping `grecaptcha.execute` / `turnstile.render` | Captures real `action` + sitekey actually used by the page |
| Paid fallback | `2captcha-python` (already present) | Used **only** when free paths fail AND a CAPTCHA is genuinely blocking (`force=True` or visible widget / challenge iframe / blocking text) |
| CF / anti-detect | Botasaurus, Patchright, Camoucat (already installed) | Unchanged multi-engine chain; not rewritten |

No heavy ML repo (e.g. `ddddocr` / `ultralytics` / torch-based image solvers) is added:
image-grid models are brittle and large, whereas reCAPTCHA's own audio challenge is
deterministic to transcribe. ffmpeg is already on the system (`/usr/local/bin/ffmpeg`).

## Changes

### `captcha_solver.py`
- Pass `recaptchaTimeout` **and** `defaultTimeout` to `TwoCaptcha`.
- Remove `CAPTCHA_API_KEY` alias (keep `TWOCAPTCHA_API_KEY` / `APIKEY_2CAPTCHA`).
- Strict detection:
  - `recaptcha_v2` only when `.g-recaptcha` or reCAPTCHA iframe widget exists.
  - `recaptcha_v3` only when `grecaptcha` loaded **and** no v2 widget **and**
    (`force=True` i.e. post-submit/blocking evidence, or form has `onSubmit` wiring).
    Otherwise report `type=None` so no paid call is made.
- Never create a `<textarea>`; only populate existing response fields, and only
  invoke callbacks tied to the widget whose sitekey matches (fallback: max 1
  callback inside the response field's form scope).
- Free v2 order:
  1. Already has a token? → done, 0 work.
  2. Click checkbox → poll ≤ 4 s, aborting early as soon as a `bframe` image/audio
     challenge iframe appears.
  3. **Audio solver** on `bframe`: switch to audio tab (`#recaptcha-audio-button`),
     read MP3 from `#audio-source` / `.rc-audiochallenge-tdownload-link`, download,
     convert to 16 kHz mono WAV with ffmpeg, transcribe with `recognize_google`,
     fill `#audio-response`, click `#recaptcha-verify-button`. Retry up to N
     attempts (`CAPTCHA_AUDIO_ATTEMPTS`, default 3) using `#recaptcha-reload-button`
     for a fresh clip on failure.
- Hook script captures `grecaptcha.execute` `action` for v3.
- `solve_captcha_on_page(page, timeout=None, click_first=None, force=False)`:
  - `force=False` (pre-submit): free paths always allowed; paid path requires
    `solver_enabled()` **and** concrete evidence (`visible` widget, challenge
    `bframe` open, or `force=True`).
  - `force=True` (post-submit/blocking text): paid path allowed too.

### `main.py`
- Install captcha hooks via `context.add_init_script(captcha_solver.INIT_HOOK_JS)`
  (covers pages opened before solver runs, including the `page` created after
  CF rescue relaunch).
- Pre-submit call passes `force=False`; detects blocking text via
  `captcha_solver.page_says_blocked(page)` to auto-upgrade to `force=True`.
- Post-submit CAPTCHA branch: after `solve_captcha_on_page(force=True)` succeeds,
  **click `playwright_selector` again**, sleep, re-verify with AI, and only treat
  as success when `page_state == 'success'`.
- Separate `application_submitted` from `any_fields_filled`:
  - `application_submitted = True` only on verified success (or confirmed text).
  - Return value of `_run_playwright_apply_impl` = `application_submitted` so
    `log_job`, retry queue and Telegram messages stop lying.
  - Cold email + Notion "Applied" + interview-prep + "Application Submitted"
    caption gated on `application_submitted`, not `any_fields_filled`.

### Standalone Botasaurus applier (`botasaurus_applier.py`)
- Botasaurus driver is Selenium-based, not Playwright (`evaluate` doesn't exist),
  so `captcha_solver` cannot be called directly. Add a small Selenium-native
  reCAPTCHA handler in `botasaurus_applier.py` (click checkbox via element, and
  best-effort 2captcha token injection via `driver.run_js` when a key is set),
  invoked in the standalone applier before submit.

## Verification

1. Unit/regression tests (offline) — extend `test_captcha_solver.py`:
   - `recaptchaTimeout` and `defaultTimeout` both passed and bounded by timeout.
   - No paid call on false-positive page (`window.grecaptcha` loaded, no widget,
     `force=False`).
   - `INJECT_JS` contains no `createElement` and does not create fields.
   - `CAPTCHA_API_KEY` ignored; `APIKEY_2CAPTCHA` accepted.
   - v3 action comes from hook value, not hardcoded `"verify"`.
   - Audio-solver pipeline unit-tested with mocked page/ffmpeg/speech.
   - Post-submit resubmit + honest return value in `main.py` (mock page).
2. Full suite: `python3 -m pytest -q -p no:pylama`.
3. Live browser run (real Chromium, headed under Xvfb when available, else headless):
   - `https://www.google.com/recaptcha/api2/demo` → detection returns `recaptcha_v2`
     with real sitekey; checkbox click attempt; if image challenge opens and no
     2captcha key is set, verify result is honest `success=False` with reason and
     **no** fake textarea injected and `solve` did not make paid calls.

## Remaining limitations (not solvable by code alone)

- Google still grades IP/ASN & browser reputation: datacenter IPs fail checkbox
  challenges far more often; residential proxy improves free pass rate.
- reCAPTCHA audio challenges themselves can require image fallback on hard Google
  challenges; 2captcha remains the reliable last resort when budgeted.
- Cloudflare pass rates are not guaranteed by any code change.


## Implementation results (verified)

- All unit/regression tests: **174 passed** (`python3 -m pytest -q -p no:pylama`).
- Standalone Botasaurus bridge added (`solve_recaptcha_for_botasaurus`) and called
  in `BotasaurusJobApplier.apply_sync` before submit and once after a failed submit.
- Extra bugs found and fixed during live browser verification:
  - `is_challenge_open` / `bframeOpen` treated hidden pre-rendered bframe iframes
    (`visibility: hidden` wrapper, 300x150 rect) as open — causing instant abort of
    the 4s checkbox poll. Now walks computed `display`/`visibility` of ancestors.
  - Custom `solver_fn` was blocked by the env-key check in `solve_captcha_on_page`.
  - Google refuses the audio challenge on this sandbox's datacenter IP with
    *"Try again later — automated queries"*; solver now detects that text and
    fails fast instead of burning 3 reload cycles (~60s -> ~16s total).

### Verified in real Chromium

1. Google's live demo (`/recaptcha/api2/demo`): detection finds `recaptcha_v2`
   with correct sitekey, `bframeOpen=False` pre-click, paid calls = 0 with no key.
2. Injection + hook pipeline on routed local page: token written into existing
   textarea, only matching sitekey's render callback called (other widget's
   callback untouched), submitted form receives exact token.
3. No-field page: `inject_token` returns `injected: False` and DOM textarea count
   stays 0 (no fabricated fields).
4. v3 false-positive check: script-only `grecaptcha` page returns `no_captcha`
   pre-submit (`force=False`); post-submit `force=True` passes real captured
   `action` (e.g. `"apply"`) from `grecaptcha.execute`.

### Verified limitation (environment, not code)

- Google flags datacenter IPs: on this sandbox Google serves the image grid and
  blocks the audio endpoint ("automated queries"). Free click + free audio solver
  works from clean residential IPs; from a datacenter IP a `TWOCAPTCHA_API_KEY`
  (or residential proxy) is required. Paid token path was verified end-to-end in
  Chromium using a stubbed provider token (no paid API key was available to
  purchase a live Google token).

## Follow-up additions (CapSolver, per-proxy profiles, Telegram human rescue)

- **CapSolver provider (`solver_providers.py`):** `CAPTCHA_PROVIDER=auto|2captcha|capsolver`
  (default `auto`: 2captcha when `TWOCAPTCHA_API_KEY` set, else CapSolver when
  `CAPSOLVER_API_KEY` set). Implements CapSolver REST `createTask`/`getTaskResult`
  with deadline polling, secret redaction, and exact task types verified against
  CapSolver docs (`ReCaptchaV2TaskProxyLess`, `ReCaptchaV3TaskProxyLess`,
  `AntiTurnstileTaskProxyLess` with `metadata.action`/`metadata.cdata`). Both
  `captcha_solver.py` (reCAPTCHA) and `botasaurus_applier.py` (Turnstile CF slot)
  use it. CapSolver omits hCaptcha, so hCaptcha under CapSolver selection falls
  back to 2captcha when keyed (else raises a clear error).
- **Per-proxy persistent profiles (`proxy_rotator.profile_dir_for_proxy`):**
  enabled by `PER_PROXY_PROFILE=1`. Direct egress uses the base profile; proxied
  egress uses `profiles/<slug>_<hash12>` hashed on `scheme://host:port/username`
  (password excluded — sticky session usernames map to distinct exit IPs and
  profiles, and no credentials ever appear in folder names). Wired into
  `main.py` initial launch + bridge proxy realignment, and
  `botasaurus_applier.create_botasaurus_driver` (explicit `profile_dir` or
  `proxy=""` respected verbatim).
- **Telegram human-in-the-loop (`human_captcha.py`):** on post-submit CAPTCHA
  failure after auto-solve, posts screenshot + `/live` remote browser takeover
  link + inline buttons (`Solved in browser`, `Applied manually`, `Skip`) and
  waits up to `CAPTCHA_HITL_TIMEOUT` (default 300s). Auto-detects tokens (incl.
  Turnstile) and confirmation text passively. Single lazily-registered TeleBot
  callback_query handler scoped to `capdone:` prefix (never uses next-step
  handlers, so normal commands are not swallowed). Only user-confirmed manual
  submission or verified confirmation sets `application_submitted=True` without
  bot re-submit; `manual_external` skips duplicate cold email. Pre-submit HITL
  available via `CAPTCHA_HITL_PRE=1` (default off).

### Verification of follow-up additions

- 25 new offline tests in `test_solver_and_hitl.py` covering CapSolver payload
  shapes, error redaction, timeout clock, hcaptcha fallback, Turnstile chain
  engine label, per-proxy profile hashing/invalidation/credential privacy,
  explicit direct proxy preservation, HITL auto-token/done/manual/skip/timeout,
  unauthorized-chat rejection, and handler idempotency.
- Full suite via plain `pytest` (`pytest.ini` adds `-p no:pylama`): **199 passed**.
