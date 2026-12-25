"""Human-in-the-loop approval before submitting a filled job application.

Mirrors ``human_captcha.py``'s proven registry pattern:
* one ``threading.Event`` per pending request, owned by the apply worker thread;
* Telegram inline buttons ``applyok:<req_id>:<action>`` (short, 64-byte safe);
* same-process dashboard approvals via ``/api/pending_approvals`` and
  ``/api/approve_apply`` so approval works even when the VM has no Telegram token.

HTTP/Telegram handlers only resolve the shared decision; they never touch the
Playwright page object.
"""
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

_ACTIONS = ("approve", "skip")
_REGISTRY_LOCK = threading.Lock()
_REQUESTS: Dict[str, "ApplyApprovalRequest"] = {}


@dataclass
class ApplyApprovalRequest:
    id: str
    job_url: str
    title: str = ""
    company: str = ""
    created_ts: float = field(default_factory=time.time)
    timeout_sec: float = 600.0
    chat_id: Optional[str] = None
    message_id: Optional[int] = None
    proof_file: Optional[str] = None
    event: threading.Event = field(default_factory=threading.Event)
    decision: str = ""
    decided_by: str = ""

    @property
    def remaining_sec(self) -> float:
        return max(0.0, self.timeout_sec - (time.time() - self.created_ts))


def _env_flag(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() not in ("0", "false", "no", "off", "")


def approval_required() -> bool:
    return _env_flag("APPLY_APPROVAL_REQUIRED", False)


def approval_timeout_sec() -> float:
    try:
        return max(1.0, float(os.getenv("APPLY_APPROVAL_TIMEOUT", "600")))
    except (TypeError, ValueError):
        return 600.0


def create_request(job_url: str, title: str = "", company: str = "",
                   chat_id: Optional[str] = None, timeout_sec: Optional[float] = None) -> ApplyApprovalRequest:
    req = ApplyApprovalRequest(
        id=uuid.uuid4().hex[:10],
        job_url=str(job_url or ""),
        title=str(title or "")[:120],
        company=str(company or "")[:120],
        chat_id=str(chat_id) if chat_id else None,
        timeout_sec=float(timeout_sec) if timeout_sec else approval_timeout_sec(),
    )
    with _REGISTRY_LOCK:
        _purge_unlocked()
        _REQUESTS[req.id] = req
    return req


def _purge_unlocked() -> None:
    now = time.time()
    for rid in list(_REQUESTS):
        req = _REQUESTS[rid]
        if now - req.created_ts > 3600 and (req.decision or req.remaining_sec <= 0):
            _REQUESTS.pop(rid, None)


def resolve_request(req_id: str, decision: str, actor: str = "dashboard",
                    bot=None, call=None) -> bool:
    """Resolve a pending request once. Returns False if unknown/already decided."""
    if decision not in _ACTIONS:
        return False
    with _REGISTRY_LOCK:
        req = _REQUESTS.get(str(req_id or ""))
        if req is None or req.decision or req.remaining_sec <= 0:
            return False
        req.decision = decision
        req.decided_by = actor
        req.event.set()
    if bot is not None:
        if call is not None:
            try:
                bot.answer_callback_query(call.id, text="✅ Received — processing your choice…")
            except Exception:
                pass
        try:
            if req.message_id is not None and req.chat_id is not None:
                bot.edit_message_reply_markup(
                    chat_id=req.chat_id, message_id=req.message_id, reply_markup=None
                )
        except Exception:
            pass
    return True


def wait_for_decision(req: ApplyApprovalRequest, keep_alive: Optional[Callable[[], None]] = None) -> str:
    """Wait on the owning worker thread until approval, skip, or timeout."""
    deadline = req.created_ts + req.timeout_sec
    last_touch = time.time()
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            with _REGISTRY_LOCK:
                if not req.decision:
                    req.decision = "timeout"
                    req.decided_by = "timeout"
                req.event.set()
            return req.decision or "timeout"
        if req.event.wait(min(5.0, remaining)):
            return req.decision or "timeout"
        if keep_alive and time.time() - last_touch >= 30:
            try:
                keep_alive()
            except Exception:
                pass
            last_touch = time.time()


def list_pending() -> List[dict]:
    with _REGISTRY_LOCK:
        _purge_unlocked()
        active = [r for r in _REQUESTS.values() if not r.decision and r.remaining_sec > 0]
    active.sort(key=lambda r: r.created_ts)
    return [{
        "id": r.id,
        "job_url": r.job_url,
        "title": r.title,
        "company": r.company,
        "age_sec": int(time.time() - r.created_ts),
        "remaining_sec": int(r.remaining_sec),
        "proof_url": f"/screenshots/{r.proof_file}" if r.proof_file else None,
    } for r in active]


def build_markup(req_id: str):
    try:
        from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("✅ Approve & Submit", callback_data=f"applyok:{req_id}:approve"),
            InlineKeyboardButton("⏭ Skip", callback_data=f"applyok:{req_id}:skip"),
        )
        return kb
    except Exception:
        return {
            "inline_keyboard": [[
                {"text": "✅ Approve & Submit", "callback_data": f"applyok:{req_id}:approve"},
                {"text": "⏭ Skip", "callback_data": f"applyok:{req_id}:skip"},
            ]]
        }


