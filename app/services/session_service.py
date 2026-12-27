import base64
from typing import List, Dict, Any, Optional
from threading import RLock
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from collections import deque
from itertools import count
import httpx
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.error_store import record_error, record_event
from app.models.booking import ChatMessage, Customer


BOT_IDLE_MINUTES = 5
AI_LABEL = "AI Assistant: "  # same label ai_agent puts on every bot reply

# Sent when a conversation ends ("9️⃣ End chat", /end, or no reply for CHAT_IDLE_END_MINUTES).
# Saved to history as-is: Gemini's history starts after the last of these (a fresh conversation).
MONITORING_NOTICE = {
    "EN": "ℹ️ All conversations are monitored by Claudia to help us improve our service.",
    "MS": "ℹ️ Semua perbualan dipantau oleh Claudia untuk menambah baik perkhidmatan kami.",
}
CHAT_ENDED_MESSAGE = {
    "EN": "Thank you for chatting with by.cashlyn! This conversation has ended.\n\nSee you again! 👋\n\n"
          + MONITORING_NOTICE["EN"],
    "MS": "Terima kasih kerana berbual dengan by.cashlyn! Perbualan ini telah ditamatkan.\n\nJumpa lagi! 👋\n\n"
          + MONITORING_NOTICE["MS"],
}
CHAT_IDLE_ENDED_MESSAGE = {
    "EN": "It looks like you've been away for a while, so I'll close this chat for now. "
          "Just message us anytime you need help.\n\nSee you again! 👋\n\n" + MONITORING_NOTICE["EN"],
    "MS": "Nampaknya anda tiada di sini buat seketika, jadi saya akan menutup sembang ini buat masa sekarang. "
          "Hubungi kami bila-bila masa jika anda memerlukan bantuan.\n\nJumpa lagi! 👋\n\n" + MONITORING_NOTICE["MS"],
}
CONVERSATION_END_MESSAGES = frozenset(CHAT_ENDED_MESSAGE.values()) | frozenset(CHAT_IDLE_ENDED_MESSAGE.values())


