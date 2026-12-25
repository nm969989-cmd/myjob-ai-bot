# -*- coding: utf-8 -*-
"""Human-in-the-loop CAPTCHA rescue over Telegram.

When free + paid CAPTCHA solving both fail on a blocked application, ask the
user on Telegram instead of dropping the job. Works three ways:

1. **Solve in the bot's browser window** (local desktop / VNC / remote session):
   we detect the response token automatically, or the user taps
   ``Solved in browser``.
2. **Apply manually on the user's own device**: user opens ``job_url`` on their
   phone/laptop, completes it, and taps ``Applied manually`` — the job is then
   recorded as user-confirmed applied instead of falsely marked failed/retry.
3. **Skip**: immediately stop waiting and report the job unsubmitted.

Design notes:
- Uses an inline keyboard with unique ``capdone:<req_id>:<action>`` callback_data
  and a single lazily-registered TeleBot callback_query_handler. Existing
  handlers in this bot match specific prefixes and never match ``capdone:``.
  Non-matching callbacks return nothing; telebot stops at first match.
- Never hijacks ``next_step_handler`` (so normal bot commands keep working while
  the apply thread is paused waiting for the human).
- Never blocks forever: bounded by ``CAPTCHA_HITL_TIMEOUT`` and cleans up its
  pending registry and inline buttons on every exit path.

Environment:
- ``CAPTCHA_HITL=1``              enable human rescue (default 1)
- ``CAPTCHA_HITL_TIMEOUT=300``    max seconds to wait for a human response
- ``CAPTCHA_HITL_PRE=0``          also invoke on pre-submit unsolved CAPTCHA
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Any, Dict, Optional

import captcha_solver as cs

TURNSTILE_TOKEN_JS = r"""
() => {
  const el = document.querySelector('input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]');
  return (el && el.value && el.value.length > 10) ? el.value : '';
}
"""

_ACTIONS = ("done", "manual", "skip")
_REGISTRY_LOCK = threading.Lock()
_REQUESTS: Dict[str, "_HumanRequest"] = {}


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def hitl_enabled() -> bool:
    return _env_flag("CAPTCHA_HITL", True)


def hitl_pre_enabled() -> bool:
    return _env_flag("CAPTCHA_HITL_PRE", False)


def _default_hitl_timeout() -> float:
    try:
        return max(30.0, float(os.getenv("CAPTCHA_HITL_TIMEOUT", "300")))
    except ValueError:
        return 300.0


class _HumanRequest:
    def __init__(self, req_id: str, chat_id: Any, bot: Any):
        self.req_id = req_id
        self.chat_id = chat_id
        self.bot = bot
        self.event = threading.Event()
        self.action: Optional[str] = None
        self.message_id: Optional[int] = None


def _handle_action(bot, call, req: _HumanRequest, action: str) -> None:
    req.action = action
    req.event.set()
    try:
        bot.answer_callback_query(call.id, text="Received — checking page now…")
    except Exception:
        pass
    try:
        if req.message_id is not None:
            bot.edit_message_reply_markup(
                chat_id=req.chat_id, message_id=req.message_id, reply_markup=None
            )
    except Exception:
        pass


def _ensure_callback_handler(bot) -> None:
    if bot is None or getattr(bot, "_caphitl_registered", False):
        return
    if not hasattr(bot, "register_callback_query_handler"):
        return

    def _on_callback(call):
        data = str(getattr(call, "data", "") or "")
        if not data.startswith("capdone:"):
            return
        parts = data.split(":")
        if len(parts) != 3 or parts[2] not in _ACTIONS:
            return
        _, req_id, action = parts
        with _REGISTRY_LOCK:
            req = _REQUESTS.get(req_id)
        if req is None:
            try:
                bot.answer_callback_query(call.id, text="This request has expired or already finished.")
            except Exception:
                pass
            return
        try:
            msg_chat_id = getattr(getattr(call, "message", None), "chat", None)
            msg_chat_id = getattr(msg_chat_id, "id", None)
            if msg_chat_id is not None and str(msg_chat_id) != str(req.chat_id):
                bot.answer_callback_query(call.id, text="Unauthorized chat for this request.")
                return
        except Exception:
            pass
        _handle_action(bot, call, req, action)
        return None  # stop telebot handler propagation

    bot.register_callback_query_handler(
        _on_callback,
        func=lambda call: str(getattr(call, "data", "") or "").startswith("capdone:"),
    )
    try:
        bot._caphitl_registered = True
    except Exception:
        pass


def _build_markup(req_id: str):
    try:
        from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("✅ Solved in browser", callback_data=f"capdone:{req_id}:done")
        )
        kb.row(
            InlineKeyboardButton("🙋 Applied manually", callback_data=f"capdone:{req_id}:manual"),
            InlineKeyboardButton("⏭ Skip", callback_data=f"capdone:{req_id}:skip"),
        )
        return kb
    except Exception:
        # Fallback dict markup for tests / non-telebot bots
        return {
            "inline_keyboard": [
                [{"text": "✅ Solved in browser", "callback_data": f"capdone:{req_id}:done"}],
                [
                    {"text": "🙋 Applied manually", "callback_data": f"capdone:{req_id}:manual"},
                    {"text": "⏭ Skip", "callback_data": f"capdone:{req_id}:skip"},
                ],
            ]
        }


def _has_token(page) -> bool:
    if cs.read_token(page):
        return True
    try:
        val = page.evaluate(TURNSTILE_TOKEN_JS)
        if isinstance(val, str) and len(val) > 10:
            return True
    except Exception:
        pass
    return False


def _check_auto_signals(page) -> Optional[Dict[str, Any]]:
    """Passive detection (browser token appeared or confirmation page reached)."""
    try:
        if _has_token(page):
            return {
                "solved": True,
                "action": "solved_in_browser",
                "solver": "human_telegram",
                "reason": "token_detected",
            }
    except Exception:
        pass
    try:
        if cs.page_says_success(page):
            return {
                "solved": True,
                "action": "already_submitted",
                "solver": "human_telegram",
                "reason": "confirmation_text_detected",
            }
    except Exception:
        pass
    return None


def _clear_buttons(bot, req: _HumanRequest, note: str = "") -> None:
    if req.message_id is None:
        return
    try:
        bot.edit_message_reply_markup(
            chat_id=req.chat_id, message_id=req.message_id, reply_markup=None
        )
    except Exception:
        pass
    if note:
        try:
            bot.send_message(req.chat_id, note)
        except Exception:
            pass


def _public_live_takeover_url() -> str:
    """Build the /live takeover link with SPACE_HOST fallback and auth token."""
    from urllib.parse import urlsplit, parse_qsl, urlencode, urlunsplit
    raw = (os.getenv("LIVE_HANDOFF_URL") or "").strip()
    if not raw:
        base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
        if not base and (os.getenv("SPACE_HOST") or "").strip():
            base = (os.environ["SPACE_HOST"].strip().rstrip("/"))
            if not base.startswith(("http://", "https://")):
                base = "https://" + base
        raw = (base + "/live") if base else "http://localhost:7860/live"
    parts = urlsplit(raw)
    qs = dict(parse_qsl(parts.query, keep_blank_values=True))
    tok = (os.getenv("DASHBOARD_TOKEN") or "").strip()
    if tok and "token" not in qs:
        qs["token"] = tok
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(qs), parts.fragment))


def request_human_solve(
    page,
    bot,
    chat_id,
    job_url: str,
    screenshot_path: Optional[str] = None,
    timeout: Optional[float] = None,
    poll_interval: float = 2.0,
    reason: str = "",
) -> Dict[str, Any]:
    """Pause and ask the user via Telegram to resolve a blocking CAPTCHA.

    Returns a dict:
    ``solved``: whether caller should proceed with submit,
    ``action``: one of ``solved_in_browser`` | ``already_submitted`` |
                ``manual_external`` | ``skip`` | ``timeout``,
    ``solver`` and ``reason``. Never raises.
    """
    out: Dict[str, Any] = {
        "solved": False, "action": "timeout", "solver": None, "reason": "",
    }
    if not hitl_enabled():
        out["reason"] = "hitl_disabled"
        return out
    if bot is None or chat_id in (None, ""):
        out["reason"] = "no_telegram_context"
        return out

    if timeout is None:
        budget = _default_hitl_timeout()
    else:
        budget = max(0.2, float(timeout))
    interval = max(0.05, float(poll_interval))

    req_id = uuid.uuid4().hex[:10]
    req = _HumanRequest(req_id, chat_id, bot)
    with _REGISTRY_LOCK:
        # Only one outstanding human request per chat; expire any older one.
        for old_id, old_req in list(_REQUESTS.items()):
            if str(old_req.chat_id) == str(chat_id):
                _REQUESTS.pop(old_id, None)
        _REQUESTS[req_id] = req

    try:
        _ensure_callback_handler(bot)
        caption = (
            "🆘 *Human help needed to finish this application*\n\n"
            f"Auto CAPTCHA solving couldn't clear it ({(reason or 'captcha_blocking')[:120]}).\n"
            f"🔗 {str(job_url)[:300]}\n\n"
            "*Choose one:*\n"
            "• Solve it in the bot's open browser window (desktop/VNC) — I'll detect it automatically, "
            "or tap *Solved in browser*.\n"
            "• Open the link on your phone/computer, submit it yourself, then tap *Applied manually*.\n"
            "• Tap *Skip* to leave this one unsubmitted."
        )
        markup = _build_markup(req_id)
        live_url = _public_live_takeover_url()
        caption += (
            "\n\n🖥️ *Live browser takeover (click CAPTCHA remotely):*\n"
            f"{live_url}\n"
            "_Open that link, solve the CAPTCHA on the live screen, then tap Resume / Solved in browser below._"
        )
        sent = None
        try:
            if screenshot_path and os.path.exists(screenshot_path):
                with open(screenshot_path, "rb") as photo:
                    sent = bot.send_photo(chat_id, photo, caption=caption, reply_markup=markup, parse_mode=None)
        except Exception:
            sent = None
        if sent is None:
            try:
                sent = bot.send_message(chat_id, caption, reply_markup=markup)
            except Exception as e:
                out.update(action="skip", reason=f"telegram_send_failed: {str(e)[:100]}")
                return out
        req.message_id = getattr(sent, "message_id", None)

        deadline = time.time() + budget
        while time.time() < deadline:
            auto = _check_auto_signals(page)
            if auto is not None:
                _clear_buttons(bot, req)
                out.update(auto)
                return out

            if req.event.wait(timeout=interval):
                action = req.action or "skip"
                if action == "skip":
                    out.update(action="skip", reason="skipped_by_user")
                    return out
                if action == "manual":
                    _clear_buttons(bot, req)
                    out.update(
                        solved=True, action="manual_external",
                        solver="human_manual_external", reason="user_submitted_manually",
                    )
                    return out
                # action == 'done': give token propagation a short grace window
                grace_deadline = min(deadline + 5.0, time.time() + 8.0)
                while time.time() < grace_deadline:
                    auto = _check_auto_signals(page)
                    if auto is not None:
                        out.update(auto)
                        return out
                    time.sleep(min(0.5, interval))
                _clear_buttons(bot, req)
                out.update(
                    solved=True, action="solved_in_browser",
                    solver="human_telegram", reason="confirmed_by_user",
                )
                return out

        _clear_buttons(bot, req, note=f"⏱️ CAPTCHA help request timed out ({int(budget)}s). Left unsubmitted.")
        out.update(action="timeout", reason="human_timeout")
        return out
    except Exception as e:
        out.update(solved=False, action="skip", reason=f"hitl_error: {str(e)[:140]}")
        return out
    finally:
        with _REGISTRY_LOCK:
            _REQUESTS.pop(req_id, None)