def ensure_callback_handler(bot) -> None:
    if bot is None or getattr(bot, "_applyok_registered", False):
        return
    if not hasattr(bot, "register_callback_query_handler"):
        return

    def _on_callback(call):
        data = str(getattr(call, "data", "") or "")
        if not data.startswith("applyok:"):
            return
        parts = data.split(":")
        if len(parts) != 3 or parts[2] not in _ACTIONS:
            return
        _, req_id, action = parts
        with _REGISTRY_LOCK:
            req = _REQUESTS.get(req_id)
        if req is None or req.decision or req.remaining_sec <= 0:
            try:
                bot.answer_callback_query(call.id, text="This approval request has expired or already finished.")
            except Exception:
                pass
            return None
        try:
            msg_chat = getattr(getattr(call, "message", None), "chat", None)
            msg_chat_id = getattr(msg_chat, "id", None)
            if msg_chat_id is not None and str(msg_chat_id) != str(req.chat_id):
                bot.answer_callback_query(call.id, text="Unauthorized chat for this approval.")
                return None
        except Exception:
            pass
        resolve_request(req_id, action, actor="telegram", bot=bot, call=call)
        return None  # stop telebot handler propagation

    bot.register_callback_query_handler(
        _on_callback,
        func=lambda call: str(getattr(call, "data", "") or "").startswith("applyok:"),
    )
    try:
        bot._applyok_registered = True
    except Exception:
        pass


def send_telegram_preview(bot, chat_id, req: ApplyApprovalRequest, proof_path: str = "",
                          caption: str = "") -> Optional[int]:
    """Send filled-form screenshot + Approve/Skip buttons. Best-effort only."""
    if bot is None or not chat_id:
        return None
    ensure_callback_handler(bot)
    markup = build_markup(req.id)
    text = (caption or f"📝 Approve application?\n{req.title or req.job_url[:80]}")[:900]
    msg_id = None
    try:
        if proof_path and os.path.isfile(proof_path):
            with open(proof_path, "rb") as photo:
                sent = bot.send_photo(chat_id, photo, caption=text, reply_markup=markup)
        else:
            sent = bot.send_message(chat_id, text, reply_markup=markup)
        msg_id = getattr(sent, "message_id", None)
    except Exception:
        try:
            sent = bot.send_message(chat_id, text, reply_markup=markup)
            msg_id = getattr(sent, "message_id", None)
        except Exception:
            return None
    with _REGISTRY_LOCK:
        req.chat_id = str(chat_id)
        req.message_id = msg_id
    return msg_id