def since_last_end(history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The turns after the last conversation-end message (what the current conversation is about)."""
    for index in range(len(history) - 1, -1, -1):
        if history[index].get("role") == "model" and history[index].get("content") in CONVERSATION_END_MESSAGES:
            return history[index + 1:]
    return history

# Fake customers for Dashboard > Test the bot. Never messaged on WhatsApp (they may be real numbers).
SIMULATOR_PHONES = ("60100000001", "60100000002", "60100000003", "60100000004", "60100000005")
# What the bot pushed to those fake customers (turn arrived, booking updates, owner replies); in memory.
_SIM_INBOX: deque = deque(maxlen=200)
_SIM_INBOX_IDS = count(1)


def get_simulator_inbox(after: int = 0) -> List[Dict[str, Any]]:
    with _SESSION_STATE_LOCK:
        return [m for m in _SIM_INBOX if m["id"] > after]

# In-memory session state (since chat_messages table only stores customer/bot messages)
_SESSION_STATE_LOCK = RLock()
_SESSION_CONTEXTS: Dict[str, Dict[str, Any]] = {}
_SESSION_CHANNELS: Dict[str, str] = {}
# Chat history is ordered by created_at. Windows clocks tick about every 15 ms, so two messages saved
# back to back (the customer's turn and the reply) could share a timestamp and come back swapped.
_LAST_MESSAGE_AT: List[datetime] = [datetime.min.replace(tzinfo=timezone.utc)]


def _next_message_time() -> datetime:
    """Now, nudged forward so every saved message sorts after the one before it."""
    with _SESSION_STATE_LOCK:
        now = datetime.now(timezone.utc)
        if now <= _LAST_MESSAGE_AT[0]:
            now = _LAST_MESSAGE_AT[0] + timedelta(microseconds=1)
        _LAST_MESSAGE_AT[0] = now
        return now


def bridge_headers() -> Dict[str, str]:
    return {"X-Bridge-Key": settings.WA_BRIDGE_API_KEY} if settings.WA_BRIDGE_API_KEY else {}


def whatsapp_problem(target: str) -> Optional[str]:
    """Why WhatsApp can't be used right now (bot_off or whatsapp_offline), or None. Sends nothing."""
    if target.split("@")[0] in SIMULATOR_PHONES:
        return None
    try:
        status = httpx.get(f"{settings.WA_BRIDGE_URL.rstrip('/')}/status", timeout=3.0).json()
    except Exception:
        return "whatsapp_offline"
    if status.get("whatsapp_bot_enabled") is False:
        return "bot_off"
    return None if status.get("status") == "connected" else "whatsapp_offline"


def send_whatsapp_text(target: str, text: str) -> bool:
    """Send one outbound WhatsApp message through the Baileys bridge."""
    return deliver_whatsapp(target, text) is None


def deliver_whatsapp(target: str, text: str, image: Optional[bytes] = None,
                     image_type: str = "image/png") -> Optional[str]:
    """Send a message, or a picture (PNG or JPEG, given by `image_type`) with `text` as its caption. Returns None when sent, else why not:
    no_contact, bot_off, whatsapp_offline (all certainly not sent), failed, or unsure (it timed out
    and may have been sent)."""
    if not target or any(grp in target.lower() for grp in ("@g.us", "@broadcast", "@newsletter")):
        return "no_contact"
    if target.split("@")[0] in SIMULATOR_PHONES:
        phone = target.split("@")[0]
        image_url = f"data:{image_type};base64,{base64.b64encode(image).decode()}" if image else None
        with _SESSION_STATE_LOCK:
            _SIM_INBOX.append({"id": next(_SIM_INBOX_IDS), "phone": phone, "text": text, "image": image_url,
                               "timestamp": datetime.now(timezone.utc).isoformat()})
        record_event("message_out", f"Message to test customer {phone} (shown in Test the bot, not sent on WhatsApp)", text)
        return None
    base_url = settings.WA_BRIDGE_URL.rstrip("/")
    try:
        if image:
            response = httpx.post(
                f"{base_url}/send-image",
                params={"to_phone": target, "caption": text},
                content=image,
                headers={**bridge_headers(), "Content-Type": image_type},
                timeout=20.0,
            )
        else:
            response = httpx.post(
                f"{base_url}/send-message",
                json={"to_phone": target, "text": text},
                headers=bridge_headers(),
                timeout=5.0,
            )
        response.raise_for_status()
        return None
    except Exception as exc:
        record_error("WhatsApp outbound message", exc, {"target": target})
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return "whatsapp_offline"
        if isinstance(exc, httpx.TransportError):
            return "unsure"
        if isinstance(exc, httpx.HTTPStatusError):
            return {403: "bot_off", 503: "whatsapp_offline"}.get(exc.response.status_code, "failed")
        return "failed"


def session_target(session_id: str, context: Dict[str, Any]) -> Optional[str]:
    vault = context.get("pii_vault") or {}
    target = vault.get("customer_jid") or vault.get("customer_phone")
    if not target and session_id.startswith("wa_"):
        target = f"{session_id.replace('wa_', '')}@s.whatsapp.net"
    return target


def session_context(session_id: str) -> Dict[str, Any]:
    with _SESSION_STATE_LOCK:
        return dict(_SESSION_CONTEXTS.get(session_id) or {})


def find_session_for_booking(booking_id: str, phone: Optional[str] = None) -> Optional[str]:
    """The chat a booking request came from: the session that created it, else one with that phone."""
    with _SESSION_STATE_LOCK:
        for sid, context in _SESSION_CONTEXTS.items():
            if booking_id in (context.get("booking_ids") or []):
                return sid
        if phone:
            for sid, context in _SESSION_CONTEXTS.items():
                if (context.get("pii_vault") or {}).get("customer_phone") == phone:
                    return sid
    return None


@dataclass
class SessionView:
    id: str
    channel: str
    context_data: Dict[str, Any] = field(default_factory=dict)
    messages: List[Dict[str, Any]] = field(default_factory=list)


def notify_turn_arrived(session: Any, queue_type: str = "bot") -> bool:
    """Send an outbound notification to the customer when their turn has arrived."""
    context = dict(session.context_data or {})
    language = context.get("language") or "EN"

    if queue_type == "live_chat":
        if language == "MS":
            notify_text = "Giliran anda telah tiba!"
            greeting_text = (
                "Hai! Pegawai khidmat pelanggan kami kini bersedia untuk membantu anda. "
                "Sila nyatakan pertanyaan atau bantuan yang anda perlukan."
            )
        else:
            notify_text = "Your turn has arrived!"
            greeting_text = (
                "Hello! A customer service team member is now ready to assist you. "
                "Please let us know how we can help you today."
            )
    else:
        if language == "MS":
            notify_text = "Giliran anda telah tiba!"
            greeting_text = (
                "Hai! Selamat datang ke pembantu tempahan kami. Apa yang boleh saya bantu anda hari ini? "
                "Anda boleh bertanyakan tentang perkhidmatan kami, semak kekosongan masa, atau taip /help untuk senarai arahan."
            )
        else:
            notify_text = "Your turn has arrived!"
            greeting_text = (
                "Hello! Welcome to our booking assistant. How can I assist you with your booking today? "
                "Feel free to ask about our services, check available appointment slots, or type /help for quick commands."
            )

    target = session_target(session.id, context)

    sent = False
    if session.channel == "WHATSAPP" and target:
        sent = send_whatsapp_text(target, f"{notify_text}\n\n{greeting_text}")
    return sent


class SessionService:
    _queue_lock = _SESSION_STATE_LOCK

    def __init__(self, db: Session):
        self.db = db

    def _resolve_customer(self, session_id: str, create_if_missing: bool = False) -> Optional[Customer]:
        phone_key = session_id[3:] if session_id.startswith("wa_") else session_id
        cust = self.db.query(Customer).filter(Customer.whatsapp_phone == phone_key).first()
        if not cust and create_if_missing:
            cust = Customer(whatsapp_phone=phone_key)
            self.db.add(cust)
            self.db.flush()
        return cust

    def _ensure_context(self, session_id: str, channel: str = "WHATSAPP") -> Dict[str, Any]:
        with self._queue_lock:
            if session_id not in _SESSION_CONTEXTS:
                _SESSION_CONTEXTS[session_id] = {}
                _SESSION_CHANNELS[session_id] = channel
            return _SESSION_CONTEXTS[session_id]

    def notify_turn(self, session_id: str, channel: str, context: Dict[str, Any], queue_type: str) -> None:
        """Send the 'your turn' message and keep it in the chat history."""
        view = SessionView(id=session_id, channel=channel, context_data=context)
        try:
            notify_turn_arrived(view, queue_type=queue_type)
        except Exception as exc:
            record_error("Queue notify_turn_arrived", exc, {"session_id": session_id})
        self.append_message(session_id, role="model", content=f"[{queue_type} queue] Your turn has arrived.", channel=channel)

    def release_idle_bot_sessions(self, max_idle_minutes: int = BOT_IDLE_MINUTES) -> List[str]:
        """Free the bot slot when its holder has gone quiet (customer left without /end)."""
        cutoff = datetime.utcnow() - timedelta(minutes=max_idle_minutes)
        released = []
        with self._queue_lock:
            for sid, context in list(_SESSION_CONTEXTS.items()):
                if context.get("bot_queue_active") is not True:
                    continue
                last = context.get("bot_queue_last_active_at")
                try:
                    is_idle = last is None or datetime.fromisoformat(last) <= cutoff
                except ValueError:
                    is_idle = True
                if is_idle:
                    released.append(sid)
            for session_id in released:
                self.release_bot_queue(session_id)
        return released

    def get_or_create_session(
        self, session_id: str, channel: str = "WHATSAPP"
    ) -> SessionView:
        """Fetch existing session view or create a fresh one."""
        with self._queue_lock:
            context = dict(self._ensure_context(session_id, channel))
            resolved_channel = _SESSION_CHANNELS.get(session_id, channel)
        history = self.get_history(session_id, max_turns=20)
        return SessionView(
            id=session_id,
            channel=resolved_channel,
            context_data=context,
            messages=history,
        )

    def get_language(self, session_id: str) -> Optional[str]:
        context = self._ensure_context(session_id)
        language = context.get("language")
        return language if language in ("EN", "MS") else None

    def set_language(self, session_id: str, language: str) -> None:
        if language not in ("EN", "MS"):
            raise ValueError("Language must be EN or MS.")
        self.update_context(session_id, {"language": language})

    def get_history(self, session_id: str, max_turns: int = 10) -> List[Dict[str, Any]]:
        """Retrieve recent conversation history for this customer."""
        cust = self._resolve_customer(session_id, create_if_missing=False)
        if not cust:
            return []
        limit = max_turns * 2
        rows = (
            self.db.query(ChatMessage)
            .filter(ChatMessage.customer_id == cust.customer_id)
            .order_by(ChatMessage.created_at.desc())
            .limit(limit)
            .all()
        )
        rows.reverse()
        result = []
        for r in rows:
            role = "user" if r.sender == "customer" else "model"
            entry = {
                "role": role,
                "content": r.content,
                "timestamp": r.created_at.isoformat() if r.created_at else None,
                "feedback": r.feedback,
                "id": str(r.message_id),
            }
            result.append(entry)
        return result

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        extra_data: Optional[Dict[str, Any]] = None,
        channel: str = "WHATSAPP",
    ) -> None:
        """Append a message turn to normalized ChatMessage rows."""
        self._ensure_context(session_id, channel)
        sender = "customer" if role in ("user", "customer") else "bot"
        cust = self._resolve_customer(session_id, create_if_missing=True)

        feedback = None
        if extra_data:
            raw_fb = extra_data.get("feedback")
            if raw_fb in ("ok", "wrong"):
                feedback = raw_fb

        msg = ChatMessage(
            customer_id=cust.customer_id,
            sender=sender,
            content=content,
            feedback=feedback,
            created_at=_next_message_time(),
        )
        self.db.add(msg)
        self.db.commit()

    def update_context(self, session_id: str, context_updates: Dict[str, Any]) -> None:
        """Update draft state or session parameters in the session context."""
        with self._queue_lock:
            ctx = self._ensure_context(session_id)
            ctx.update(context_updates)

    def get_vault(self, session_id: str) -> Dict[str, Any]:
        """Fetch the local PII vault for this session."""
        with self._queue_lock:
            ctx = self._ensure_context(session_id)
            return dict(ctx.get("pii_vault", {}))

    def update_vault(self, session_id: str, new_pii: Dict[str, Any]) -> Dict[str, Any]:
        """Merge newly discovered PII into the local vault without exposing to LLM."""
        with self._queue_lock:
            ctx = self._ensure_context(session_id)
            vault = dict(ctx.get("pii_vault", {}))
            vault.update({k: v for k, v in new_pii.items() if v})
            ctx["pii_vault"] = vault
            return vault

    def clear_session(self, session_id: str, delete_row: bool = True) -> None:
        """Reset or delete session messages and context completely for a user."""
        self.release_bot_queue(session_id)
        cust = self._resolve_customer(session_id, create_if_missing=False)
        if cust:
            self.db.query(ChatMessage).filter(ChatMessage.customer_id == cust.customer_id).delete()
            self.db.commit()
        with self._queue_lock:
            if delete_row:
                _SESSION_CONTEXTS.pop(session_id, None)
                _SESSION_CHANNELS.pop(session_id, None)
            else:
                _SESSION_CONTEXTS[session_id] = {}

    def pause_session(self, session_id: str) -> None:
        """End the conversation but keep its messages (Claudia reviews them in the dashboard).
        The next message starts a fresh conversation: queue slot freed, in-memory state reset."""
        self.release_bot_queue(session_id)
        with self._queue_lock:
            if session_id in _SESSION_CONTEXTS:
                _SESSION_CONTEXTS[session_id] = {}

    def end_idle_conversations(self, max_idle_minutes: Optional[int] = None) -> List[str]:
        """Close conversations with no activity for max_idle_minutes: send the goodbye, keep the history."""
        minutes = settings.CHAT_IDLE_END_MINUTES if max_idle_minutes is None else max_idle_minutes
        cutoff = datetime.utcnow() - timedelta(minutes=minutes)
        due = []
        with self._queue_lock:
            for sid, context in list(_SESSION_CONTEXTS.items()):
                last = context.get("last_activity_at")
                if not last or context.get("live_chat_active") is True:
                    continue  # never active / already ended, or Claudia is chatting
                waiting = (isinstance(context.get("bot_queue_number"), int)
                           and not context.get("bot_queue_closed_at")
                           and context.get("bot_queue_active") is not True)
                if waiting:
                    continue  # still waiting for a turn: not their silence
                try:
                    idle = datetime.fromisoformat(last) < cutoff
                except ValueError:
                    idle = True
                if idle:
                    due.append((sid, dict(context), _SESSION_CHANNELS.get(sid, "WHATSAPP")))
        ended = []
        for sid, context, channel in due:
            language = context.get("language") if context.get("language") in ("EN", "MS") else "EN"
            text = CHAT_IDLE_ENDED_MESSAGE[language]
            target = session_target(sid, context)
            if channel == "WHATSAPP" and target:
                send_whatsapp_text(target, f"{AI_LABEL}{text}")
            try:
                self.append_message(sid, role="model", content=text, channel=channel)
            except Exception as exc:
                self.db.rollback()
                record_error("Save idle goodbye", exc, {"session_id": sid})
            self.pause_session(sid)
            record_event("message_out", f"Ended an idle conversation (no reply for {minutes} min)", text, session=sid)
            ended.append(sid)
        return ended

    def mark_message_wrong(
        self,
        session_id: str,
        message_index: int,
        reviewer: str = "dashboard",
        reason: Optional[str] = None,
    ) -> None:
        """Mark a stored model reply as incorrect for owner feedback."""
        cust = self._resolve_customer(session_id, create_if_missing=False)
        if not cust:
            raise ValueError("Chat session not found.")
        messages = (
            self.db.query(ChatMessage)
            .filter(ChatMessage.customer_id == cust.customer_id)
            .order_by(ChatMessage.created_at.asc())
            .all()
        )
        if not messages:
            raise ValueError("Chat session not found.")
        if message_index < 0 or message_index >= len(messages):
            raise ValueError("Chat message index is out of range.")
        message = messages[message_index]
        if message.sender != "bot":
            raise ValueError("Only AI replies can be marked as wrong.")
        message.feedback = "wrong"
        self.db.commit()

    # ─── Bot Queue ──────────────────────────────────────────────────────

    def assign_bot_queue_ticket(self, session_id: str) -> Dict[str, int]:
        """Reserve the single bot slot or return this session's current queue status."""
        self.release_idle_bot_sessions()
        with self._queue_lock:
            context = self._ensure_context(session_id)
            if context.pop("bot_queue_closed_at", None):
                context.pop("bot_queue_number", None)
                context["bot_queue_active"] = False

            all_numbers = []
            active_numbers = []
            for sid, q_context in _SESSION_CONTEXTS.items():
                if sid == session_id:
                    continue
                number = q_context.get("bot_queue_number")
                if isinstance(number, int):
                    all_numbers.append(number)
                    if q_context.get("bot_queue_active") is True:
                        active_numbers.append(number)

            existing_number = context.get("bot_queue_number")
            if context.get("bot_queue_active") is True and isinstance(existing_number, int):
                queue_number = existing_number
                current_number = queue_number
            elif active_numbers:
                if not isinstance(existing_number, int):
                    queue_number = max(all_numbers, default=0) + 1
                    context["bot_queue_number"] = queue_number
                else:
                    queue_number = existing_number
                context["bot_queue_active"] = False
                current_number = min(active_numbers)
            else:
                if isinstance(existing_number, int):
                    queue_number = existing_number
                else:
                    queue_number = max(all_numbers, default=0) + 1
                    context["bot_queue_number"] = queue_number
                context["bot_queue_active"] = True
                current_number = queue_number
                active_numbers.append(queue_number)

            context["bot_queue_current_number"] = current_number
            context["bot_queue_last_active_at"] = datetime.utcnow().isoformat()
            return {
                "queue_number": queue_number,
                "current_number": current_number,
            }

    def get_bot_queue_status(self, session_id: str) -> Optional[Dict[str, int]]:
        with self._queue_lock:
            context = _SESSION_CONTEXTS.get(session_id)
            if not context:
                return None
            queue_number = context.get("bot_queue_number")
            if not isinstance(queue_number, int):
                return None

            active_numbers = []
            for q_context in _SESSION_CONTEXTS.values():
                number = q_context.get("bot_queue_number")
                if q_context.get("bot_queue_active") is True and isinstance(number, int):
                    active_numbers.append(number)

            current_number = min(active_numbers) if active_numbers else queue_number
            return {"queue_number": queue_number, "current_number": current_number}

    def release_bot_queue(self, session_id: str) -> Optional[int]:
        """Release this session's bot slot and advance the queue to the next customer."""
        with self._queue_lock:
            context = _SESSION_CONTEXTS.get(session_id)
            if not context:
                return None
            context["bot_queue_active"] = False
            context["bot_queue_closed_at"] = datetime.utcnow().isoformat()

            waiting_sessions = []
            for sid, q_context in _SESSION_CONTEXTS.items():
                if sid == session_id:
                    continue
                q_num = q_context.get("bot_queue_number")
                if (
                    isinstance(q_num, int)
                    and not q_context.get("bot_queue_closed_at")
                    and q_context.get("live_chat_active") is not True
                ):
                    waiting_sessions.append((q_num, sid, q_context))

            active_sessions = [
                (sid, ctx) for _, sid, ctx in waiting_sessions if ctx.get("bot_queue_active") is True
            ]

            promoted_sid = None
            promoted_ctx = None
            if not active_sessions and waiting_sessions:
                waiting_sessions.sort(key=lambda x: x[0])
                lowest_number, next_sid, next_context = waiting_sessions[0]
                next_context["bot_queue_active"] = True
                next_context["bot_queue_current_number"] = lowest_number
                promoted_sid = next_sid
                promoted_ctx = next_context
                current_number = lowest_number
            elif active_sessions:
                current_number = min(ctx.get("bot_queue_number") for _, ctx in active_sessions)
            else:
                current_number = None

            if current_number is not None:
                for q_context in _SESSION_CONTEXTS.values():
                    if isinstance(q_context.get("bot_queue_number"), int) and not q_context.get("bot_queue_closed_at"):
                        q_context["bot_queue_current_number"] = current_number

            if promoted_sid is not None and promoted_ctx is not None:
                promoted_ctx["bot_queue_last_active_at"] = datetime.utcnow().isoformat()
                chan = _SESSION_CHANNELS.get(promoted_sid, "WHATSAPP")
                self.notify_turn(promoted_sid, chan, promoted_ctx, "bot")

            return current_number

    # ─── Live Chat Queue ────────────────────────────────────────────────

    def assign_queue_ticket(self, session_id: str) -> Dict[str, int]:
        """Assign a persistent queue number and return it with the current number."""
        with self._queue_lock:
            context = self._ensure_context(session_id)
            existing_number = context.get("live_chat_queue_number")

            queue_numbers = []
            active_numbers = []
            for q_context in _SESSION_CONTEXTS.values():
                number = q_context.get("live_chat_queue_number")
                if isinstance(number, int):
                    queue_numbers.append(number)
                if q_context.get("live_chat_active") is True and isinstance(number, int):
                    active_numbers.append(number)

            if not existing_number or existing_number not in active_numbers:
                next_number = max(queue_numbers, default=0) + 1
                context["live_chat_queue_number"] = next_number
                context["live_chat_active"] = True
                active_numbers.append(next_number)

            queue_number = context["live_chat_queue_number"]
            current_number = min(active_numbers) if active_numbers else queue_number
            context["live_chat_current_number"] = current_number
            return {
                "queue_number": queue_number,
                "current_number": current_number,
            }

    def get_queue_status(self, session_id: str) -> Optional[Dict[str, int]]:
        with self._queue_lock:
            context = _SESSION_CONTEXTS.get(session_id)
            if not context or context.get("live_chat_active") is not True:
                return None

            active_numbers = []
            for q_context in _SESSION_CONTEXTS.values():
                number = q_context.get("live_chat_queue_number")
                if q_context.get("live_chat_active") is True and isinstance(number, int):
                    active_numbers.append(number)

            current_number = min(active_numbers) if active_numbers else context.get("live_chat_queue_number")
            queue_number = context.get("live_chat_queue_number")
            if not isinstance(queue_number, int) or not isinstance(current_number, int):
                return None
            return {"queue_number": queue_number, "current_number": current_number}
