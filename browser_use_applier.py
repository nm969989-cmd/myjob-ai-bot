# -*- coding: utf-8 -*-
"""
🤖 BROWSER-USE AUTONOMOUS JOB APPLIER
=============================================================================
Leverages the `browser-use` AI agent framework powered by Gemini Vision LLM
to visually navigate, autofill, attach resumes, answer screening questions,
and autonomously submit applications across any ATS or career portal.
"""

import os
import sys
import json
import base64
import re
import shutil
import time
import asyncio
import threading
from contextlib import contextmanager
from dotenv import load_dotenv

RECEIPT_FILE = "applier_receipts.json"
_RECEIPT_LOCK = threading.RLock()

# Phrases that indicate a genuine submission confirmation vs. a failed/blocked
# agent run. browser-use may mark history "done" even when the agent could not
# submit (CAPTCHA, login wall, API error), so an explicit positive signal is
# required before recording an Applied row.
_SUBMISSION_CONFIRM_PHRASES = (
    "submitted", "successfully applied", "application sent", "application complete",
    "thank you for applying", "applied successfully", "confirmation received",
)
_SUBMISSION_FAILURE_PHRASES = (
    "could not submit", "cannot submit", "failed to submit", "not submitted",
    "unable to submit", "did not submit", "api key not valid", "blocked by captcha",
    "captcha required", "sign in required", "login required",
)
# Negated wording is not covered by the exact phrases above: "could not be
# submitted", "unable to get the application submitted", "not fully submitted".
_SUBMISSION_NEGATION_RE = re.compile(
    r"\b(?:could\s*not|couldn'?t|cannot|can'?t|unable\s+to|failed\s+to|did\s+not|didn'?t|not)\b"
    r"[^.!?\n]{0,60}?\b(?:submit(?:ted)?|apply|applied|complete(?:d)?|finish(?:ed)?)\b",
    re.I,
)
_SUBMISSION_EXPLICIT_FAILURES = (
    "api key not valid", "api_key_invalid", "invalid api key", "api key expired",
    "blocked by captcha", "captcha required", "captcha blocked", "captcha failed",
    "sign in required", "login required", "verification required",
    "security check", "access denied", "session expired", "permission denied",
)
# Errors that mean the LLM key/provider failed (not the form) and justify
# rotating to the next key in GEMINI_API_KEY.
_KEY_ERROR_RE = re.compile(
    r"(?:api\s*key\s*(?:not\s+valid|invalid|expired)|api_key_invalid|invalid\s+api\s*key|"
    r"resource_exhausted|quota\s*exceeded|rate\s*limit|permission\s*denied|unauthorized|"
    r"\b(?:401|403|429)\b)",
    re.I,
)


def _is_submission_failure(text: str) -> bool:
    """True when the agent summary says (or negates) that submission failed."""
    low = str(text or "").lower().strip()
    if not low:
        return True
    if any(p in low for p in _SUBMISSION_EXPLICIT_FAILURES):
        return True
    return bool(_SUBMISSION_NEGATION_RE.search(low))


def _has_submission_confirmation(text: str) -> bool:
    """True only for an affirmative confirmation with no negated failure."""
    low = str(text or "").lower()
    if _is_submission_failure(low):
        return False
    return any(p in low for p in _SUBMISSION_CONFIRM_PHRASES)


def _looks_like_key_error(text: str) -> bool:
    return bool(_KEY_ERROR_RE.search(str(text or "")))


@contextmanager
def receipt_file_lock():
    """Cross-process advisory lock for applier_receipts.json (POSIX + Windows)."""
    with _RECEIPT_LOCK:
        lock_path = f"{RECEIPT_FILE}.lock"
        fh = None
        try:
            if os.name == "posix":
                import fcntl
                fh = open(lock_path, "a+")
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            if fh is not None:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass

# Ensure UTF-8 output on Windows
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# override=False: a real environment variable (CI secret) must always win over a
# stray local .env file, otherwise a developer's checkout silently shadows prod.
load_dotenv(override=False)

