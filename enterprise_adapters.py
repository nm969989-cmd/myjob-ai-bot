import os
import re
import time
import random
import secrets
import string
import imaplib
import email as email_lib

# Local credential store (0600 perms; gitignored). Plaintext at rest — protect host access.
VAULT_FILE = "enterprise_vault.txt"

def save_to_vault(platform, url, email, password):
    """Append generated credentials to the local store restricted to owner-only (0600)."""
    try:
        fd = os.open(VAULT_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(f"[{platform}] {url} | {email} | {password}\n")
            os.chmod(VAULT_FILE, 0o600)
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            raise
    except Exception as e:
        print(f"[Vault] Error saving: {e}")

def generate_secure_password():
    """Generates a cryptographically random password passing enterprise complexity rules."""
    chars = string.ascii_letters + string.digits + "!@#$%^&*"
    while True:
        pwd = ''.join(secrets.choice(chars) for _ in range(16))
        if (any(c.islower() for c in pwd) and any(c.isupper() for c in pwd) and
            any(c.isdigit() for c in pwd) and any(c in "!@#$%^&*" for c in pwd)):
            return pwd

def resolve_resume_path(profile=None):
    """
    Finds the valid resume path across OS platforms, case variations, profile settings,
    and environment variables.
    """
    candidates = []
    if profile:
        if profile.get("resume_path"):
            candidates.append(profile.get("resume_path"))
        if profile.get("resume"):
            candidates.append(profile.get("resume"))
    env_resume = os.environ.get("RESUME_FILE")
    if env_resume:
        candidates.append(env_resume)
    candidates.extend([
        "Resume.pdf", "resume.pdf", "Resume.PDF",
        "Resume.docx", "resume.docx", "cv.pdf", "CV.pdf"
    ])
    for c in candidates:
        if c and os.path.exists(c):
            return os.path.abspath(c)
    return None

# ─────────────────────────────────────────────────────
# FEATURE 3: IMAP OTP READER
# ─────────────────────────────────────────────────────
def fetch_otp_from_email(bot_email, bot_password, search_keyword="verify", timeout=60):
    """
    Logs into Gmail via IMAP and fetches the latest 6-digit OTP or magic link.
    Tries for up to `timeout` seconds. Returns the OTP string or None.
    """
    print(f"[IMAP OTP] Waiting for verification email (keyword: '{search_keyword}')...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
            mail.login(bot_email, bot_password)
            mail.select("INBOX")

            # Search for recent unseen emails from the last 2 minutes
            _, data = mail.search(None, f'(UNSEEN SUBJECT "{search_keyword}")')
            ids = data[0].split()

            if ids:
                # Get the most recent one
                _, msg_data = mail.fetch(ids[-1], "(RFC822)")
                raw = msg_data[0][1]
                msg = email_lib.message_from_bytes(raw)

                body = ""
                if msg.is_multipart():
                    for part in msg.walk():
                        ctype = part.get_content_type()
                        if ctype in ("text/plain", "text/html"):
                            try:
                                body += part.get_payload(decode=True).decode("utf-8", errors="ignore")
                            except Exception:
                                pass
                else:
                    body = msg.get_payload(decode=True).decode("utf-8", errors="ignore")

                # Look for 6-digit OTP code
                otp_match = re.search(r'\b(\d{6})\b', body)
                if otp_match:
                    otp = otp_match.group(1)
                    print(f"[IMAP OTP] ✅ Found OTP: {otp}")
                    mail.logout()
                    return otp

                # Look for magic verification link
                link_match = re.search(r'https?://[^\s"\'<>]+(?:verify|confirm|activate|token)[^\s"\'<>]*', body, re.IGNORECASE)
                if link_match:
                    link = link_match.group(0)
                    print(f"[IMAP OTP] ✅ Found magic link: {link[:80]}...")
                    mail.logout()
                    return f"MAGIC_LINK:{link}"

            mail.logout()
        except Exception as e:
            print(f"[IMAP OTP] Retry error: {e}")
        time.sleep(5)

    print("[IMAP OTP] ⏰ Timed out waiting for OTP email.")
    return None

# ─────────────────────────────────────────────────────
# FEATURE 1: LEVER ADAPTER (Enhanced)
# ─────────────────────────────────────────────────────
def normalize_adapter_result(res):
    """
    Normalize adapter return values into a single contract:
      {"status": "submitted_confirmed" | "filled_handoff" | "failed", "detail": str}
    Legacy booleans are accepted: True -> filled_handoff (never assumed submitted).
    """
    if isinstance(res, dict):
        status = res.get("status")
        if status not in ("submitted_confirmed", "filled_handoff", "failed"):
            status = "failed"
        return {"status": status, "detail": str(res.get("detail", ""))[:200]}
    if res is True:
        return {"status": "filled_handoff", "detail": "legacy_true_handoff"}
    return {"status": "failed", "detail": "adapter_failed_or_exception"}


def _scope_candidates(page):
    out = [page]
    main_frame = getattr(page, "main_frame", None)
    try:
        for fr in (getattr(page, "frames", None) or []):
            if main_frame is not None and fr is main_frame:
                continue
            out.append(fr)
    except Exception:
        pass
    return out


def _has_matching_field(scope, sels, require_form=False):
    for s in sels:
        try:
            loc = scope.locator(s).first
            if loc.count() == 0 or not loc.is_visible():
                continue
            if require_form:
                try:
                    if not loc.evaluate("el => !!el.closest('form')"):
                        continue
                except Exception:
                    pass
            return True
        except Exception:
            continue
    return False


def _resolve_adapter_scope(page, selectors, max_rounds: int = 6):
    """Return main page or the child frame containing the real job form fields.

    Specific selectors are checked before weak ones (e.g. generic ``input[type='file']``
    or ``#email`` can exist on an outer page's newsletter/footer widget). Matches
    inside a ``<form>`` are preferred over loose page widgets. Uses an iteration
    bound (not wall-clock) so tests that stub time.sleep stay fast.
    """
    sels = list(selectors or [])
    strong = [x for x in sels if "type='file'" not in x and 'type="file"' not in x]
    weak = [x for x in sels if x not in strong] or sels
    tiers = ([strong, weak] if strong else [weak])
    rounds = max(1, int(max_rounds))

    for t_idx, tier in enumerate(tiers):
        if not tier:
            continue
        attempts = rounds if t_idx == 0 else 1
        for require_form in (True, False):
            for attempt in range(attempts):
                for scope in _scope_candidates(page):
                    if _has_matching_field(scope, tier, require_form=require_form):
                        return scope
                if attempt < attempts - 1:
                    time.sleep(0.4)
    return page


def _profile_location(profile):
    profile = profile or {}
    return (
        profile.get("location")
        or profile.get("current_location")
        or profile.get("city")
        or ""
    ).strip()


def _neutral_lever_comment(profile):
    skills = str(profile.get("skills") or "").strip()
    exp = str(profile.get("experience_years") or "").strip()
    summary = str(profile.get("summary") or "").strip()
    if summary:
        return summary[:600]
    parts = []
    if exp and exp not in ("0", "0.0"):
        parts.append(f"{exp} years of professional experience")
    if skills:
        parts.append(f"skills in {skills}")
    if not parts:
        return "I am very interested in this role and would welcome the chance to discuss how I can contribute."
    return "Background includes " + " and ".join(parts) + "."


def _select_prefer_not_to_say(page, selectors):
    """Select an explicit 'prefer not to say'/'decline' option — never blind index=1."""
    js = """
    (sel) => {
      for (const s of sel) {
        const el = document.querySelector(s);
        if (!el || el.tagName.toLowerCase() !== 'select') continue;
        const opts = Array.from(el.options || []);
        const match = opts.find(o => /prefer not|decline|do not wish|don't wish|choose not/i.test(o.textContent || ''));
        if (match) {
          el.value = match.value;
          el.dispatchEvent(new Event('change', {bubbles: true}));
          return true;
        }
      }
      return false;
    }
    """
    try:
        return bool(page.evaluate(js, selectors))
    except Exception:
        return False


def execute_lever_adapter(page, profile):
    """
    Pre-fill adapter for Lever (jobs.lever.co).
    Fills standard fields deterministically and hands back to the AI loop
    for custom questions, CAPTCHA, and verified submission.
    Returns a status dict (never claims submission by itself).
    """
    print("[Lever Adapter] Intercepting Lever application...")
    try:
        # 1. Click "Apply for this job" if it's the landing page
        apply_btn = page.locator("a.postings-btn, button.postings-btn, a:has-text('Apply for this job'), button:has-text('Apply for this job')").first
        if apply_btn.is_visible(timeout=3000):
            apply_btn.click()
            time.sleep(2.5)

        # Prefer a child frame if the form is rendered inside an embedded ATS iframe
        scope = _resolve_adapter_scope(
            page, ["input[name='name']", "input[name='email']", "input[type='file']"], max_rounds=3
        )

        # 2. Upload Resume
        uploaded = []
        resume_input = scope.locator("input[type='file'][name='resume'], input[type='file']").first
        if resume_input.is_visible(timeout=2000):
            resume_path = resolve_resume_path(profile)
            if resume_path:
                print(f"[Lever Adapter] Uploading resume: {resume_path}")
                resume_input.set_input_files(resume_path)
                uploaded.append(resume_path)
                time.sleep(3.0)
            else:
                print("[Lever Adapter] ⚠️ Resume file not found.")

        # 3. Fill standard fields with React-compatible native setter
        filled_fields = []
        def lever_fill(selector, value):
            if not value:
                return
            try:
                el = scope.locator(selector).first
                if el.is_visible(timeout=1000):
                    el.click()
                    time.sleep(0.2)
                    el.fill(str(value))
                    # Fire React synthetic events
                    scope.evaluate("""
                        ([sel, val]) => {
                            const el = document.querySelector(sel);
                            if (!el) return;
                            const niv = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')
                                     || Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
                            if (niv) niv.set.call(el, val);
                            ['input','change','blur'].forEach(ev =>
                                el.dispatchEvent(new Event(ev, {bubbles: true}))
                            );
                        }
                    """, [selector, str(value)])
                    filled_fields.append(selector)
            except Exception as ex:
                print(f"[Lever Adapter] Field {selector} skipped: {ex}")

        mapping = {
            "input[name='name']":              profile.get("full_name", profile.get("name", "")),
            "input[name='email']":             profile.get("email", ""),
            "input[name='phone']":             profile.get("phone", ""),
            "input[name='org']":               profile.get("company", ""),
            "input[name='urls[LinkedIn]']":    profile.get("linkedin", ""),
            "input[name='urls[GitHub]']":      profile.get("github", ""),
            "input[name='urls[Portfolio]']":   profile.get("portfolio", ""),
            "textarea[name='comments']":       _neutral_lever_comment(profile),
        }
        for selector, value in mapping.items():
            lever_fill(selector, value)
            time.sleep(random.uniform(0.2, 0.5))

        if not filled_fields and not uploaded:
            print("[Lever Adapter] ⚠️ No Lever form fields matched on this page; handing to generic flow.")
            return {"status": "failed", "detail": "no_lever_fields_matched"}
        print("[Lever Adapter] Core fields pre-filled. Handing back to AI engine for custom questions & verified submit...")
        return {"status": "filled_handoff", "detail": "lever_core_prefilled"}
    except Exception as e:
        print(f"[Lever Adapter] Failed: {e}")
        return {"status": "failed", "detail": str(e)[:120]}

# ─────────────────────────────────────────────────────
# FEATURE 1: GREENHOUSE ADAPTER (NEW)
# ─────────────────────────────────────────────────────
def execute_greenhouse_adapter(page, profile, bot_email=None, bot_password=None):
    """
    Dedicated adapter for Greenhouse.io (boards.greenhouse.io / grnh.se).
    Greenhouse forms are highly predictable — 100% accurate direct field mapping.
    No AI needed for standard fields, AI only for custom questions.
    """
    print("[Greenhouse Adapter] Intercepting Greenhouse application...")
    try:
        # 1. Click "Apply for this Position" if on job landing page
        for btn_text in ["Apply for this Position", "Apply Now", "Apply"]:
            btn = page.locator(f"a:has-text('{btn_text}'), button:has-text('{btn_text}')").first
            try:
                if btn.is_visible(timeout=2000):
                    btn.click()
                    time.sleep(2.5)
                    break
            except Exception:
                pass

        # Scope to child frame if Greenhouse form is inside an embedded iframe
        # (e.g. employer career page loading embed/job_app after clicking Apply).
        scope = _resolve_adapter_scope(
            page,
            ["#first_name", "#email", "#job_application_email", "input[type='file']"],
            max_rounds=6,
        )

        filled_fields = []
        def gh_fill(selector, value):
            """Fill a Greenhouse field and fire all necessary events."""
            if not value:
                return False
            try:
                el = scope.locator(selector).first
                if el.is_visible(timeout=1500):
                    el.scroll_into_view_if_needed()
                    el.click()
                    time.sleep(0.15)
                    tag = el.evaluate("el => el.tagName.toLowerCase()")
                    if tag == "select":
                        try:
                            el.select_option(label=str(value))
                        except Exception:
                            try:
                                el.select_option(value=str(value))
                            except Exception:
                                el.select_option(index=1)
                    else:
                        el.fill(str(value))
                        scope.evaluate("""
                            ([sel, val]) => {
                                const el = document.querySelector(sel);
                                if (!el) return;
                                const niv = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')
                                         || Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
                                if (niv) niv.set.call(el, val);
                                ['input','change','blur'].forEach(ev =>
                                    el.dispatchEvent(new Event(ev, {bubbles: true}))
                                );
                            }
                        """, [selector, str(value)])
                    time.sleep(random.uniform(0.2, 0.5))
                    filled_fields.append(selector)
                    return True
            except Exception as ex:
                print(f"[Greenhouse Adapter] Skipping {selector}: {ex}")
            return False

        # 2. Core field mappings — Greenhouse uses predictable IDs
        full_name  = profile.get("full_name", profile.get("name", ""))
        name_parts = full_name.strip().split(" ", 1)
        first_name = name_parts[0] if name_parts else ""
        last_name  = name_parts[1] if len(name_parts) > 1 else ""

        gh_fill("#first_name",                  first_name)
        gh_fill("#last_name",                   last_name)
        gh_fill("#email",                       profile.get("email", ""))
        gh_fill("#phone",                       profile.get("phone", ""))
        gh_fill("#job_application_phone",       profile.get("phone", ""))

        # LinkedIn / Portfolio / Website
        gh_fill("input[name*='linkedin']",      profile.get("linkedin", ""))
        gh_fill("input[name*='LinkedIn']",      profile.get("linkedin", ""))
        gh_fill("input[name*='github']",        profile.get("github", ""))
        gh_fill("input[name*='website']",       profile.get("portfolio", profile.get("github", "")))
        gh_fill("input[name*='portfolio']",     profile.get("portfolio", ""))
        gh_fill("input[placeholder*='LinkedIn']", profile.get("linkedin", ""))

        # Location — strictly from candidate profile (never hardcoded city)
        loc = _profile_location(profile)
        if loc:
            gh_fill("input[name*='location']",      loc)
            gh_fill("input[placeholder*='City']",   loc)
            gh_fill("#job_application_location",    loc)

        # 3. Upload Resume
        uploaded = []
        for resume_sel in [
            "input[type='file'][name*='resume']",
            "input[type='file'][id*='resume']",
            "input[type='file'][name*='cv']",
            "input[type='file']",
        ]:
            try:
                file_el = scope.locator(resume_sel).first
                if file_el.count() > 0:
                    resume_path = resolve_resume_path(profile)
                    if resume_path:
                        # Force-unhide the element if hidden
                        try:
                            scope.evaluate(f"document.querySelector('{resume_sel}').style.display='block'")
                        except Exception:
                            pass
                        file_el.set_input_files(resume_path)
                        uploaded.append(resume_path)
                        print(f"[Greenhouse Adapter] ✅ Resume uploaded via {resume_sel}")
                        time.sleep(2.5)
                        break
                    else:
                        print("[Greenhouse Adapter] ⚠️ Resume file not found.")
            except Exception:
                continue

        # 4. Handle EEO/demographic dropdowns (select first non-empty option)
        eeo_selectors = [
            "select[id*='gender']", "select[name*='gender']",
            "select[id*='race']",   "select[name*='race']",
            "select[id*='veteran']", "select[name*='veteran']",
            "select[id*='disability']", "select[name*='disability']",
        ]
        _select_prefer_not_to_say(scope, eeo_selectors)

        if not filled_fields and not uploaded:
            print("[Greenhouse Adapter] ⚠️ No Greenhouse form fields matched on this page; handing to generic flow.")
            return {"status": "failed", "detail": "no_greenhouse_fields_matched"}
        # 5. Do NOT click submit prematurely (custom required questions and CAPTCHA
        # are usually still empty). Hand off to the AI loop which completes custom
        # questions, solves CAPTCHA, submits, and verifies confirmation honestly.
        print("[Greenhouse Adapter] Core fields + resume pre-filled. Handing off for custom questions & verified submit...")
        return {"status": "filled_handoff", "detail": "greenhouse_core_prefilled"}

    except Exception as e:
        print(f"[Greenhouse Adapter] Failed: {e}")
        return {"status": "failed", "detail": str(e)[:120]}

# ─────────────────────────────────────────────────────
# WORKDAY ADAPTER (Enhanced with OTP)
# ─────────────────────────────────────────────────────
def execute_workday_adapter(page, profile, bot_email, bot_password):
    """
    Advanced Workday adapter.
    Handles Apply, account creation, OTP email verification, consent checkboxes.
    """
    print("[Workday Adapter] Intercepting Workday application...")
    try:
        # 1. Click Apply -> Apply Manually
        apply_btn = page.locator("a:has-text('Apply'), button:has-text('Apply'), [data-automation-id='apply']").first
        if apply_btn.is_visible(timeout=5000):
            apply_btn.click()
            time.sleep(2.0)
            manual_btn = page.locator("a:has-text('Apply Manually'), button:has-text('Apply Manually'), [data-automation-id='applyManually']").first
            if manual_btn.is_visible(timeout=3000):
                manual_btn.click()
                time.sleep(4.0)

        # 2. Handle Login wall
        email_field = page.locator("input[type='email'], [data-automation-id='email']").first
        _did_auth_step = False
        if email_field.is_visible(timeout=5000):
            if not bot_email or not bot_password:
                print("[Workday Adapter] ⚠️ BOT_EMAIL / BOT_EMAIL_PASSWORD not configured; skipping login wall.")
                return {"status": "failed", "detail": "workday_credentials_missing"}
            _did_auth_step = True
            print("[Workday Adapter] Login wall detected.")
            email_field.fill(bot_email)
            pass_field = page.locator("input[type='password'], [data-automation-id='password']").first
            if pass_field.is_visible():
                pass_field.fill(bot_password)
            signin_btn = page.locator("button:has-text('Sign In'), [data-automation-id='signInSubmitButton']").first
            if signin_btn.is_visible():
                signin_btn.click()
                print("[Workday Adapter] Attempting login...")
                time.sleep(5.0)

            # Check for failed login
            error_msg = page.locator("[data-automation-id='error-message'], :text('Invalid user name'), :text('not found')").first
            if error_msg.is_visible(timeout=3000):
                print("[Workday Adapter] Login failed. Triggering Auto-Account Creation...")
                create_btn = page.locator("a:has-text('Create Account'), [data-automation-id='createAccountLink']").first
                if create_btn.is_visible():
                    create_btn.click()
                    time.sleep(3.0)
                    new_secure_pwd = generate_secure_password()

                    email_create = page.locator("input[type='email'], input[type='text']").first
                    if email_create.is_visible():
                        email_create.fill(bot_email)
                    pass_inputs = page.locator("input[type='password']")
                    if pass_inputs.count() >= 2:
                        pass_inputs.nth(0).fill(new_secure_pwd)
                        pass_inputs.nth(1).fill(new_secure_pwd)
                    checkbox = page.locator("input[type='checkbox'], [data-automation-id='createAccountCheckbox']").first
                    if checkbox.is_visible():
                        checkbox.check(force=True)
                    submit_create = page.locator("button:has-text('Create Account'), [data-automation-id='click_filter']").first
                    if submit_create.is_visible():
                        submit_create.click()
                        print(f"[Workday Adapter] Created account! Saving to vault...")
                        save_to_vault("Workday", page.url, bot_email, new_secure_pwd)
                        time.sleep(8.0)

                    # FEATURE 3: Handle OTP email verification
                    otp_field = page.locator("input[placeholder*='verification'], input[placeholder*='code'], input[name*='otp'], input[name*='code']").first
                    if otp_field.is_visible(timeout=8000):
                        print("[Workday Adapter] OTP field detected! Fetching code from Gmail...")
                        otp_value = fetch_otp_from_email(bot_email, bot_password, search_keyword="Workday", timeout=60)
                        if otp_value and not otp_value.startswith("MAGIC_LINK:"):
                            otp_field.fill(otp_value)
                            # Submit OTP
                            verify_btn = page.locator("button:has-text('Verify'), button:has-text('Submit'), button:has-text('Continue')").first
                            if verify_btn.is_visible():
                                verify_btn.click()
                                time.sleep(4.0)
                                print("[Workday Adapter] ✅ OTP submitted!")
                        elif otp_value and otp_value.startswith("MAGIC_LINK:"):
                            link = otp_value.replace("MAGIC_LINK:", "")
                            print(f"[Workday Adapter] Magic link found — opening in new tab...")
                            temp_page = page.context.new_page()
                            try:
                                temp_page.goto(link, wait_until="domcontentloaded", timeout=20000)
                                time.sleep(4)
                            finally:
                                temp_page.close()
                        else:
                            print("[Workday Adapter] ⚠️ Could not fetch OTP. Manual intervention needed.")

        if _did_auth_step:
            print("[Workday Adapter] Auth step complete. Handing off to form engine...")
            return {"status": "filled_handoff", "detail": "workday_auth_handoff"}
        return {"status": "failed", "detail": "workday_login_wall_not_matched"}
    except Exception as e:
        print(f"[Workday Adapter] Failed: {e}")
        return {"status": "failed", "detail": str(e)[:120]}


# ─────────────────────────────────────────────────────
# SMARTRECRUITERS ADAPTER (Freshworks, Bosch, Avery Dennison)
# ─────────────────────────────────────────────────────
def execute_smartrecruiters_adapter(page, profile):
    """
    Automated application adapter for SmartRecruiters (jobs.smartrecruiters.com / smrtr.io).
    Powers 1-click apply for Freshworks, Robert Bosch India, Avery Dennison, etc.
    """
    print("[SmartRecruiters Adapter] 🚀 Intercepting SmartRecruiters application page...")
    try:
        # 1. Click initial apply button if on landing / description page
        for btn_text in ["I'm interested", "Apply", "Apply Now", "Easy Apply"]:
            try:
                btn = page.locator(f"button:has-text('{btn_text}'), a:has-text('{btn_text}'), [data-test='apply-button']").first
                if btn.is_visible(timeout=2000):
                    btn.click()
                    print(f"[SmartRecruiters Adapter] Clicked '{btn_text}'")
                    time.sleep(2.5)
                    break
            except Exception:
                pass

        def sr_fill(selector, value):
            if not value:
                return False
            try:
                el = page.locator(selector).first
                if el.is_visible(timeout=1500):
                    el.scroll_into_view_if_needed()
                    el.click()
                    time.sleep(0.15)
                    el.fill(str(value))
                    page.evaluate("""
                        ([sel, val]) => {
                            const el = document.querySelector(sel);
                            if (!el) return;
                            ['input', 'change', 'blur'].forEach(ev =>
                                el.dispatchEvent(new Event(ev, {bubbles: true}))
                            );
                        }
                    """, [selector, str(value)])
                    time.sleep(random.uniform(0.15, 0.35))
                    return True
            except Exception:
                pass
            return False

        # 2. Extract profile details
        full_name  = profile.get("full_name", profile.get("name", ""))
        name_parts = full_name.strip().split(" ", 1)
        first_name = name_parts[0] if name_parts else ""
        last_name  = name_parts[1] if len(name_parts) > 1 else (first_name or "Applicant")
        email = profile.get("email", "")
        phone = profile.get("phone", "")
        city = _profile_location(profile)
        linkedin = profile.get("linkedin", "")
        github = profile.get("github", "")

        # 3. Fill standard SmartRecruiters form fields
        sr_fill("input[name='firstName'], #first-name-input, [data-test='first-name']", first_name)
        sr_fill("input[name='lastName'], #last-name-input, [data-test='last-name']", last_name)
        sr_fill("input[name='email'], #email-input, [data-test='email']", email)
        sr_fill("input[name='confirmEmail'], #confirm-email-input", email)
        sr_fill("input[name='phoneNumber'], #phone-number-input, [data-test='phone-number']", phone)
        sr_fill("input[name='location'], #location-input, [data-test='location']", city)

        # Web & Social profiles
        sr_fill("input[name*='linkedin'], input[placeholder*='LinkedIn'], [data-test*='linkedin']", linkedin)
        sr_fill("input[name*='website'], input[placeholder*='Website'], input[placeholder*='Portfolio']", github or linkedin)

        # 4. Upload Resume
        for resume_sel in [
            "input[type='file'][name*='resume']",
            "input[type='file'][data-test*='resume']",
            "input[type='file']",
        ]:
            try:
                file_el = page.locator(resume_sel).first
                if file_el.count() > 0:
                    resume_path = resolve_resume_path(profile)
                    if resume_path:
                        try:
                            page.evaluate(f"document.querySelector('{resume_sel}').style.display='block'")
                        except Exception:
                            pass
                        file_el.set_input_files(resume_path)
                        print(f"[SmartRecruiters Adapter] ✅ Resume uploaded via {resume_sel}")
                        time.sleep(2.0)
                        break
            except Exception:
                continue

        # 5. Handle consent checkboxes (Terms / Privacy)
        try:
            consents = page.locator("input[type='checkbox']")
            count = consents.count()
            for idx in range(count):
                cb = consents.nth(idx)
                if cb.is_visible(timeout=500):
                    cb.check(force=True)
                    time.sleep(0.2)
        except Exception:
            pass

        # 6. Hand off to AI loop for screening questions, CAPTCHA and verified submit
        # rather than clicking submit blindly on an incomplete form.
        print("[SmartRecruiters Adapter] Core fields pre-filled. Handing off for screening questions & verified submit...")
        return {"status": "filled_handoff", "detail": "smartrecruiters_core_prefilled"}
    except Exception as e:
        print(f"[SmartRecruiters Adapter] Execution notice: {e}")
        return {"status": "failed", "detail": str(e)[:120]}