try:
    from browser_use.agent.service import Agent
    from browser_use.llm.google import ChatGoogle
    try:
        from browser_use.browser import BrowserProfile, BrowserSession
    except Exception:
        BrowserProfile = BrowserSession = None
    BROWSER_USE_AVAILABLE = True
    _IMPORT_ERROR = None
except Exception as e:
    BROWSER_USE_AVAILABLE = False
    _IMPORT_ERROR = str(e)
    BrowserProfile = BrowserSession = None

# Injected into the live page before every dry-run step so the final Submit
# click/form submission is blocked in the browser itself, not just by prompt text.
_DRY_RUN_GUARD_JS = r"""
() => {
  if (window.__buDryRunGuardInstalled) return true;
  window.__buDryRunGuardInstalled = true;
  const labelOf = (el) => {
    if (!el) return '';
    const t = (el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || '');
    return String(t).trim().toLowerCase();
  };
  const isSubmitLike = (el) => {
    if (!el) return false;
    const tag = (el.tagName || '').toLowerCase();
    const type = (el.getAttribute && (el.getAttribute('type') || '')).toLowerCase();
    if (tag === 'button' && type === 'submit') return true;
    if (tag === 'input' && (type === 'submit' || type === 'image')) return true;
    const txt = labelOf(el);
    if (!/\b(submit|send application|finish|complete application|apply)\b/.test(txt)) return false;
    const fields = document.querySelectorAll(
      'input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select'
    ).length;
    return fields >= 2;
  };
  const block = (ev) => {
    const target = ev.target && ev.target.closest ? ev.target.closest('button, input, a, [role=button]') : null;
    if (isSubmitLike(target)) {
      ev.preventDefault();
      ev.stopImmediatePropagation();
      ev.stopPropagation();
      window.__buDryRunBlocked = (window.__buDryRunBlocked || 0) + 1;
      console.warn('[DryRunGuard] blocked submit-like click');
    }
  };
  document.addEventListener('click', block, true);
  document.addEventListener('submit', (ev) => {
    ev.preventDefault();
    ev.stopImmediatePropagation();
    window.__buDryRunBlocked = (window.__buDryRunBlocked || 0) + 1;
    console.warn('[DryRunGuard] blocked form submit');
  }, true);
  return true;
}
"""

# browser-use is intentionally absent from requirements.txt: it and
# python-jobspy pin incompatible markdownify versions (==1.2.2 vs <0.14), so
# they cannot be installed into the same environment. python-jobspy powers the
# live scrapers, so it wins. Install browser-use separately to enable this file.
BROWSER_USE_INSTALL_HINT = (
    "browser-use is not installed, so the AI applier is disabled.\n"
    "It cannot share an environment with python-jobspy (conflicting markdownify "
    "pins: browser-use wants ==1.2.2, python-jobspy wants <0.14), which is why it is "
    "not in requirements.txt.\n"
    "To enable it, use a separate environment:\n"
    "    python -m venv .venv-applier\n"
    "    .venv-applier/bin/pip install 'browser-use==0.9.7' pydantic-settings python-dotenv\n"
    "then run:  .venv-applier/bin/python browser_use_applier.py <url> --dry-run"
)


class BrowserUseJobApplier:
    def __init__(
        self,
        profile_path: str = "profile.json",
        resume_path: str = "resume.pdf",
        model_name: str = "gemini-2.5-flash",
        headless: bool = True,
        dry_run: bool = False
    ):
        self.profile_path = profile_path
        self.resume_path = os.path.abspath(resume_path)
        self.model_name = model_name
        self.headless = headless
        # dry_run=True navigates and fills the form but is instructed to stop before
        # the final Submit. Without this the agent submits real applications to real
        # employers with no human confirmation and no undo.
        self.dry_run = dry_run
        self.profile = self._load_profile()
        # Comma-separated GEMINI_API_KEY mirrors main.py's GEMINI_API_KEYS pool:
        # a rejected/rate-limited key can be rotated inside the AI applier too.
        self.gemini_keys = [k.strip() for k in str(os.getenv("GEMINI_API_KEY", "")).split(",") if k.strip()]
        self.gemini_key = self.gemini_keys[0] if self.gemini_keys else ""

    def _load_profile(self) -> dict:
        """Loads candidate profile data from profile.json.

        No personal defaults are baked in. profile.json is .gitignore'd precisely so
        that real contact details never reach a public repo, and this method sends
        whatever is in it to every employer's application form. If it is missing or
        incomplete we fail loudly rather than submitting invented or someone else's
        details.
        """
        required = ("full_name", "email", "phone")
        profile = {}
        if os.path.exists(self.profile_path):
            try:
                with open(self.profile_path, "r", encoding="utf-8") as f:
                    profile = json.load(f) or {}
            except Exception as e:
                print(f"[BrowserUseApplier] Error loading profile: {e}")
                profile = {}

        missing = [k for k in required if not str(profile.get(k, "")).strip()]
        if missing:
            raise FileNotFoundError(
                f"[BrowserUseApplier] {self.profile_path} is missing required field(s): "
                f"{', '.join(missing)}. Create it before running an application so the "
                f"agent submits your real details (it is .gitignore'd on purpose)."
            )

        if not profile.get("first_name"):
            parts = str(profile.get("full_name", "")).split()
            profile["first_name"] = parts[0] if parts else "Candidate"
            profile["last_name"] = " ".join(parts[1:]) if len(parts) > 1 else ""
        profile.setdefault("last_name", "")

        return profile

    @staticmethod
    def _profile_value(profile: dict, *keys: str, default: str = "Not specified") -> str:
        """First non-empty profile value across accepted key aliases."""
        for key in keys:
            val = profile.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        return default

    def _build_task_prompt(self, job_url: str, job_title: str = None, company: str = None) -> str:
        """Constructs an exhaustive, clear task prompt for the AI vision agent."""
        p = self.profile
        _missing = "Not provided — leave blank if optional; never type 'None'"
        has_resume = os.path.exists(self.resume_path)
        resume_file = self.resume_path if has_resume else ""
        resume_block = (resume_file if has_resume
                        else "No resume file available — skip optional resume upload fields.")
        notice = self._profile_value(p, "notice_period", "notice", default=_missing)
        experience = self._profile_value(p, "experience_years", "experience", default=_missing)
        current_salary = self._profile_value(p, "current_salary", "current_ctc", default=_missing)
        expected_salary = self._profile_value(p, "expected_salary", "expected_ctc", default=_missing)
        work_auth = self._profile_value(p, "work_authorization", "india_work_authorization",
                                        default="Answer truthfully from the candidate profile; do not assume")
        visa = self._profile_value(p, "visa_sponsorship", "requires_sponsorship",
                                   default="Answer truthfully from the candidate profile; do not assume")
        cgpa = self._profile_value(p, "cgpa", "gpa", default=_missing)
        degree = self._profile_value(p, "degree", "qualification", "highest_qualification", default=_missing)
        location = self._profile_value(p, "location", default=_missing)
        linkedin = self._profile_value(p, "linkedin", default=_missing)
        github = self._profile_value(p, "github", default=_missing)
        portfolio = self._profile_value(p, "portfolio", "website", default=_missing)
        skills = self._profile_value(p, "skills", default=_missing)
        about = self._profile_value(p, "about", "summary", default=_missing)

        if self.dry_run:
            final_step_instructions = (
                "8. *** DRY RUN — DO NOT SUBMIT. *** You are on the final review page.\n"
                "   Do NOT click Submit, Submit Application, Finish, or any control that "
                "commits the application.\n"
                "   Instead, capture a screenshot of the completed review page and stop.\n"
                "   Then report: the fields you filled, any unanswered required question, "
                "and anything you were unsure about."
            )
        else:
            final_step_instructions = (
                "8. When on the final review page, click 'Submit', 'Submit Application', "
                "or 'Finish'.\n"
                "   Submitting is irreversible — only click after confirming every required "
                "field is filled and correct."
            )

        prompt = f"""
You are an expert Autonomous Job Application Agent representing {p.get('full_name')}.
Your goal is to apply for the job opportunity at: {job_url}

Target Role: {job_title or 'Software Engineer / Developer'}
Target Company: {company or 'Hiring Company'}

Candidate Profile Details:
- Full Name: {p.get('full_name')}
- First Name: {p.get('first_name')}
- Last Name: {p.get('last_name')}
- Email: {p.get('email')}
- Phone: {p.get('phone')}
- Location / Address: {location}
- LinkedIn: {linkedin}
- GitHub: {github}
- Portfolio / Website: {portfolio}
- Total Experience: {experience}
- Primary Skills: {skills}
- Summary / Cover Letter: {about}
- Notice Period: {notice}
- Current CTC / Salary: {current_salary}
- Expected CTC / Salary: {expected_salary}
- Degree / Qualification: {degree}
- CGPA / GPA: {cgpa}
- Work Authorization: {work_auth}
- Visa Sponsorship: {visa}

Resume File Path:
{resume_block}

Instructions for the Application:
1. Navigate directly to {job_url}.
2. Look for any 'Apply', 'Apply Now', 'Easy Apply', 'Submit Application', or job application form. Click it.
3. If presented with sign-in or guest application options, choose 'Apply as Guest' or proceed without account creation if possible.
4. Fill in all standard personal details:
   - Full Name, First Name, Last Name
   - Email address, Phone number
   - Current city / location: {location}
   - LinkedIn and GitHub URLs
5. When encountering a file upload button or input for 'Resume', 'CV', or 'Curriculum Vitae', upload the resume from:
   {resume_block}
6. Answer screening questions accurately using ONLY the candidate profile above:
   - Work authorization / right to work -> {work_auth}
   - Visa sponsorship -> {visa}
   - Notice period -> {notice}
   - Years of experience -> {experience}
   - Current CTC / salary -> {current_salary}
   - Expected CTC / salary -> {expected_salary}
   - Degree / qualification -> {degree}; CGPA / GPA -> {cgpa}
   - "Why do you want to join / describe yourself?" -> Provide a concise 2-sentence summary based on the candidate's skills and passion for engineering.
   Never invent or hardcode values that contradict the profile (e.g. do not say
   "Immediate" or "Fresher" unless the profile says so). If a required answer is
   absent from the profile, leave it blank or pick the closest neutral option.
7. Advance through any multi-step forms ('Next', 'Continue', 'Review').
{final_step_instructions}
9. Check for the final confirmation message (e.g. 'Application submitted', 'Thank you for applying', or confirmation tick).
10. Once confirmed, conclude with a brief summary of actions taken and final submission status.
"""
        return prompt.strip()

    def _browser_profile_kwargs(self) -> dict:
        """BrowserProfile kwargs so AI runs share proxy, profile, and Turnstile patch."""
        kwargs = {
            "headless": bool(self.headless),
            "keep_alive": False,
            "enable_default_extensions": False,
            "args": ["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        }
        udd = os.getenv("BROWSER_USE_USER_DATA_DIR", "").strip()
        if not udd:
            udd = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_use_profile")
        kwargs["user_data_dir"] = udd
        proxy = os.getenv("PLAYWRIGHT_PROXY", "").strip()
        if proxy:
            try:
                from browser_use.browser.profile import ProxySettings
                kwargs["proxy"] = ProxySettings(server=proxy)
            except Exception:
                kwargs["proxy"] = {"server": proxy}
        ext_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "extensions", "turnstile_patcher")
        if os.path.isfile(os.path.join(ext_dir, "manifest.json")):
            kwargs["args"].append(f"--load-extension={ext_dir}")
        exe = os.getenv("BROWSER_USE_CHROMIUM_PATH", "").strip()
        if exe:
            kwargs["executable_path"] = exe
        return kwargs

    def _build_browser_session(self):
        """Create a BrowserSession with persistent profile/proxy/Turnstile support."""
        if BrowserProfile is None or BrowserSession is None:
            return None
        try:
            profile = BrowserProfile(**self._browser_profile_kwargs())
            return BrowserSession(browser_profile=profile)
        except Exception as exc:
            print(f"[BrowserUse] Could not create persistent browser session (using defaults): {str(exc)[:140]}")
            return None

    async def apply_async(
        self,
        job_url: str,
        job_title: str = None,
        company: str = None,
        step_callback = None
    ) -> dict:
        """
        Executes the autonomous browser-use agent on the target job URL.
        """
        if not BROWSER_USE_AVAILABLE:
            return {
                "status": "error",
                "message": f"browser-use library not initialized: {_IMPORT_ERROR}\n\n{BROWSER_USE_INSTALL_HINT}",
                "job_url": job_url
            }

        keys = list(self.gemini_keys)
        if self.gemini_key and self.gemini_key not in keys:
            keys.insert(0, self.gemini_key)
        if not keys:
            return {
                "status": "error",
                "message": "GEMINI_API_KEY is not set in environment or .env",
                "job_url": job_url
            }

        start_time = time.time()
        task_prompt = self._build_task_prompt(job_url, job_title, company)
        
        # Ensure screenshots folder exists
        os.makedirs("screenshots", exist_ok=True)
        screenshot_name = f"apply_{int(start_time)}.png"
        screenshot_path = os.path.join("screenshots", screenshot_name)

        print("\n" + "=" * 60)
        mode = "DRY RUN (will NOT submit)" if self.dry_run else "LIVE APPLY"
        print(f"🤖 [BrowserUse] {mode} — {company or 'Company'} - {job_title or 'Job'}")
        print(f"🔗 URL: {job_url}")
        print("=" * 60)

        available_files = [self.resume_path] if os.path.exists(self.resume_path) else []

        browser_session = self._build_browser_session()
        step_counter = [0]
        last_screenshot_b64 = [""]
        async def on_step(state, output, step_idx):
            step_counter[0] += 1
            # browser-use 0.9.7 exposes thinking/next_goal/evaluation_previous_goal
            # (and a current_state property returning AgentBrain with .thinking).
            thought = ""
            for _attr in ("thinking", "next_goal", "evaluation_previous_goal", "memory"):
                _val = getattr(output, _attr, None)
                if _val:
                    thought = str(_val)
                    break
            if not thought:
                cur_state = getattr(output, "current_state", None)
                if isinstance(cur_state, dict):
                    thought = str(cur_state.get("thinking") or cur_state.get("thought") or "")
                elif cur_state is not None:
                    thought = str(getattr(cur_state, "thinking", "") or getattr(cur_state, "thought", ""))
            print(f"  [Step {step_counter[0]}] {str(thought or '')[:100]}")
            # Dry run: block submit-like clicks/form submits inside the page itself.
            if self.dry_run and browser_session is not None:
                try:
                    _page = await browser_session.get_current_page()
                    if _page is not None:
                        await _page.evaluate(_DRY_RUN_GUARD_JS)
                except Exception:
                    pass
            # Keep the latest browser screenshot as a fallback proof source.
            try:
                shot = getattr(state, "screenshot", None)
                if isinstance(shot, str) and len(shot) > 100:
                    last_screenshot_b64[0] = shot
            except Exception:
                pass
            if step_callback and callable(step_callback):
                try:
                    await step_callback(step_counter[0], thought)
                except Exception:
                    pass

        for key_idx, api_key in enumerate(keys):
            try:
                llm = ChatGoogle(
                    model=self.model_name,
                    api_key=api_key,
                    temperature=0.2
                )
                agent_kwargs = dict(
                    task=task_prompt,
                    llm=llm,
                    use_vision=True,
                    available_file_paths=available_files,
                    register_new_step_callback=on_step,
                    max_actions_per_step=4,
                    directly_open_url=True,
                    sensitive_data={
                        "email": self.profile.get("email", ""),
                        "phone": self.profile.get("phone", "")
                    },
                )
                if browser_session is not None:
                    agent_kwargs["browser_session"] = browser_session
                agent = Agent(**agent_kwargs)

                # Run agent loop
                history = await agent.run(max_steps=18)
                duration = int(time.time() - start_time)

                # Persist the last browser screenshot for F3 proof + Telegram preview.
                self._save_history_screenshot(history, screenshot_path, last_screenshot_b64[0])

                is_done = bool(history.is_done()) if hasattr(history, "is_done") else False
                final_result = history.final_result() if hasattr(history, "final_result") else ""
                result_text = str(final_result).strip() if final_result is not None else ""
                lower_text = result_text.lower()

                # A provider/auth error can end the run without raising; rotate keys.
                if _looks_like_key_error(result_text) and key_idx < len(keys) - 1:
                    print(f"⚠️ [BrowserUse] Gemini key #{key_idx + 1}/{len(keys)} rejected in result — rotating to next key.")
                    continue

                # browser-use can mark history "done" after repeated API/auth failures,
                # CAPTCHA walls, or a negated submission narrative — require a real
                # affirmative confirmation before recording an Applied row.
                agent_failed = (
                    not result_text
                    or _is_submission_failure(result_text)
                    or (step_counter[0] == 0 and not _has_submission_confirmation(result_text))
                )
                confirmed = (
                    is_done and not agent_failed and not self.dry_run
                    and _has_submission_confirmation(result_text)
                )

                # A dry run never submitted anything, so it must not be recorded as applied
                # or the dedup list would suppress the real attempt later.
                if self.dry_run:
                    return {
                        "status": "error" if agent_failed else "dry_run",
                        "dry_run": True,
                        "submitted": False,
                        "message": result_text or "AI agent stopped before filling the form (check GEMINI_API_KEY)",
                        "duration_seconds": duration,
                        "steps_taken": step_counter[0],
                        "job_url": job_url,
                        "company": company,
                        "role": job_title,
                        "screenshot": screenshot_path if os.path.exists(screenshot_path) else None
                    }

                # Only record when the agent actually confirmed task completion.
                # "incomplete" (is_done=False) or a failed run must never be logged Applied.
                if confirmed:
                    self._record_applied_job(job_url, job_title or "Software Developer", company or "Company", "Auto-Applied via Browser-Use AI Agent")

                return {
                    "status": "success" if confirmed else "incomplete",
                    "dry_run": False,
                    "submitted": bool(confirmed),
                    "message": result_text or "AI agent did not confirm submission",
                    "duration_seconds": duration,
                    "steps_taken": step_counter[0],
                    "job_url": job_url,
                    "company": company,
                    "role": job_title,
                    "screenshot": screenshot_path if os.path.exists(screenshot_path) else None
                }

            except Exception as e:
                err_text = str(e)
                if _looks_like_key_error(err_text) and key_idx < len(keys) - 1:
                    print(f"⚠️ [BrowserUse] Gemini key #{key_idx + 1}/{len(keys)} rejected — rotating to next key.")
                    continue
                print(f"⚠️ [BrowserUse] Execution error: {e}")
                return {
                    "status": "error",
                    "submitted": False,
                    "message": f"Browser-Use execution error: {err_text}",
                    "job_url": job_url,
                    "company": company
                }

    def apply_sync(self, job_url: str, job_title: str = None, company: str = None) -> dict:
        """Synchronous wrapper for thread-based execution (Telegram Bot)."""
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

        if loop.is_running():
            # If already running in another thread
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as pool:
                result = pool.submit(asyncio.run, self.apply_async(job_url, job_title, company)).result()
                return result
        else:
            return loop.run_until_complete(self.apply_async(job_url, job_title, company))

    @staticmethod
    def _save_history_screenshot(history, dest_path: str, fallback_b64: str = "") -> bool:
        """Write the last browser screenshot from browser-use history to ``dest_path``.

        Tries ``screenshot_paths()`` first (already on disk), then ``screenshots()``
        (base64), then the last screenshot captured by the step callback. Never
        raises; returns True only when a valid PNG was written.
        """
        try:
            os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
            b64 = ""
            paths = []
            if history is not None and hasattr(history, "screenshot_paths"):
                try:
                    paths = history.screenshot_paths(n_last=1, return_none_if_not_screenshot=False) or []
                except Exception:
                    paths = []
            for p in reversed(paths):
                if p and os.path.isfile(p):
                    shutil.copyfile(p, dest_path)
                    return True
            if history is not None and hasattr(history, "screenshots"):
                try:
                    shots = history.screenshots(n_last=1, return_none_if_not_screenshot=False) or []
                    for s in reversed(shots):
                        if isinstance(s, str) and len(s) >= 16:
                            b64 = s
                            break
                except Exception:
                    pass
            b64 = b64 or fallback_b64
            if b64:
                try:
                    raw = base64.b64decode(b64)
                    if raw.startswith(b"\x89PNG"):
                        with open(dest_path, "wb") as f:
                            f.write(raw)
                        return True
                except Exception:
                    pass
        except Exception as e:
            print(f"[BrowserUseApplier] Could not save screenshot: {str(e)[:120]}")
        return False

    def _record_applied_job(self, url: str, role: str, company: str, note: str):
        """Record a confirmed submission through the single shared accounting funnel.

        In-process (main's venv): call ``main.log_job`` directly so stats_daily.json,
        the 5-column CSV log, applied_jobs.json dedup list, and lifecycle tracker are
        updated atomically under file_lock.

        Standalone (.venv-applier subprocess): main's dependencies are unavailable,
        so append a receipt that ``main.drain_applier_receipts()`` consumes exactly
        once and routes into the same ``log_job`` funnel. Never double-log.
        """
        full_note = f"{company} — {note}" if company and company != "Company" else note
        role = role or "AI Agent Application"
        main_mod = sys.modules.get("main")
        if main_mod is not None and hasattr(main_mod, "log_job"):
            try:
                main_mod.log_job(url, role, True, full_note, company=company or None)
                return
            except Exception as e:
                print(f"[BrowserUseApplier] Error recording applied job: {e}")
                return
        try:
            with receipt_file_lock():
                receipts = []
                if os.path.isfile(RECEIPT_FILE):
                    try:
                        with open(RECEIPT_FILE, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        if isinstance(data, list):
                            receipts = data
                    except Exception:
                        receipts = []
                receipts.append({"url": url, "role": role, "company": company or "",
                                 "note": full_note, "ts": time.time()})
                tmp = f"{RECEIPT_FILE}.{os.getpid()}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(receipts[-200:], f, indent=2)
                os.replace(tmp, RECEIPT_FILE)
        except Exception as e:
            print(f"[BrowserUseApplier] Error writing submission receipt: {e}")


def run_browser_use_apply(job_url: str, job_title: str = None, company: str = None,
                          dry_run: bool = False) -> dict:
    """Convenience helper function for importing directly into other modules."""
    applier = BrowserUseJobApplier(dry_run=dry_run)
    return applier.apply_sync(job_url, job_title, company)


if __name__ == "__main__":
    import argparse

    _ap = argparse.ArgumentParser(description="Autonomous job applier (browser-use + Gemini Vision)")
    _ap.add_argument("url", help="Job / application URL")
    _ap.add_argument("--role", default=None)
    _ap.add_argument("--company", default=None)
    _ap.add_argument("--dry-run", action="store_true",
                     help="Fill the form but DO NOT submit. Always use this first.")
    _ap.add_argument("--result-file", default=None,
                     help="Write the final JSON result here (used by main.py subprocess bridge).")
    _args = _ap.parse_args()

    print(f"Applying to {_args.url} ({'DRY RUN - will not submit' if _args.dry_run else 'LIVE'})")
    _res = {"status": "error", "submitted": False, "message": "Unknown error", "job_url": _args.url}
    try:
        _applier = BrowserUseJobApplier(dry_run=_args.dry_run)
        _res = _applier.apply_sync(_args.url, _args.role, _args.company)
    except Exception as _exc:
        _res = {"status": "error", "submitted": False,
                "message": f"Browser-Use execution error: {str(_exc)[:200]}", "job_url": _args.url}
    finally:
        if _args.result_file:
            try:
                _tmp = f"{_args.result_file}.tmp"
                with open(_tmp, "w", encoding="utf-8") as _f:
                    json.dump(_res, _f, indent=2)
                os.replace(_tmp, _args.result_file)
            except Exception as _werr:
                print(f"[BrowserUseApplier] Could not write result file: {_werr}")
        print("\nResult:", json.dumps(_res, indent=2))
