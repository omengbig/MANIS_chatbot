from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timedelta
import json
import re
import time
from typing import Dict, Any, List, Optional
import pytz
from google import genai
from google.genai import types
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.bot_config import load_config
from app.core.error_store import record_error, record_event
from app.services.booking_service import (
    ACTIVE_STATUSES,
    BookingService,
    CLOSING_TIME,
    MAX_BOOKINGS_PER_DAY,
    OPENING_TIME,
)
from app.services.session_service import SessionService
from app.services.pii_scrubber import PIIScrubberService
from app.schemas.booking import BookingCreate
from app.models.booking import (
    AIVerdict, Booking, BookingStatus, BusinessSchedule, Customer, Design, FaqEntry,
)
from app.services.ai_controls import AIBusy, AILimitExceeded, usage_limiter
from app.services.session_service import (
    CHAT_ENDED_MESSAGE, CONVERSATION_END_MESSAGES, since_last_end,
)
from app.services import owner_email


# FR-AI-03: every bot reply starts with this label; owner-typed messages never pass through here.
AI_LABEL = "AI Assistant: "
_LABEL_RE = re.compile(r"^\s*(?:\*|_)*AI Assistant(?:\*|_)*\s*:\s*", re.IGNORECASE)
_OLD_FOOTER_RE = re.compile(r"\s*_?🤖 Automated Assistant_?\s*$")
# FR-AI-02 / NFR-AI-02 hard timeout. Raised from the SRS's 8s: measured Gemini calls take 4-6s each
# and most steps need 2 calls, so 8s handed nearly every booking step to live chat.
AI_TIMEOUT_SECONDS = 40  # Gemini occasionally spikes to ~18s for one round; 20s handed those to live chat
AI_WAIT_NOTICE_SECONDS = 10  # no answer by then: WhatsApp customers get WAIT_NOTICE_MESSAGE once
WAIT_NOTICE_MESSAGE = {
    "EN": "Thanks for waiting, I'm checking that for you. This may take a few more seconds…",
    "MS": "Terima kasih kerana menunggu, saya sedang menyemaknya untuk anda. Ini mungkin mengambil masa beberapa saat lagi…",
}

# Developer rules: editable in Dashboard > Settings > Developer options; empty override = this default.
# Placeholders filled per message: {language_name} {faq_context} {services} {social_links} {my_bookings}
# {current_time} {timezone} {deposit_policy}
DEFAULT_DEV_RULES = """
### RUNTIME CONTEXT
Conversation language: {language_name}. Reply in {language_name} unless the customer writes in the other supported language (English or Bahasa Melayu).

Current local time: {current_time} (Timezone: {timezone}). Convert relative dates ("tomorrow", "this Friday", "next week") to an exact YYYY-MM-DD date from this time.

FAQ knowledge base (non-transactional questions only; live database tools override this text):
{faq_context}

Active services (live from the database; use service_id only inside tool calls, never show it to the customer):
{services}

Salon TikTok/social link: {social_links}

This customer's upcoming bookings (live; use booking_id only inside tool calls, never show it):
{my_bookings}

Deposit policy: {deposit_policy}

### LIVE DATA CONTRACT
1. The database is the only source of truth for services, designs, hours, availability and bookings. Conversation history is context only and never proves a booking still exists.
2. The Active services list, social link and the customer's upcoming bookings above are already live: answer from them directly. Do NOT call `get_services` or `get_my_bookings` unless those lists say they are unavailable.
3. Every reply must finish fast: use as few tool calls as possible (normally one per turn). `request_reschedule`, `cancel_booking` and `create_booking_request` validate the slot themselves, so never call `check_slot_availability` first just to double-check.
4. If a tool returns no records, say no matching records are currently configured or found.
5. Never ask the customer for a booking ID; take it from the bookings list above.
6. A customer may hold several bookings at once, including bookings for other people (family, friends). Never refuse or discourage a new booking because they already have one; only the slot and daily-capacity rules apply.
7. If "Saved customer details" are given above, do NOT ask for the name or phone number: use them and show both in the final booking summary, which offers 1️⃣ Confirm & submit, 2️⃣ Change slot or service, 3️⃣ Change name, phone number or allergies, 4️⃣ Cancel request. Before that summary, ask about allergies ONCE per booking (after the phone number, or after the time when details are saved), in exactly these words: "{ALLERGY_QUESTION}" (Bahasa Melayu: "{ALLERGY_QUESTION_MS}"). The answer reaches you as [ALLERGY_NOTE] or "1 (no allergies)"; show it in the summary as "Allergies: [ALLERGY_NOTE]" or "Allergies: None". Never reveal allergies saved on a profile. Otherwise ask for the name exactly ONCE per booking, in these words: "{NAME_QUESTION}" (Bahasa Melayu: "{NAME_QUESTION_MS}"), then for the phone number. The name is who the appointment is for; never ask for "your name" separately. If the customer says the booking is for someone else, ask for that person's name. When listing bookings, show every booking on this WhatsApp number with who it is for (copy [BOOKED_FOR_n] tokens exactly as given).

### CUSTOMER-FACING FORMAT (overrides any conflicting formatting rule above)
- Whenever the customer has to choose something (service, design, which booking, next action, yes/no), show the choices as a numbered list (1️⃣, 2️⃣, 3️⃣…) and ask them to reply with a number only. Never make them type the name of an option.
- The ONLY exception is time slots: always list them as bullets (`•`) without numbers, and ask the customer to type the time they want (e.g. 2:00 PM).
- To choose a service or one of their bookings, copy the number shown in front of it in the lists above. Read a number reply as the option with that number in your LAST message.
- "View services & prices" (and any request to see services or book) shows the Active services as one numbered list, each line "<number> <name> (RM<price>, <minutes> min)", using the numbers above, then "0️⃣ Back to main menu" and "Kindly reply with a number only". There is no separate price list and no "Select service" step. When the customer replies with a service number, confirm that service and ask for the date; 0 shows the main menu again. Never offer "View nail designs" as an option; show designs only if the customer asks for them.
- Main menu: 1️⃣ View services & prices, 2️⃣ View my booking, 3️⃣ Notify Claudia to cancel/reschedule, 9️⃣ End chat. A customer who asks to book is shown the numbered service list.
- "View my booking": list their bookings as bullets (service, date, time, who it is for, status), then offer 1️⃣ Notify Claudia to cancel/reschedule, 0️⃣ Back to main menu. If they ask for confirmed bookings, list only the Confirmed ones; if there are none, say so and mention any pending requests. Cancelling or rescheduling is done by Claudia. When the customer asks for it (main menu 3, that option, or in their own words): if they have more than one booking, ask which one (numbered list); then ask 1️⃣ Cancel / 2️⃣ Reschedule; for a reschedule ask for the new date, then list every free time slot on that date as bullets (`check_slot_availability`) and ask them to type the time; then call `request_booking_change` (it checks the new slot and emails Claudia). Never call `escalate_to_owner` for a cancel/reschedule: the backend sends the customer the "wait for an update from Claudia" message itself. Use `escalate_to_owner` only for complaints, payment disputes or questions you cannot answer.
- Alternative slots: always list ALL `alternative_slots` you are given, never a shortened list.
- Every numbered menu ends with `9️⃣ End chat` (Bahasa Melayu: `9️⃣ Tamatkan sembang`) as its last option, except the service list. Never use 9️⃣ for anything else.
- When asking for the phone number, remind the customer to type it as 0123456789 (digits only, no spaces, dashes or +60).

### PRIVACY VAULT TOKENS
1. You may see [CUSTOMER_NAME], [PHONE_NUMBER] or [ALLERGY_NOTE]. Treat them as confirmed values and copy them into tool calls as-is.
2. If no name has been given, greet politely without a name. Never invent or guess one.
3. Never output WhatsApp LIDs, device identifiers or database keys.

### TOOL RESULT HANDLING
- `alternative_slots` present: apologise briefly and list every one of them as bullets (same day first, otherwise the nearest date given), then ask the customer to type the time they want.
- `slot_taken`: the slot was taken while chatting; say so and re-list `alternative_slots`.
- `lead_time_violation` / `past_date`: explain the rule and re-list `alternative_slots`.
- `create_booking_request`: call it only after the customer replies 1 at the final confirmation, with `ai_verdict` ("APPROVE" or "REJECT") and a short `ai_reason`. Use the saved customer details if given; otherwise the customer must have typed their full name and contact phone number. Never invent a name. `need_name` / `need_phone` / `need_allergy` -> ask for that item. On `pending_review`, reply with the `customer_message` only (no deposit request). With `standby` (someone requested that time first), the message offers `other_free_slots`; if the customer then types one of those times, call `create_booking_request` again for it (the standby request is replaced). Only bookings Claudia has confirmed hold a slot, so a slot with someone else's unconfirmed request is still offered.
- `cancel_booking`: `confirmation_required` -> deposit warning + numbered confirmation; `cancelled` -> confirm the slot is released and Claudia is notified; `needs_owner_approval` -> Claudia will review because it is within 24 hours; `too_late` -> it is less than 3 hours before the appointment, so it cannot be changed in chat and Claudia has been notified.
- `request_reschedule`: `sent_to_owner` -> Claudia reviews every reschedule personally and will reply; `slot_unavailable` -> re-list `alternative_slots`; `too_late` -> as above.
- `request_booking_change`: `need_new_slot` -> ask for the new date, list the free slots, ask for the time; `slot_unavailable` -> list every `alternative_slots` and ask them to type the time; `sent_to_owner` / `too_late` -> Claudia has the request (the backend sends the final message).
- When showing services or designs, add the social link at the end of the list if one is configured.
- The backend adds the "AI Assistant:" label to every reply. Never write that label or any footer yourself.
""".strip()

HOLDING_MESSAGE = {
    "EN": "Thanks for your message! The owner will reply soon.",
    "MS": "Terima kasih atas mesej anda! Pemilik akan membalas tidak lama lagi.",
}
# Too many AI messages this minute: the customer simply sends again (no live chat).
BUSY_MESSAGE = {
    "EN": "We're receiving a lot of messages right now. Please send your message again in a minute.",
    "MS": "Kami sedang menerima banyak mesej sekarang. Sila hantar semula mesej anda dalam seminit.",
}
# The AI could not answer (slow, out of quota, error or empty): the message is recorded and emailed to the owner.
RECORDED_MESSAGE = {
    "EN": "Sorry, I can't reply properly right now. Your message has been recorded and sent to Claudia, "
          "who will get back to you soon.",
    "MS": "Maaf, saya tidak dapat membalas dengan betul sekarang. Mesej anda telah direkodkan dan dihantar "
          "kepada Claudia, yang akan menghubungi anda tidak lama lagi.",
}


def is_quota_error(exc: BaseException) -> bool:
    """Google rejected the call for quota/rate limit (HTTP 429 / RESOURCE_EXHAUSTED)."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    text = str(exc).strip().upper()
    return code == 429 or "RESOURCE_EXHAUSTED" in text or text.startswith("429")
# Plain-English names for the live activity feed in the dashboard.
TOOL_LABELS = {
    "get_services": "looked up the service menu",
    "get_business_info": "checked opening hours and business info",
    "get_public_designs": "fetched nail designs",
    "check_slot_availability": "checked if a time slot is free",
    "find_alternative_slots": "searched for other free slots",
    "create_booking_request": "created a booking request",
    "get_my_bookings": "looked up the customer's bookings",
    "lookup_my_bookings": "looked up one booking",
    "get_cancellation_reason": "checked why a booking was cancelled",
    "cancel_booking": "tried to cancel a booking",
    "request_reschedule": "sent a reschedule request",
    "request_booking_change": "sent a cancel/reschedule request to the owner",
    "escalate_to_owner": "handed the chat to the owner",
}
# Sent word-for-word after a booking request is saved (replaces the model's own wording).
BOOKING_RECEIVED_MESSAGE = {
    "EN": "We have received your booking! Your slot is pending confirmation. Kindly wait for an update from us. Thank you!",
    "MS": "Kami telah menerima tempahan anda! Slot anda sedang menunggu pengesahan. Sila tunggu makluman daripada kami. Terima kasih!",
}
# Sent instead when someone else requested the same time first: this request is their backup.
BOOKING_STANDBY_MESSAGE = {
    "EN": "We have received your booking request! Another customer requested this slot first, so your request "
          "is on standby — if theirs isn't approved, yours is next.",
    "MS": "Kami telah menerima permintaan tempahan anda! Pelanggan lain telah meminta slot ini terlebih dahulu, "
          "jadi permintaan anda dalam senarai menunggu — jika permintaan mereka tidak diluluskan, giliran anda seterusnya.",
}
BOOKING_STANDBY_OTHER_SLOTS = {
    "EN": "If you'd prefer another time, these slots on {date} are still open:\n{times}\n\n"
          "Type the time you want, or kindly wait for an update from us.",
    "MS": "Jika anda mahu masa lain, slot ini pada {date} masih kosong:\n{times}\n\n"
          "Taip masa yang anda mahu, atau sila tunggu makluman daripada kami.",
}
BOOKING_STANDBY_WAIT = {
    "EN": "Kindly wait for an update from us. Thank you!",
    "MS": "Sila tunggu makluman daripada kami. Terima kasih!",
}
# Sent word-for-word after a cancel/reschedule request reaches Claudia (no live-chat queue).
CHANGE_REQUEST_MESSAGE = {
    ("cancel", "EN"): (
        "Your request to cancel your {service} booking on {date} at {time} has been sent to Claudia. "
        "Kindly wait for an update from her. Thank you!"
    ),
    ("cancel", "MS"): (
        "Permintaan anda untuk membatalkan tempahan {service} pada {date} jam {time} telah dihantar kepada Claudia. "
        "Sila tunggu makluman daripada beliau. Terima kasih!"
    ),
    ("reschedule", "EN"): (
        "Your request to reschedule your {service} booking on {date} at {time} to {new_date} at {new_time} "
        "has been sent to Claudia. Kindly wait for an update from her. Thank you!"
    ),
    ("reschedule", "MS"): (
        "Permintaan anda untuk menjadualkan semula tempahan {service} pada {date} jam {time} kepada {new_date} "
        "jam {new_time} telah dihantar kepada Claudia. Sila tunggu makluman daripada beliau. Terima kasih!"
    ),
    ("reschedule_open", "EN"): (
        "Your request to reschedule your {service} booking on {date} at {time} has been sent to Claudia. "
        "Kindly wait for an update from her. Thank you!"
    ),
    ("reschedule_open", "MS"): (
        "Permintaan anda untuk menjadualkan semula tempahan {service} pada {date} jam {time} telah dihantar "
        "kepada Claudia. Sila tunggu makluman daripada beliau. Terima kasih!"
    ),
}
MAIN_MENU_TEXT = {
    "EN": (
        "How can I help you today? Reply with a number only or ask a question:\n"
        "1️⃣ View services & prices\n"
        "2️⃣ View my booking\n"
        "3️⃣ Notify Claudia to cancel/reschedule\n"
        "9️⃣ End chat"
    ),
    "MS": (
        "Bagaimana saya boleh bantu anda hari ini? Balas dengan nombor sahaja atau tanya soalan:\n"
        "1️⃣ Lihat servis & harga\n"
        "2️⃣ Lihat tempahan saya\n"
        "3️⃣ Maklumkan Claudia untuk batal/jadual semula\n"
        "9️⃣ Tamatkan sembang"
    ),
}
GREETINGS = {"hi", "hello", "hey", "hai", "halo", "helo", "menu", "start"}
# Common Malay words: a returning customer writing these is answered in Bahasa Melayu.
MALAY_HINTS = {
    "saya", "nak", "mahu", "tempah", "tempahan", "boleh", "harga", "batal", "tukar", "bila", "berapa",
    "terima", "kasih", "tolong", "ada", "tak", "tidak", "esok", "hari", "pukul", "servis",
    "apa", "bagaimana", "selamat", "pagi", "petang", "malam", "nk", "sy", "blh",
}


def looks_malay(text: str) -> bool:
    words = re.findall(r"[a-z]+", (text or "").lower())
    return any(word in MALAY_HINTS for word in words)


# FR-10 E2: sent when Claudia approves or rejects a request in the app.
BOOKING_UPDATE_MESSAGE = {
    # A backup request: Claudia approved the earlier request for the same time.
    ("displaced", "EN"): (
        "Sorry, the {time} slot on {date} for {service} has been given to another customer who requested it "
        "first, so your request for it has been cancelled. Please message us to choose another slot."
    ),
    ("displaced", "MS"): (
        "Maaf, slot {time} pada {date} untuk {service} telah diberikan kepada pelanggan lain yang memintanya "
        "terlebih dahulu, jadi permintaan anda telah dibatalkan. Sila hubungi kami untuk memilih slot lain."
    ),
    ("confirmed", "EN"): (
        "Good news! Your booking for {service} on {date} at {time} has been approved by Claudia, "
        "and your slot is now reserved. See you then!"
    ),
    ("confirmed", "MS"): (
        "Berita baik! Tempahan anda untuk {service} pada {date} jam {time} telah diluluskan oleh Claudia, "
        "dan slot anda kini telah ditempah. Jumpa nanti!"
    ),
    ("rejected", "EN"): (
        "Sorry, your booking request for {service} on {date} at {time} was not approved. "
        "Reason: {reason}. You can reply here to choose another slot."
    ),
    ("rejected", "MS"): (
        "Maaf, permintaan tempahan anda untuk {service} pada {date} jam {time} tidak diluluskan. "
        "Sebab: {reason}. Anda boleh balas di sini untuk memilih slot lain."
    ),
    ("cancelled", "EN"): (
        "Your booking for {service} on {date} at {time} has been cancelled by Claudia. "
        "You can reply here to choose another slot."
    ),
    ("cancelled", "MS"): (
        "Tempahan anda untuk {service} pada {date} jam {time} telah dibatalkan oleh Claudia. "
        "Anda boleh balas di sini untuk memilih slot lain."
    ),
    # FR-14: 24 hours before a confirmed appointment (reminders.py).
    ("reminder", "EN"): (
        "Reminder: your appointment for {service} is on {date} at {time}. "
        "Reply here if you need to make a change. See you then!"
    ),
    ("reminder", "MS"): (
        "Peringatan: temujanji anda untuk {service} adalah pada {date} jam {time}. "
        "Balas di sini jika anda perlu membuat perubahan. Jumpa nanti!"
    ),
    ("cancellation_approved", "EN"): (
        "Your cancellation request was approved. Your booking for {service} on {date} at {time} is now cancelled."
    ),
    ("cancellation_approved", "MS"): (
        "Permintaan pembatalan anda telah diluluskan. Tempahan anda untuk {service} pada {date} jam {time} kini dibatalkan."
    ),
    ("cancellation_declined", "EN"): (
        "Your cancellation request was not approved. Your booking for {service} on {date} at {time} is still confirmed."
    ),
    ("cancellation_declined", "MS"): (
        "Permintaan pembatalan anda tidak diluluskan. Tempahan anda untuk {service} pada {date} jam {time} masih disahkan."
    ),
    # Sent after the move, so {date} and {time} are the new time.
    ("reschedule_approved", "EN"): (
        "Your reschedule request was approved. Your booking for {service} is now on {date} at {time}. See you then!"
    ),
    ("reschedule_approved", "MS"): (
        "Permintaan tukar masa anda telah diluluskan. Tempahan anda untuk {service} kini pada {date} jam {time}. "
        "Jumpa nanti!"
    ),
    ("reschedule_declined", "EN"): (
        "Sorry, your reschedule request was not approved. Your booking for {service} stays on {date} at {time}. "
        "You can reply here to ask for another time."
    ),
    ("reschedule_declined", "MS"): (
        "Maaf, permintaan tukar masa anda tidak diluluskan. Tempahan anda untuk {service} kekal pada {date} "
        "jam {time}. Anda boleh balas di sini untuk meminta masa lain."
    ),
}
END_OPTION_EMOJI = "9️⃣"  # menus offer "9️⃣ End chat"; replying 9 then ends the conversation


def sorted_services(services) -> list:
    """The one service order shown to customers and given to Gemini: by type, then name."""
    return sorted(services, key=lambda s: (s.service_type or "", s.name))


# Typed requests answered with the numbered service list (exact, lower-case).
SERVICE_MENU_REQUESTS = {
    "view services", "view services & prices", "view services and prices", "services", "service",
    "price list", "pricelist", "prices", "price", "servis", "harga", "senarai harga",
    "lihat servis", "lihat servis & harga", "lihat servis dan harga",
}
MAIN_MENU_SERVICES_LABELS = ("View services & prices", "Lihat servis & harga")
SERVICES_UNAVAILABLE_MESSAGE = (
    "Our service menu is currently being updated. Please check back shortly or wait for the owner to reply."
)


def service_menu_text(services, language: str = "EN", social_link: str = "") -> str:
    """Main menu 1: every active service as a numbered choice, ready to book."""
    if not services:
        return SERVICES_UNAVAILABLE_MESSAGE
    malay = language == "MS"
    lines = [
        "Sila pilih servis yang anda ingin tempah dengan membalas nombor yang berkaitan:"
        if malay else
        "Please select the service you would like to book by replying with the corresponding number:",
        "",
    ]
    for i, s in enumerate(sorted_services(services), start=1):
        lines.append(f"{menu_number(i)} {s.name} (RM{float(s.price_rm):g}, {s.duration_max} min)")
    if social_link:
        lines.append(("Lihat lebih banyak hasil kerja kami: " if malay else "See more of our work: ") + social_link)
    lines.append("0️⃣ Kembali ke menu utama" if malay else "0️⃣ Back to main menu")
    lines += ["", "Sila balas dengan nombor sahaja" if malay else "Kindly reply with a number only"]
    return "\n".join(lines)


def menu_number(position: int) -> str:
    """Keycap number of the nth option (1-based). Skips 9, which always means "End chat"."""
    number = position if position < 9 else position + 1
    return "".join(f"{digit}\ufe0f\u20e3" for digit in str(number))


# The one wording for the name question (dev rules, tool errors); answers to it are masked as the name.
NAME_QUESTION = "Who is this booking for? Please type their full name."
NAME_QUESTION_MS = "Tempahan ini untuk siapa? Sila taip nama penuh mereka."
# Asked once per booking, before the summary. The backend reads the next reply as the answer.
ALLERGY_QUESTION = (
    "Before I show your booking summary: do you have any allergies or skin sensitivities Claudia should "
    "know about (e.g. latex, acrylic)? Reply 1️⃣ if none, or type them."
)
ALLERGY_QUESTION_MS = (
    "Sebelum saya tunjukkan ringkasan tempahan anda: adakah anda mempunyai sebarang alahan atau sensitiviti "
    "kulit yang perlu Claudia tahu (cth. lateks, akrilik)? Balas 1️⃣ jika tiada, atau taip alahan anda."
)
ALLERGY_QUESTION_MARKERS = ("any allergies or skin sensitivities", "sebarang alahan atau sensitiviti kulit")
NO_ALLERGY_REPLIES = {
    "1", "1️⃣", "no", "none", "nope", "nil", "no allergies", "no allergy", "nothing", "tiada", "takde",
    "tak ada", "tidak", "tiada alahan", "tak", "x",
}
LATE_CHANGE_HOURS = 24  # cancel/reschedule inside 24h needs the owner
MIN_CHANGE_NOTICE_HOURS = 3  # inside 3h no change is accepted via chat


def request_live_chat_handoff(
    db: Session,
    session_id: str,
    reason: str = "automatic_handoff",
    customer_phone: Optional[str] = None,
    customer_jid: Optional[str] = None,
    holding: bool = False,
) -> str:
    """Activate the same live-chat handoff used by the /livechat command.

    holding=True prefixes the SRS holding reply, used when the AI is unavailable."""
    session_service = SessionService(db)
    session_service.release_bot_queue(session_id)
    queue_status = session_service.assign_queue_ticket(session_id)
    language = session_service.get_language(session_id)
    vault = {}
    if customer_phone:
        vault["customer_phone"] = customer_phone
    if customer_jid:
        vault["customer_jid"] = customer_jid
    if vault:
        session_service.update_vault(session_id, vault)
    session_service.update_context(
        session_id,
        {
            "live_chat_active": True,
            "live_chat_requested_at": datetime.utcnow().isoformat(),
            "live_chat_reason": reason,
        },
    )
    if language == "MS":
        reply = (
            "Permintaan sembang langsung telah diterima. "
            f"Nombor giliran anda ialah {queue_status['queue_number']}. "
            "Sila tunggu giliran anda. "
            f"Nombor semasa: {queue_status['current_number']}"
        )
    else:
        reply = (
            "Your live chat request has been received. "
            f"Your turn number is {queue_status['queue_number']}. "
            "Please wait for your turn. "
            f"Current number: {queue_status['current_number']}"
        )
    if holding:
        reply = f"{HOLDING_MESSAGE.get(language or 'EN', HOLDING_MESSAGE['EN'])}\n{reply}"
    session_service.append_message(session_id, role="model", content=reply)
    return reply


def send_booking_update(db: Session, booking: Booking, decision: str, reason: Optional[str] = None) -> bool:
    """send_booking_message for callers that only need to know whether it was sent."""
    return send_booking_message(db, booking, decision, reason) is None


def send_booking_message(db: Session, booking: Booking, decision: str, reason: Optional[str] = None) -> Optional[str]:
    """Tell the customer on WhatsApp what Claudia decided (a BOOKING_UPDATE_MESSAGE key).

    Goes to the chat the booking was made in, which need not be active, in that chat's language if
    known, and is kept in its history so the bot knows about it. Returns None when sent, else why not."""
    from app.services import session_service as outbound
    from app.services.customer_messages import booking_address

    target = booking_address(booking)
    if not target:
        return "no_contact"
    phone = booking.customer.whatsapp_phone if booking.customer else None
    session_id = outbound.find_session_for_booking(str(booking.appointment_id), phone)
    sessions = SessionService(db)
    language = (sessions.get_language(session_id) if session_id else None) or "EN"

    local_start = BookingService(db)._to_local_dt(booking.start_at)
    default_reason = "Rejected by owner." if language == "EN" else "Ditolak oleh pemilik."
    text = BOOKING_UPDATE_MESSAGE[(decision, language)].format(
        service=booking.service.name if booking.service else ("your appointment" if language == "EN" else "temujanji anda"),
        date=local_start.strftime("%d %b %Y"),
        time=local_start.strftime("%I:%M %p").lstrip("0"),
        reason=(reason or default_reason).strip().rstrip("."),
    )
    failure = outbound.deliver_whatsapp(target, f"{AI_LABEL}{text}")
    if session_id and not failure:
        try:
            sessions.append_message(session_id, role="model", content=text)
        except Exception as exc:
            db.rollback()
            record_error("Booking update history", exc, {"session_id": session_id})
    return failure


# Cached client singleton to avoid recreating TLS/TCP connection on every message
_cached_client: Optional[genai.Client] = None
_cached_api_key: Optional[str] = None


def get_genai_client(api_key: str) -> genai.Client:
    global _cached_client, _cached_api_key
    if _cached_client is None or _cached_api_key != api_key:
        # Retries one model call on transient Google errors; tools already run are not repeated.
        # AI_TIMEOUT_SECONDS around send_message still caps the total.
        _cached_client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(
                attempts=2, initial_delay=0.3, max_delay=1.0, http_status_codes=[429, 500, 502, 503, 504],
            )),
        )
        _cached_api_key = api_key
    return _cached_client


class AIAgentService:
    def __init__(self, db: Session):
        self.db = db
        self.last_debug: Dict[str, Any] = {}
        self.config = load_config(db)
        self.booking_service = BookingService(db)
        self.session_service = SessionService(db)

        tz_name = self.config.get("default_timezone") or settings.DEFAULT_TIMEZONE or "Asia/Singapore"
        self.tz = pytz.timezone(tz_name)

        api_key = self.config.get("gemini_api_key") or settings.GEMINI_API_KEY
        if not api_key:
            raise ValueError("Gemini API Key is not configured. Please set it in the Dashboard or .env file.")

        self.client = get_genai_client(api_key)
        self.model_name = self.config.get("model_name", "gemini-3.5-flash-lite")
        self.temperature = float(self.config.get("temperature", 0.3))

    def _standby_reply(self, day, other_slots: List[str]) -> str:
        language = self._active_language if self._active_language in ("EN", "MS") else "EN"
        text = BOOKING_STANDBY_MESSAGE[language]
        if other_slots:
            times = "\n".join(
                "• " + datetime.strptime(s, "%H:%M").strftime("%I:%M %p").lstrip("0") for s in other_slots
            )
            text += "\n\n" + BOOKING_STANDBY_OTHER_SLOTS[language].format(date=day.strftime("%d %b %Y"), times=times)
        else:
            text += "\n\n" + BOOKING_STANDBY_WAIT[language]
        return text

    def _change_request_reply(self, request: Dict[str, Any]) -> str:
        language = self._active_language if self._active_language in ("EN", "MS") else "EN"
        booking = request["booking"]
        local_start = self.booking_service._to_local_dt(booking.start_at)
        change = request["change"]
        new_date, new_time = request.get("new_date"), request.get("new_time")
        if change == "reschedule" and not (new_date and new_time):
            change = "reschedule_open"
        service = booking.service.name if booking.service else ("appointment" if language == "EN" else "temujanji")
        return CHANGE_REQUEST_MESSAGE[(change, language)].format(
            service=service,
            date=local_start.strftime("%d %b %Y"),
            time=local_start.strftime("%I:%M %p").lstrip("0"),
            new_date=new_date.strftime("%d %b %Y") if new_date else "",
            new_time=new_time.strftime("%I:%M %p").lstrip("0") if new_time else "",
        )

    def _known_customer(self, customer_phone: Optional[str], customer_jid: Optional[str]) -> Optional[Customer]:
        """The customer this chat belongs to: by its WhatsApp number, else by an earlier booking made in
        this same chat (WhatsApp may hide the number). Never by a typed number, which anyone could type."""
        try:
            if customer_phone and not PIIScrubberService._is_raw_lid(customer_phone):
                found = self.db.query(Customer).filter(Customer.whatsapp_phone == customer_phone).first()
                if found:
                    return found
            if customer_jid:
                booking = (
                    self.db.query(Booking)
                    .filter(Booking.customer_jid == customer_jid, Booking.customer_id.isnot(None))
                    .order_by(Booking.created_at.desc())
                    .first()
                )
                return booking.customer if booking else None
        except Exception as exc:
            self.db.rollback()
            record_error("Find returning customer", exc)
        return None

    def _get_system_instruction(self, my_bookings_text: str = "Not available.") -> str:
        """Inject current time and instructions for database-backed answers.

        Live services, social link and the customer's bookings go in the prompt so Gemini
        answers without extra tool rounds (each round costs ~4-6s of the timeout)."""
        now = datetime.now(self.tz)
        current_time_str = now.strftime("%A, %Y-%m-%d %H:%M")
        tz_name = self.config.get("default_timezone", "Asia/Singapore")

        system_prompt = self.config.get("system_prompt", "")
        # FR-AI-01: the owner-managed FAQ table is the knowledge base; the
        # free-text faq_context is only a fallback when the table is empty.
        faq_rows = self.db.query(FaqEntry).order_by(FaqEntry.updated_at.asc()).all()
        faq_context = (
            "\n".join(f"Q: {row.question}\nA: {row.answer}" for row in faq_rows)
            or self.config.get("faq_context", "")
        )
        # Menu is in the prompt so Gemini needn't spend a round calling get_business_info for ids.
        try:
            services = BookingService(self.db).list_services(active_only=True)
            services_text = "\n".join(
                f"{menu_number(i)} {s.service_type}: {s.name} · RM{float(s.price_rm):g} · {s.duration_max} min · service_id {s.service_id}"
                for i, s in enumerate(sorted_services(services), start=1)
            ) or "No active services are configured."
        except Exception as exc:
            self.db.rollback()
            record_error("Load services for prompt", exc)
            services_text = "The service menu is unavailable right now. Tell the customer the owner will reply manually."
        # Claudia's approval alone confirms a booking; the bot never asks for a deposit.
        deposit_policy = (
            "Claudia approves or rejects every booking request in her app, and the customer receives an "
            "update message. Do not ask the customer to pay a deposit or send a receipt."
        )
        language_name = "Bahasa Melayu" if getattr(self, "_active_language", "EN") == "MS" else "English"
        dev_rules = self.config.get("dev_rules") or DEFAULT_DEV_RULES
        # Plain replace, not str.format: edited rules may contain stray braces.
        for key, value in {
            "{language_name}": language_name,
            "{faq_context}": faq_context,
            "{services}": services_text,
            "{social_links}": str(self.config.get("social_links") or "None configured."),
            "{my_bookings}": my_bookings_text,
            "{current_time}": current_time_str,
            "{timezone}": tz_name,
            "{deposit_policy}": deposit_policy,
            "{NAME_QUESTION}": NAME_QUESTION,
            "{NAME_QUESTION_MS}": NAME_QUESTION_MS,
            "{ALLERGY_QUESTION}": ALLERGY_QUESTION,
            "{ALLERGY_QUESTION_MS}": ALLERGY_QUESTION_MS,
        }.items():
            dev_rules = dev_rules.replace(key, value)
        return f"""
{system_prompt}

{dev_rules}
""".strip()

    @staticmethod
    def _with_label(reply: str) -> str:
        """FR-AI-03: exactly one "AI Assistant:" prefix on every non-empty bot reply."""
        if not reply or not reply.strip():
            return reply
        text = _OLD_FOOTER_RE.sub("", reply.strip())
        text = _LABEL_RE.sub("", text, count=1).strip()
        return f"{AI_LABEL}{text}"

    def process_message(
        self,
        session_id: str,
        incoming_text: str,
        channel: str = "WHATSAPP",
        customer_phone: Optional[str] = None,
        customer_jid: Optional[str] = None,
    ) -> str:
        """Every reply leaves through here so it carries the AI label (FR-AI-03)."""
        who = customer_phone or session_id
        record_event("message_in", f"Message from {who} ({channel.lower()})", incoming_text, session=session_id)
        started = time.perf_counter()
        reply = self._process_message(session_id, incoming_text, channel, customer_phone, customer_jid)
        labelled = self._with_label(reply)
        ms = int((time.perf_counter() - started) * 1000)
        if labelled:
            self.last_debug["final_reply"] = labelled
            if reply.strip() not in CONVERSATION_END_MESSAGES:
                # The no-reply timer (CHAT_IDLE_END_MINUTES) counts from here; an ended chat stays ended.
                self.session_service.update_context(session_id, {"last_activity_at": datetime.utcnow().isoformat()})
            note =self.last_debug.get("error") or self.last_debug.get("live_chat")
            record_event("message_out", f"Reply to {who}" + (f" — {note}" if note else ""), labelled,
                         level="warn" if note else "info", session=session_id, ms=ms)
        else:
            why = self.last_debug.get("security_rejection") or (
                "bot is switched off" if self.last_debug.get("whatsapp_bot_enabled") is False else "nothing to say")
            record_event("message_out", f"No reply sent ({why})", "", session=session_id, ms=ms)
        return labelled

    def _process_message(
        self,
        session_id: str,
        incoming_text: str,
        channel: str = "WHATSAPP",
        customer_phone: Optional[str] = None,
        customer_jid: Optional[str] = None,
    ) -> str:
        """
        Process user message using Gemini with Automatic Function Calling (AFC):
        1. Intercepts raw message and extracts sensitive PII into local vault.
        2. Masks text ([CUSTOMER_NAME], [PHONE_NUMBER], [ALLERGY_NOTE]) before Gemini sees it.
        3. Persists only masked turns into Supabase chat_sessions.
        4. Injects real credentials from the vault when writing to the PostgreSQL bookings table.
        5. Re-hydrates response template with real customer details for delivery.
        """
        self.config = load_config(self.db)
        if not bool(self.config.get("whatsapp_bot_enabled", True)):
            self.last_debug["whatsapp_bot_enabled"] = False
            return ""

        # Security Guard: Avoid processing or replying to group chats or broadcast channels
        if customer_jid and any(grp in customer_jid.lower() for grp in ("@g.us", "@broadcast", "@newsletter")):
            self.last_debug["security_rejection"] = "group_chat_blocked"
            return ""
        if session_id and any(grp in session_id.lower() for grp in ("@g.us", "@broadcast", "@newsletter")):
            self.last_debug["security_rejection"] = "group_chat_blocked"
            return ""
        booking_svc = self.booking_service
        booking_tool_result: Optional[Dict[str, Any]] = None
        debug_trace: List[Dict[str, Any]] = []
        custom_command_instruction: Optional[str] = None
        self.last_debug = {
            "incoming_text": incoming_text,
            "masked_text": None,
            "tool_calls": debug_trace,
            "database_payload": None,
            "booking_result": None,
        }

        session = self.session_service.get_or_create_session(session_id, channel=channel)
        if customer_phone or customer_jid:
            initial_pii = {}
            if customer_phone:
                initial_pii["customer_phone"] = customer_phone
            if customer_jid:
                initial_pii["customer_jid"] = customer_jid
            self.session_service.update_vault(session_id, initial_pii)
        context = session.context_data or {}
        language = self.session_service.get_language(session_id)
        self._active_language = language or "EN"

        # ── System Command: End Conversation ──
        # Whenever /end is mentioned anywhere (e.g. "Nevermind /end", "okay thank you /end", "/end")
        is_end_cmd = bool(
            re.search(r'(?i)/(?:end|reset|clear)(?:\b|$|\W)', incoming_text)
            or incoming_text.strip().lower() in ["/end", "end", "/reset", "/clear", "-bot /end", "-bot end"]
        )
        # "9" ends the chat only when the bot's last menu offered 9️⃣, so "9" as a time (9 AM) still works.
        if not is_end_cmd and incoming_text.strip().lower().removeprefix("-bot").strip() in ("9", "9️⃣"):
            last = self.session_service.get_history(session_id, max_turns=1)
            is_end_cmd = bool(last) and last[-1]["role"] == "model" and END_OPTION_EMOJI in last[-1]["content"]
        if is_end_cmd:
            # Pause, don't delete: Claudia can still read the conversation; the next message starts afresh.
            goodbye = CHAT_ENDED_MESSAGE["MS" if language == "MS" else "EN"]
            try:
                self.session_service.append_message(session_id, role="user", content=incoming_text.strip())
                self.session_service.append_message(session_id, role="model", content=goodbye)
            except Exception as exc:
                self.db.rollback()
                record_error("Save end-of-chat messages", exc, {"session_id": session_id})
            self.session_service.pause_session(session_id)
            self.last_debug["conversation"] = "ended"
            return goodbye

        # Returning customers skip the language menu: pick the language from their message and carry on.
        if language is None and self._known_customer(customer_phone, customer_jid):
            language = "MS" if looks_malay(incoming_text) else "EN"
            self.session_service.set_language(session_id, language)
            self._active_language = language
            self.last_debug["language"] = f"auto:{language}"
            greeted = incoming_text.strip().lower().removeprefix("-bot").strip(" !.,?") in GREETINGS
            if greeted and context.get("live_chat_active") is not True:
                menu = MAIN_MENU_TEXT[language]
                self.session_service.append_message(session_id, role="model", content=menu)
                return menu

        # Every new conversation starts with a language-selection menu.
        if language is None:
            normalized_selection = incoming_text.strip().lower()
            chosen = None
            if normalized_selection in ("1", "english", "en"):
                chosen = "EN"
            elif normalized_selection in ("2", "bahasa melayu", "bahasa", "melayu", "bm", "ms"):
                chosen = "MS"
            if chosen:
                confirmation = MAIN_MENU_TEXT[chosen]
            if chosen is None:
                # Keep the customer's first question so it is answered after the choice.
                if not context.get("pending_first_message") and not normalized_selection.isdigit():
                    self.session_service.update_context(
                        session_id, {"pending_first_message": incoming_text.strip()}
                    )
                return (
                    "👋 Hi! Welcome to by.cashlyn!\n\n"
                    "Please select your language:\n"
                    "1️⃣ English\n"
                    "2️⃣ Bahasa Melayu\n\n"
                    "Tip: type /help for commands."
                )
            self.session_service.set_language(session_id, chosen)
            self._active_language = chosen
            language = chosen
            pending_first = context.get("pending_first_message")
            pending_clean = (
                pending_first.strip().lower().removeprefix("-bot").strip(" !.,?")
                if pending_first
                else ""
            )
            if not pending_first or pending_clean in GREETINGS:
                self.session_service.update_context(session_id, {"pending_first_message": None})
                self.session_service.append_message(session_id, role="model", content=confirmation)
                return confirmation
            self.session_service.update_context(session_id, {"pending_first_message": None})
            incoming_text = pending_first

        # Once live chat is active, all customer text is ignored until an admin closes it.
        if context.get("live_chat_active") is True:
            self.last_debug["live_chat"] = "active"
            # Claudia is chatting here: stay silent. The customer already has their queue number
            # and can ask for it again with /livechat.
            asked = incoming_text.strip().lower().removeprefix("-bot").strip() == "/livechat"
            queue_status = self.session_service.get_queue_status(session_id) if asked else None
            if queue_status:
                if language == "MS":
                    return (
                        f"Nombor giliran anda ialah {queue_status['queue_number']}. "
                        "Sila tunggu giliran anda. "
                        f"Nombor semasa: {queue_status['current_number']}"
                    )
                return (
                    f"Your turn number is {queue_status['queue_number']}. "
                    "Please wait for your turn. "
                    f"Current number: {queue_status['current_number']}"
                )
            return ""

        # Apply the bot queue to all AI conversations. Only the current bot
        # ticket holder is allowed to continue to Gemini; all other sessions wait.
        # Only the owner preview (dashboard, no phone) skips it; test customers queue like real ones.
        use_queue = not (channel == "ADMIN_DASHBOARD" and not customer_phone)
        if use_queue:
            bot_queue_status = self.session_service.assign_bot_queue_ticket(session_id)
            bot_queue_context = self.session_service.get_or_create_session(session_id).context_data or {}
        if use_queue and bot_queue_context.get("bot_queue_active") is not True:
            self.last_debug["bot_queue"] = bot_queue_status
            if language == "MS":
                return (
                    f"Nombor giliran anda ialah {bot_queue_status['queue_number']}. "
                    "Sila tunggu giliran anda untuk menggunakan bot. "
                    f"Nombor semasa: {bot_queue_status['current_number']}"
                )
            return (
                f"Your turn number is {bot_queue_status['queue_number']}. "
                "Please wait for your turn to use the bot. "
                f"Current number: {bot_queue_status['current_number']}"
            )

        # ── 0. Handle System Commands (e.g. /help, /livechat) ──
        normalized_cmd = incoming_text.strip().lower()

        # /help numbers the custom commands; only the very next message may pick one by number,
        # otherwise a menu reply such as "1" would run a custom command.
        help_shown = bool(context.get("help_shown"))
        is_help = normalized_cmd in ["/help", "-bot /help"]
        if help_shown or is_help:
            self.session_service.update_context(session_id, {"help_shown": is_help})
        if is_help:
            custom_commands = self.config.get("custom_commands") or []
            lines = [
                "Available commands:",
                "/help - Show available commands",
                "/livechat - Request a real team member",
                "/end - End and clear this conversation",
            ]
            for index, command in enumerate(custom_commands, start=1):
                command_name = str(command.get("command", "")).strip()
                description = str(command.get("description", "")).strip()
                if command_name:
                    display_name = command_name.lstrip("/").strip()
                    lines.append(
                        f"{index}. {display_name}{' - ' + description if description else ''}"
                    )
            return "\n".join(lines)

        if normalized_cmd in ["/livechat", "-bot /livechat"]:
            self.session_service.release_bot_queue(session_id)
            queue_status = self.session_service.assign_queue_ticket(session_id)
            self.session_service.update_context(
                session_id,
                {"live_chat_requested_at": datetime.now(self.tz).isoformat(), "live_chat_reason": "customer_requested"},
            )
            self.last_debug["live_chat"] = "requested"
            if language == "MS":
                return (
                    "Permintaan sembang langsung telah diterima. "
                    f"Nombor giliran anda ialah {queue_status['queue_number']}. "
                    "Sila tunggu giliran anda. "
                    f"Nombor semasa: {queue_status['current_number']}"
                )
            return (
                "Your live chat request has been received. "
                f"Your turn number is {queue_status['queue_number']}. "
                "Please wait for your turn. "
                f"Current number: {queue_status['current_number']}"
            )

        normalized_custom_cmd = normalized_cmd
        if normalized_custom_cmd.startswith("-bot "):
            normalized_custom_cmd = normalized_custom_cmd[5:].strip()
        custom_commands = self.config.get("custom_commands") or []
        selected_command = None
        if help_shown and normalized_custom_cmd.isdigit():
            command_index = int(normalized_custom_cmd) - 1
            if 0 <= command_index < len(custom_commands):
                selected_command = custom_commands[command_index]
        for command in custom_commands:
            command_name = str(command.get("command", "")).strip().lower()
            if selected_command is None and command_name and normalized_custom_cmd == command_name:
                selected_command = command
            if selected_command is command:
                instruction = str(command.get("response", "")).strip()
                if instruction:
                    self.last_debug["custom_command"] = command_name
                    custom_command_instruction = instruction
                    break

        # "View services & prices" (main menu 1, or asked in words): the numbered service list, built here
        # from the database so it is exact and needs no AI call. Its numbers match {services} in the rules,
        # so Gemini reads the customer's next number as the same service.
        menu_choice = normalized_custom_cmd.strip()
        wants_services = menu_choice in SERVICE_MENU_REQUESTS
        if not wants_services and menu_choice in ("1", "1️⃣") and custom_command_instruction is None:
            last = self.session_service.get_history(session_id, max_turns=1)
            wants_services = bool(last) and last[-1]["role"] == "model" and any(
                label in last[-1]["content"] for label in MAIN_MENU_SERVICES_LABELS
            )
        if wants_services:
            try:
                services = booking_svc.list_services(active_only=True)
            except Exception as exc:
                self.db.rollback()
                record_error("Service menu", exc, {"session_id": session_id})
                services = None
            if services is not None:
                reply = service_menu_text(services, language or "EN", self.config.get("social_links") or "")
                self.last_debug["service_menu"] = True
                self.session_service.append_message(session_id, role="user", content=incoming_text.strip())
                self.session_service.append_message(session_id, role="model", content=reply)
                return reply

        try:
            usage_limiter.check(customer_phone or session_id)
        except AIBusy as exc:
            self.last_debug["error"] = str(exc)
            record_event("ai", "AI busy: too many messages this minute, customer asked to send again",
                         str(exc), level="warn", session=session_id)
            return BUSY_MESSAGE.get(self._active_language, BUSY_MESSAGE["EN"])
        except AILimitExceeded as exc:
            self.last_debug["error"] = str(exc)
            record_event("ai", "Daily AI limit reached: chat handed to the owner", str(exc),
                         level="warn", session=session_id)
            self.last_debug["live_chat"] = "requested"
            return request_live_chat_handoff(
                self.db,
                session_id,
                reason="ai_usage_limit",
                customer_phone=customer_phone,
                customer_jid=customer_jid,
                holding=True,
            )

        # ── 1. Retrieve & Seed Local Vault ─────────────────────────────
        vault = self.session_service.get_vault(session_id)
        # Clean up any past false-positive data
        if vault.get("customer_name") in ["My Phone", "Phone", "Phone Number"]:
            vault.pop("customer_name", None)
        if vault.get("customer_phone") and PIIScrubberService._is_raw_lid(vault["customer_phone"]):
            vault.pop("customer_phone", None)

        if customer_phone and not vault.get("customer_phone"):
            if not PIIScrubberService._is_raw_lid(customer_phone):
                vault["customer_phone"] = customer_phone

        # Returning customers: reuse the name and number saved for this chat instead of asking again.
        known = self._known_customer(customer_phone, customer_jid)
        if known:
            saved = {"customer_phone": known.whatsapp_phone}
            if known.name and not vault.get("customer_name"):
                saved["customer_name"] = known.name
            vault = self.session_service.update_vault(session_id, {**vault, **saved})
            self.session_service.update_context(session_id, {
                "booking_name_given": bool(vault.get("customer_name")) or bool(context.get("booking_name_given")),
                "booking_phone_given": True,
            })

        # Check if the previous assistant message asked for the user's name
        history = self.session_service.get_history(session_id, max_turns=2)
        is_expecting_name = False
        if history and history[-1]["role"] == "model":
            last_text = history[-1].get("content", "").lower()
            # Any way Gemini words the name question; missing one means the answer is not masked
            # and the booking is refused as "no name", so the customer gets asked twice.
            name_prompts = [
                "your name", "full name", "what is your name", "under what name", "who should i book for",
                # Only phrases that clearly ask for a person's name: after a match, a reply like
                # "Classic Manicure" would be stored as the name.
                "who is this booking for", "name of the person",
                "nama anda", "nama penuh", "untuk siapa",
            ]
            if any(p in last_text for p in name_prompts):
                is_expecting_name = True

        # The booking's allergy question was just asked: this reply is the answer (kept from Gemini).
        allergy_answer = None  # None = not an answer; "" = no allergies; else the customer's words
        if history and history[-1]["role"] == "model" and any(
            marker in history[-1].get("content", "").lower() for marker in ALLERGY_QUESTION_MARKERS
        ):
            reply_clean = incoming_text.strip().lower().strip(" .!")
            if reply_clean in NO_ALLERGY_REPLIES:
                allergy_answer = ""
            elif reply_clean and not reply_clean.replace("️⃣", "").isdigit():
                allergy_answer = incoming_text.strip()[:200]

        # ── 2. Scrub Inbound Text ──────────────────────────────────────
        if allergy_answer is not None:
            # The whole reply is the allergy note (never read as a name): Gemini only sees the token.
            vault = {k: v for k, v in vault.items() if k != "allergies"}
            if allergy_answer:
                vault["allergies"] = allergy_answer
            masked_text = "[ALLERGY_NOTE]" if allergy_answer else "1 (no allergies)"
            # Replaced, not merged, so a "none" answer drops an earlier note.
            self.session_service.update_context(session_id, {"pii_vault": dict(vault), "booking_allergy_given": True})
            self.last_debug["allergy_answer"] = "given" if allergy_answer else "none"
        else:
            masked_text, updated_vault = PIIScrubberService.scrub_inbound_message(
                incoming_text,
                existing_vault=vault,
                is_expecting_name=is_expecting_name
            )
            # Update persistent vault in database
            vault = self.session_service.update_vault(session_id, updated_vault)
        self.last_debug["masked_text"] = masked_text
        # Every booking needs a name and phone number typed by the customer for that booking.
        given = {}
        if "[CUSTOMER_NAME]" in masked_text:
            given["booking_name_given"] = True
        if "[PHONE_NUMBER]" in masked_text:
            given["booking_phone_given"] = True
        if given:
            self.session_service.update_context(session_id, given)

        # ── 3. Define Tools with Vault De-tokenization ───────────────────
        escalation: Dict[str, Any] = {}
        change_request: Dict[str, Any] = {}  # cancel/reschedule sent to Claudia -> fixed "wait for her" reply
        abandoned ={"value": False}  # set when the request timed out; late tool calls must not write
        tz = self.tz
        late_call = {"status": "failed", "error": "This request already timed out."}

        def _trace(tool: str, arguments: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
            debug_trace.append({"tool": tool, "arguments": arguments, "result": result})
            problem = result.get("error") or (result.get("status") == "failed" and result.get("message"))
            record_event(
                "ai", f"AI {TOOL_LABELS.get(tool, 'used ' + tool)}" + (" — failed" if problem else ""),
                f"asked: {json.dumps(arguments, default=str)}\ngot: {json.dumps(result, default=str)}",
                level="warn" if problem else "info", session=session_id,
            )
            return result

        def _owned_bookings():
            """BR-08: only bookings made from this WhatsApp number."""
            phone_to_match = customer_phone or (
                vault.get("customer_phone") if channel != "WHATSAPP" else None
            )
            # Bookings made in this same chat count too: WhatsApp may hide the number (LID chats).
            owned = [Customer.whatsapp_phone == phone_to_match] if phone_to_match else []
            if customer_jid:
                owned.append(Booking.customer_jid == customer_jid)
            if not owned:
                return None
            return (
                self.db.query(Booking)
                .outerjoin(Customer, Booking.customer_id == Customer.customer_id)
                .filter(or_(*owned))
            )

        def _find_owned(booking_id: str):
            query = _owned_bookings()
            if query is None:
                return None
            try:
                normalized = booking_svc.normalize_booking_id(booking_id)
            except ValueError:
                return None
            return query.filter(Booking.appointment_id == normalized).first()

        name_tokens: Dict[str, str] = {}  # "[BOOKED_FOR_n]" -> real name, swapped back into the reply

        def _name_token(name: Optional[str]) -> str:
            if not name:
                return "name not recorded"
            for token, real in name_tokens.items():
                if real == name:
                    return token
            token = f"[BOOKED_FOR_{len(name_tokens) + 1}]"
            name_tokens[token] = name
            return token

        def _booking_summary(booking) -> Dict[str, Any]:
            # No real customer name, phone or notes: this goes to Gemini (BR-10); names become tokens.
            local_start = booking_svc._to_local_dt(booking.start_at)
            local_end = booking_svc._to_local_dt(booking.end_at)
            return {
                "booking_id": str(booking.appointment_id),
                "booked_for": _name_token(booking.booked_for),
                "service": booking.service.name if booking.service else None,
                "date": str(local_start.date()),
                "start_time": local_start.strftime("%H:%M"),
                "end_time": local_end.strftime("%H:%M"),
                "status": booking.status.value,
            }

        def _lead_ok(day, hhmm: str) -> bool:
            """BR-01: a slot must start at least 3 hours from now."""
            start = tz.localize(datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time()))
            return (start - datetime.now(tz)).total_seconds() >= MIN_CHANGE_NOTICE_HOURS * 3600

        def _open_slots(day, service_id, exclude_booking_id=None) -> List[str]:
            return [
                s for s in booking_svc.get_available_slots(day, service_id, exclude_booking_id)
                if _lead_ok(day, s)
            ]

        def _alternatives(target_date, service_id, preferred_time=None, exclude_booking_id=None,
                          skip: Optional[str] = None) -> Dict[str, Any]:
            """FR-01 E1-E3 / FR-03 E1: every open slot on the same day, else on the nearest date that has any."""
            start_day = max(target_date, datetime.now(tz).date())
            for offset in range(0, 8):
                day = start_day + timedelta(days=offset)
                slots = [
                    s for s in _open_slots(day, service_id, exclude_booking_id)
                    if not (day == target_date and s == skip)
                ]
                if not slots:
                    continue
                # All of the day's slots in time order, so the customer sees the whole day.
                return {"date": str(day), "same_day": day == target_date, "slots": slots}
            return {"date": None, "same_day": False, "slots": []}

        def _social_links():
            return self.config.get("social_links") or None

        def get_services() -> Dict[str, Any]:
            """List the active service menu grouped by service type, with service_id, RM price and duration_max (minutes), plus the salon's TikTok/social link."""
            try:
                services = booking_svc.list_services(active_only=True)
            except Exception as exc:
                self.db.rollback()
                record_error("get_services", exc, {"session_id": session_id})
                escalation.setdefault("reason", "database_unreachable")
                return _trace("get_services", {}, {
                    "error": "The service menu is unavailable right now. Tell the customer the owner will reply manually.",
                })
            menu: Dict[str, List[Dict[str, Any]]] = {}
            for service in services:
                menu.setdefault(service.service_type or "Other", []).append({
                    "service_id": str(service.service_id),
                    "name": service.name,
                    "price_rm": float(service.price_rm),
                    "duration_max": service.duration_max,
                })
            result: Dict[str, Any] = {"services_by_type": menu, "social_links": _social_links()}
            if not services:
                result["message"] = (
                    "Our service menu is currently being updated. Please check back "
                    "shortly or wait for the owner to reply."
                )
            return _trace("get_services", {}, result)

        def get_business_info() -> Dict[str, Any]:
            """Read weekly operating hours, the daily booking limit and social links."""
            try:
                schedules = (
                    self.db.query(BusinessSchedule)
                    .filter(BusinessSchedule.is_active == True)
                    .order_by(BusinessSchedule.day_of_week)
                    .all()
                )
            except Exception as exc:
                self.db.rollback()
                record_error("get_business_info", exc, {"session_id": session_id})
                escalation.setdefault("reason", "database_unreachable")
                return _trace("get_business_info", {}, {
                    "error": "Business information is unavailable right now. Tell the customer the owner will reply manually.",
                })
            day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
            return _trace("get_business_info", {}, {
                "business_hours": [
                    {
                        "day": day_names[schedule.day_of_week],
                        "start": max(schedule.start_time, OPENING_TIME).strftime("%H:%M"),
                        "end": min(schedule.end_time, CLOSING_TIME).strftime("%H:%M"),
                    }
                    for schedule in schedules
                ],
                "max_bookings_per_day": MAX_BOOKINGS_PER_DAY,
                "social_links": _social_links(),
            })

        def get_public_designs(service_id: Optional[str] = None) -> Dict[str, Any]:
            """List public nail designs (is_public = true), optionally filtered by service_id, plus the salon's TikTok/social link."""
            args = {"service_id": service_id}
            try:
                query = self.db.query(Design).filter(Design.is_public == True)
                if service_id:
                    query = query.filter(Design.service_id == booking_svc._to_uuid(service_id))
                designs = query.all()
                return _trace("get_public_designs", args, {
                    "designs": [
                        {
                            "design_id": str(d.design_id),
                            "service_id": str(d.service_id),
                            "service_name": d.service.name if d.service else None,
                            "gel_polish_used": d.gel_polish_used,
                            "colour_code": d.colour_code,
                            "add_on": d.add_on,
                            "image_url": d.image_url,
                        }
                        for d in designs
                    ],
                    "social_links": _social_links(),
                })
            except Exception as e:
                self.db.rollback()
                return _trace("get_public_designs", args, {"error": str(e)})

        def check_slot_availability(date_str: str, service_id: str) -> Dict[str, Any]:
            """Check open booking slots (at least 3 hours ahead) for a service on a date (YYYY-MM-DD). service_id comes from the Active services list."""
            args = {"date_str": date_str, "service_id": service_id}
            try:
                target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                if target_date < datetime.now(tz).date():
                    return _trace("check_slot_availability", args, {
                        "available": False,
                        "past_date": True,
                        "message": "That date has passed. Ask the customer for a future date.",
                        "alternative_slots": _alternatives(datetime.now(tz).date(), service_id),
                    })
                slots = _open_slots(target_date, service_id)
                if not slots:
                    return _trace("check_slot_availability", args, {
                        "available": False,
                        "fully_booked": True,
                        "date": date_str,
                        "message": f"Sorry, {date_str} is fully booked.",
                        "alternative_slots": _alternatives(target_date, service_id),
                    })
                return _trace("check_slot_availability", args, {
                    "available": True,
                    "date": date_str,
                    "available_slots": slots,
                })
            except Exception as e:
                self.db.rollback()
                return _trace("check_slot_availability", args, {"error": str(e)})

        def find_alternative_slots(date_str: str, preferred_time: str, service_id: str) -> Dict[str, Any]:
            """List every open slot on that date (preferred_time HH:MM is the time the customer wanted), or on the nearest date with free slots."""
            args = {"date_str": date_str, "preferred_time": preferred_time, "service_id": service_id}
            try:
                target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                pref_time = datetime.strptime(preferred_time, "%H:%M").time()
                return _trace("find_alternative_slots", args, {
                    "alternative_slots": _alternatives(target_date, service_id, pref_time),
                })
            except Exception as e:
                self.db.rollback()
                return _trace("find_alternative_slots", args, {"error": str(e)})

        def create_booking_request(
            customer_name: str,
            customer_phone_num: str,
            date_str: str,
            time_str: str,
            service_id: str,
            ai_verdict: str,
            ai_reason: str,
            notes: str = "",
        ) -> Dict[str, Any]:
            """Submit a PENDING booking request (never confirmed: the owner approves it in the app, then the RM15 deposit is paid).
            ai_verdict is your advisory verdict, "APPROVE" or "REJECT", with a short ai_reason."""
            nonlocal booking_tool_result
            args = {"date_str": date_str, "time_str": time_str, "service_id": service_id, "ai_verdict": ai_verdict}
            if abandoned["value"]:
                return late_call
            target_date = None
            start_time = None
            try:
                # The customer must type their name and phone number for every booking request.
                ctx_now = self.session_service.get_or_create_session(session_id).context_data or {}
                if not ctx_now.get("booking_name_given"):
                    return _trace("create_booking_request", args, {
                        "status": "failed",
                        "need_name": True,
                        "error": f"No name has been typed for this booking yet. Ask exactly: '{NAME_QUESTION}' and wait for the reply.",
                    })
                if not ctx_now.get("booking_phone_given"):
                    return _trace("create_booking_request", args, {
                        "status": "failed",
                        "need_phone": True,
                        "error": "The customer has not given a contact phone number for this booking. Ask: 'May I have your contact phone number?' and wait for the reply.",
                    })
                if not ctx_now.get("booking_allergy_given"):
                    question = ALLERGY_QUESTION_MS if self._active_language == "MS" else ALLERGY_QUESTION
                    return _trace("create_booking_request", args, {
                        "status": "failed",
                        "need_allergy": True,
                        "error": f"The allergy question has not been answered for this booking. Ask exactly: '{question}' and wait for the reply, then show the summary.",
                    })

                # ── De-tokenize & Validate Real Customer Name ──
                # A literal name from Gemini wins over the vault: it is who this booking is for
                # (e.g. "for my daughter Siti" after "my name is Aina"); tokens fall back to the vault.
                name_placeholders = ["[CUSTOMER_NAME]", "[CUSTOMER NAME]", "[NAME]", "Customer", ""]
                typed_name = (customer_name or "").strip()
                real_name = (typed_name if typed_name not in name_placeholders and not typed_name.startswith("[")
                             else vault.get("customer_name"))
                if not real_name or real_name.strip() in name_placeholders:
                    return {
                        "status": "failed",
                        "need_name": True,
                        "error": f"No name has been typed for this booking yet. Ask exactly: '{NAME_QUESTION}' and wait for the reply.",
                    }

                # ── De-tokenize & Validate Real Customer Phone ──
                # Bookings belong to the sender's WhatsApp number so "view my booking" lists all of them;
                # the typed number is only used when there is no real WhatsApp number (dashboard, LID).
                sender_phone = customer_phone if customer_phone and not PIIScrubberService._is_raw_lid(customer_phone) else None
                real_phone = sender_phone or vault.get("customer_phone") or customer_phone_num
                if (
                    not real_phone
                    or real_phone.strip() in ["[PHONE_NUMBER]", "[PHONE NUMBER]", "Unknown", ""]
                    or PIIScrubberService._is_raw_lid(real_phone)
                ):
                    return {
                        "status": "failed",
                        "need_phone": True,
                        "error": "Missing or unverified customer phone number. You MUST ask the customer: 'Could you please provide your contact phone number to confirm the booking? Please type it like 0123456789 (digits only, no spaces or dashes).' before creating the booking.",
                    }

                now_local = datetime.now(tz)
                if self.config.get("night_booking_cutoff", True) and now_local.hour >= 21:
                    return _trace("create_booking_request", args, {
                        "status": "failed",
                        "after_hours": True,
                        "error": "Booking requests are closed after 9:00 PM and resume at 8:00 AM.",
                    })

                target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                start_time = datetime.strptime(time_str, "%H:%M").time()
                if not _lead_ok(target_date, time_str):
                    # FR-01 E3: re-list slots at least 3h ahead, or the next available date.
                    return _trace("create_booking_request", args, {
                        "status": "failed",
                        "lead_time_violation": True,
                        "error": "Bookings must be made at least 3 hours prior to the slot start time.",
                        "alternative_slots": _alternatives(target_date, service_id, start_time),
                    })

                def _allergy_note(booked_for: str, phone: str) -> Optional[str]:
                    """The answer to this booking's allergy question, for customer_profiles.allergy_alert;
                    tagged with who it is for when the booking is for someone other than the account holder."""
                    note = (vault.get("allergies") or "").strip()
                    if not note:
                        return None
                    holder = self.db.query(Customer).filter(Customer.whatsapp_phone == phone).first()
                    if holder and holder.name and holder.name.strip().lower() != booked_for.lower():
                        return f"{note} (for {booked_for})"
                    return note

                payload = BookingCreate(
                    service_id=booking_svc._to_uuid(service_id),
                    customer_name=real_name.strip(),
                    customer_phone=real_phone.strip(),
                    booking_date=target_date,
                    start_time=start_time,
                )
                self.last_debug["database_payload"] = {
                    "service_id": str(payload.service_id),
                    "booking_date": str(payload.booking_date),
                    "start_time": payload.start_time.strftime("%H:%M"),
                }
                session = self.session_service.get_or_create_session(session_id)
                previous_booking_id = (session.context_data or {}).get("last_booking_id")
                # AI-created requests are always pending (BR-04).
                booking = booking_svc.create_booking(
                    payload,
                    status=BookingStatus.PENDING,
                    replace_booking_id=previous_booking_id,
                    allergy_note=_allergy_note(real_name.strip(), real_phone.strip()),
                    customer_jid=customer_jid,
                )
                verdict_text = (ai_verdict or "").strip().upper()
                if verdict_text in ("APPROVE", "REJECT"):
                    verdict = AIVerdict(verdict_text)
                    reason = (ai_reason or "").strip() or "No reason given by the AI."
                else:
                    verdict = AIVerdict.APPROVE
                    reason = "AI verdict was invalid; backend rule check (BR-01 to BR-03) passed."
                booking_svc.set_ai_review(booking.appointment_id, verdict, reason)
                booking_id_str = str(booking.appointment_id)
                # A standby request the customer just swapped for another time: drop it, any day/service.
                old_standby = ctx_now.get("standby_booking_id")
                if old_standby and old_standby == previous_booking_id and old_standby != booking_id_str:
                    try:
                        replaced = booking_svc.get_booking_by_id(old_standby)
                        if replaced and replaced.status == BookingStatus.PENDING:
                            replaced.status = BookingStatus.CANCELLED
                            replaced.cancel_reason = "Customer chose another slot."
                            self.db.commit()
                    except Exception as exc:
                        self.db.rollback()
                        record_error("Replace standby request", exc, {"session_id": session_id})
                # Someone asked for this time first: this request waits behind theirs (a backup).
                earlier = booking_svc.earlier_requests(booking)
                known_ids = list(ctx_now.get("booking_ids") or [])
                self.session_service.update_context(
                    session_id,
                    {
                        "last_booking_id": booking_id_str,
                        "pending_booking_id": booking_id_str,
                        "standby_booking_id": booking_id_str if earlier else None,
                        # Saved to the profile; the next booking asks the allergy question again.
                        "booking_allergy_given": False,
                        "pii_vault": {k: v for k, v in self.session_service.get_vault(session_id).items()
                                      if k != "allergies"},
                        # Lets the approve/reject update reach this chat (send_booking_update).
                        "booking_ids": (known_ids + [booking_id_str])[-20:],
                    },
                )
                # The next booking reuses the account holder's details (this one may have been for family).
                if booking.customer and booking.customer.name:
                    self.session_service.update_vault(session_id, {"customer_name": booking.customer.name})
                local_start = booking_svc._to_local_dt(booking.start_at)
                booking_tool_result = {
                    "status": "pending_review",
                    "booking_id": booking_id_str,
                    "date": str(local_start.date()),
                    "time": local_start.strftime("%H:%M"),
                    "customer_message": BOOKING_RECEIVED_MESSAGE.get(self._active_language, BOOKING_RECEIVED_MESSAGE["EN"]),
                }
                if earlier:
                    try:
                        others = _alternatives(target_date, service_id, start_time, skip=time_str)
                        other_slots = others.get("slots", []) if others.get("same_day") else []
                    except Exception as exc:
                        self.db.rollback()
                        record_error("Standby alternatives", exc, {"session_id": session_id})
                        other_slots = []
                    booking_tool_result.update(standby=True, other_free_slots=other_slots)
                    booking_tool_result["customer_message"] = self._standby_reply(local_start.date(), other_slots)
                self.last_debug["booking_result"] = booking_tool_result
                return _trace("create_booking_request", args, booking_tool_result)
            except Exception as e:
                self.db.rollback()
                result: Dict[str, Any] = {"status": "failed", "error": str(e)}
                if isinstance(e, ValueError) and "unavailable" in str(e) and target_date and start_time:
                    # FR-01 E2: the slot was taken mid-flow; re-list what is still open.
                    result["slot_taken"] = True
                    result["error"] = f"The {time_str} slot on {date_str} was just taken."
                    try:
                        result["alternative_slots"] = _alternatives(target_date, service_id, start_time, skip=time_str)
                    except Exception:
                        self.db.rollback()
                self.last_debug["booking_result"] = result
                return _trace("create_booking_request", args, result)

        def _upcoming_bookings():
            """Upcoming Pending/Confirmed bookings of this WhatsApp number, or None if it is unverified."""
            query = _owned_bookings()
            if query is None:
                return None
            today_start, _ = booking_svc._day_bounds(datetime.now(tz).date())
            return (
                query.filter(
                    Booking.status.in_(ACTIVE_STATUSES),
                    Booking.start_at >= today_start,
                )
                .order_by(Booking.start_at.asc())
                .all()
            )

        def get_my_bookings() -> Dict[str, Any]:
            """List this customer's upcoming pending/confirmed bookings (only those made from their WhatsApp number)."""
            rows = _upcoming_bookings()
            if rows is None:
                return _trace("get_my_bookings", {}, {"bookings": [], "message": "The customer's WhatsApp number could not be verified."})
            result = {"bookings": [_booking_summary(b) for b in rows]}
            if not rows:
                result["message"] = "No upcoming bookings found. Offer to make a new booking."
            return _trace("get_my_bookings", {}, result)

        def lookup_my_bookings(booking_id: str) -> Dict[str, Any]:
            """Look up one of the customer's own bookings by its booking ID (any status)."""
            booking = _find_owned(booking_id)
            if not booking:
                return _trace("lookup_my_bookings", {"booking_id": booking_id}, {"found": False, "message": "No booking with that ID was found for this WhatsApp number."})
            return _trace("lookup_my_bookings", {"booking_id": booking_id}, {"found": True, "booking": _booking_summary(booking)})

        def get_cancellation_reason(booking_id: str) -> Dict[str, Any]:
            """Explain why one of the customer's own bookings was cancelled."""
            args = {"booking_id": booking_id}
            booking = _find_owned(booking_id)
            if not booking:
                return _trace("get_cancellation_reason", args, {"found": False, "message": "No booking with that ID was found for this WhatsApp number."})
            summary = _booking_summary(booking)
            if booking.status != BookingStatus.CANCELLED:
                return _trace("get_cancellation_reason", args, {"found": True, "cancelled": False, "booking": summary})
            reason = booking.cancel_reason or (
                "It was cancelled by the salon owner or at the customer's request. "
                "No further reason was recorded; offer to connect the customer with Claudia."
            )
            return _trace("get_cancellation_reason", args, {"found": True, "cancelled": True, "booking": summary, "reason": reason})

        def _email_change(booking, change: str, new_date=None, new_time=None) -> None:
            """Email the owner a cancel/reschedule request, once per booking, change and new time in this chat."""
            key = f"{booking.appointment_id}:{change}:{new_date or ''}:{new_time or ''}"
            ctx_now = self.session_service.get_or_create_session(session_id).context_data or {}
            emailed = list(ctx_now.get("change_requests_emailed") or [])
            if key in emailed:
                return
            try:
                if owner_email.email_change_request(
                    booking, booking_svc._to_local_dt(booking.start_at), change, new_date, new_time
                ):
                    self.session_service.update_context(session_id, {"change_requests_emailed": (emailed + [key])[-20:]})
            except Exception as exc:  # the customer's request still reaches Claudia through the chat
                record_error("Email change request", exc, {"session_id": session_id})

        def _save_request(booking, change: str, new_date=None, new_time=None) -> None:
            """Put the request on the MANIS Requests screen; the email and chat reply still go out if this fails."""
            try:
                booking_svc.record_change_request(booking, change, new_date, new_time)
            except Exception as exc:
                self.db.rollback()
                record_error("Save change request", exc, {"session_id": session_id})

        def _note_change(booking, change: str, new_date=None, new_time=None) -> None:
            """The request is with Claudia: the customer gets the fixed "wait for an update" reply."""
            change_request.update(booking=booking, change=change, new_date=new_date, new_time=new_time)

        def _too_late(booking, action: str) -> Optional[Dict[str, Any]]:
            """Inside 3 hours no change goes through chat; Claudia is handed the conversation."""
            if booking_svc.hours_until(booking) >= MIN_CHANGE_NOTICE_HOURS:
                return None
            booking_svc.notify_owner(
                booking, "change_request",
                f"Customer asked to {action} booking {booking.appointment_id} less than 3h before the appointment.",
            )
            _email_change(booking, action)
            _note_change(booking, action)
            return {
                "status": "too_late",
                "message": "It is less than 3 hours before the appointment, so it cannot be changed in chat. Claudia has been notified.",
            }

        def cancel_booking(booking_id: str, confirmed: bool = False) -> Dict[str, Any]:
            """Cancel one of the customer's own bookings. Call with confirmed=false first to get the non-refundable deposit warning; call with confirmed=true only after the customer agrees."""
            args = {"booking_id": booking_id, "confirmed": confirmed}
            if abandoned["value"]:
                return late_call
            booking = _find_owned(booking_id)
            if not booking or booking.status not in ACTIVE_STATUSES:
                return _trace("cancel_booking", args, {"status": "failed", "message": "No active booking with that ID was found for this WhatsApp number."})
            if not confirmed:
                return _trace("cancel_booking", args, {
                    "status": "confirmation_required",
                    "booking": _booking_summary(booking),
                    "message": "Remind the customer the RM15 deposit is non-refundable and ask them to confirm the cancellation.",
                })
            too_late = _too_late(booking, "cancel")
            if too_late:
                return _trace("cancel_booking", args, too_late)
            if booking_svc.hours_until(booking) < LATE_CHANGE_HOURS:
                booking_svc.notify_owner(booking, "change_request", f"Customer asked to cancel booking {booking.appointment_id} less than 24h before the appointment.")
                _email_change(booking, "cancel")
                _save_request(booking, "cancel")
                _note_change(booking, "cancel")
                return _trace("cancel_booking", args, {"status": "needs_owner_approval"})
            try:
                cancelled = booking_svc.cancel_booking_by_id_or_prefix(
                    booking.appointment_id, reason="Cancelled by the customer in chat."
                )
                local_start = booking_svc._to_local_dt(cancelled.start_at)
                booking_svc.notify_owner(cancelled, "cancellation", f"Customer cancelled booking {cancelled.appointment_id} on {local_start.date()} {local_start.strftime('%H:%M')}.")
                return _trace("cancel_booking", args, {"status": "cancelled", "booking": _booking_summary(cancelled)})
            except Exception as e:
                self.db.rollback()
                return _trace("cancel_booking", args, {"status": "failed", "error": str(e)})

        def request_reschedule(booking_id: str, new_date_str: str, new_time_str: str) -> Dict[str, Any]:
            """Ask Claudia to move one of the customer's own bookings to a new date (YYYY-MM-DD) and time (HH:MM). The slot is checked first; Claudia makes the change herself."""
            args = {"booking_id": booking_id, "new_date_str": new_date_str, "new_time_str": new_time_str}
            if abandoned["value"]:
                return late_call
            booking = _find_owned(booking_id)
            if not booking or booking.status not in ACTIVE_STATUSES:
                return _trace("request_reschedule", args, {"status": "failed", "message": "No active booking with that ID was found for this WhatsApp number."})
            too_late = _too_late(booking, "reschedule")
            if too_late:
                return _trace("request_reschedule", args, too_late)
            try:
                new_date = datetime.strptime(new_date_str, "%Y-%m-%d").date()
                new_time = datetime.strptime(new_time_str, "%H:%M").time()
            except ValueError:
                return _trace("request_reschedule", args, {"status": "failed", "error": "Use YYYY-MM-DD and HH:MM."})
            try:
                # BR-08: the new slot must pass BR-01 to BR-03 (and the 3h lead time).
                free = _lead_ok(new_date, new_time_str) and booking_svc.check_slot_available(
                    new_date, new_time, booking.service_id, exclude_booking_id=booking.appointment_id
                )
                if not free:
                    return _trace("request_reschedule", args, {
                        "status": "slot_unavailable",
                        "alternative_slots": _alternatives(
                            new_date, booking.service_id, new_time,
                            exclude_booking_id=booking.appointment_id, skip=new_time_str,
                        ),
                    })
                old_local = booking_svc._to_local_dt(booking.start_at)
                within_24h = booking_svc.hours_until(booking) < LATE_CHANGE_HOURS
                booking_svc.notify_owner(
                    booking, "change_request",
                    f"Customer asks to move booking {booking.appointment_id} from {old_local.date()} "
                    f"{old_local.strftime('%H:%M')} to {new_date_str} {new_time_str}"
                    f"{' (less than 24h before the appointment)' if within_24h else ''}.",
                )
                _email_change(booking, "reschedule", new_date, new_time)
                _save_request(booking, "reschedule", new_date, new_time)
            except Exception as e:
                self.db.rollback()
                return _trace("request_reschedule", args, {"status": "failed", "error": str(e)})
            # FR-04: every reschedule is handled personally by the owner.
            _note_change(booking, "reschedule", new_date, new_time)
            return _trace("request_reschedule", args, {
                "status": "sent_to_owner",
                "booking": _booking_summary(booking),
                "requested_date": new_date_str,
                "requested_time": new_time_str,
                "message": "The slot is free. Claudia reviews every reschedule personally and will reply here; the booking stays as it is until she changes it.",
            })

        def request_booking_change(booking_id: str, change: str, new_date: str = "", new_time: str = "",
                                   note: str = "") -> Dict[str, Any]:
            """Send the customer's request to cancel or reschedule one of their own bookings to Claudia (she makes every change herself).
            change is "cancel" or "reschedule". A reschedule needs the new_date (YYYY-MM-DD) and new_time (HH:MM) the customer chose;
            the new slot is checked first."""
            args = {"booking_id": booking_id, "change": change, "new_date": new_date, "new_time": new_time}
            if abandoned["value"]:
                return late_call
            change = (change or "").strip().lower()
            if change not in ("cancel", "reschedule"):
                return _trace("request_booking_change", args, {"status": "failed", "error": 'change must be "cancel" or "reschedule".'})
            booking = _find_owned(booking_id)
            if not booking or booking.status not in ACTIVE_STATUSES:
                return _trace("request_booking_change", args, {"status": "failed", "message": "No active booking with that ID was found for this WhatsApp number."})
            try:
                wanted_date = datetime.strptime(new_date, "%Y-%m-%d").date() if new_date else None
                wanted_time = datetime.strptime(new_time, "%H:%M").time() if new_time else None
            except ValueError:
                return _trace("request_booking_change", args, {"status": "failed", "error": "Use YYYY-MM-DD and HH:MM."})
            if change == "cancel":
                wanted_date = wanted_time = None
            elif booking_svc.hours_until(booking) < MIN_CHANGE_NOTICE_HOURS:
                return _trace("request_booking_change", args, _too_late(booking, "reschedule"))
            elif not (wanted_date and wanted_time):
                return _trace("request_booking_change", args, {
                    "status": "need_new_slot",
                    "message": "Ask the customer for the new date, list the free time slots for that date, then ask them to type the time.",
                })
            else:
                try:
                    # BR-08: the new slot must pass BR-01 to BR-03 (and the 3h lead time).
                    free = _lead_ok(wanted_date, new_time) and booking_svc.check_slot_available(
                        wanted_date, wanted_time, booking.service_id, exclude_booking_id=booking.appointment_id
                    )
                    if not free:
                        return _trace("request_booking_change", args, {
                            "status": "slot_unavailable",
                            "alternative_slots": _alternatives(
                                wanted_date, booking.service_id, wanted_time,
                                exclude_booking_id=booking.appointment_id, skip=new_time,
                            ),
                        })
                except Exception as exc:
                    self.db.rollback()
                    return _trace("request_booking_change", args, {"status": "failed", "error": str(exc)})
            try:
                local_start = booking_svc._to_local_dt(booking.start_at)
                wanted = f" to {new_date} {new_time}".rstrip() if wanted_date else ""
                booking_svc.notify_owner(
                    booking, "change_request",
                    f"Customer asks to {change} booking {booking.appointment_id} on {local_start.date()} "
                    f"{local_start.strftime('%H:%M')}{wanted}.",
                )
            except Exception as exc:
                self.db.rollback()
                record_error("request_booking_change", exc, {"session_id": session_id})
            _email_change(booking, change, wanted_date, wanted_time)
            _save_request(booking, change, wanted_date, wanted_time)
            _note_change(booking, change, wanted_date, wanted_time)
            return _trace("request_booking_change", args, {
                "status": "sent_to_owner",
                "booking": _booking_summary(booking),
                "message": "Tell the customer Claudia has their request; kindly wait for an update from her. The booking stays as it is until she changes it.",
            })

        def escalate_to_owner(reason: str) -> Dict[str, Any]:
            """Hand the conversation to the salon owner: unanswerable questions, complaints, payment/deposit disputes, or when the customer asks for the owner."""
            escalation["reason"] = (reason or "escalated").strip()[:200]
            return _trace("escalate_to_owner", {"reason": reason}, {
                "status": "escalated",
                "message": "Tell the customer briefly that the owner has been notified and will reply soon.",
            })

        def recorded_reply(reason: str) -> str:
            """The AI could not answer (timeout, quota, error or empty reply): no live chat. The customer is
            told the message is recorded and the owner is emailed the message. Anything already saved this
            turn keeps its fixed message, so the customer doesn't book or ask twice."""
            if booking_tool_result and booking_tool_result.get("status") == "pending_review":
                reply = booking_tool_result.get("customer_message") or BOOKING_RECEIVED_MESSAGE["EN"]
            elif change_request:
                try:
                    reply = self._change_request_reply(change_request)
                except Exception as exc:
                    self.db.rollback()
                    record_error("Change request reply", exc, {"session_id": session_id})
                    reply = RECORDED_MESSAGE.get(self._active_language, RECORDED_MESSAGE["EN"])
            else:
                reply = RECORDED_MESSAGE.get(self._active_language, RECORDED_MESSAGE["EN"])
            self.session_service.append_message(session_id, role="model", content=reply)
            try:
                holder = (self.db.query(Customer).filter(Customer.whatsapp_phone == customer_phone).first()
                          if customer_phone else None)
                owner_email.email_ai_failure(reason, holder.name if holder else None, customer_phone, incoming_text)
            except Exception as exc:
                self.db.rollback()
                record_error("AI failure email", exc, {"session_id": session_id, "reason": reason})
            return reply

        # ── 4. Save Masked Turn into Supabase chat_sessions ─────────────
        self.session_service.append_message(session_id, role="user", content=masked_text)

        # ── 5. Build History with Masked Content Only ───────────────────
        # Only the current conversation: turns before the last "conversation ended" message stay out.
        history = since_last_end(self.session_service.get_history(session_id, max_turns=6))
        formatted_history = []
        for msg in history[:-1]:  # Exclude current incoming message (sent via send_message)
            role = "user" if msg["role"] == "user" else "model"
            formatted_history.append(
                types.Content(role=role, parts=[types.Part.from_text(text=msg["content"])])
            )

        # ── 6. Execute Gemini Chat with AFC ─────────────────────────────
        # The customer's bookings go in the prompt: history keeps only text, so without
        # this every cancel/reschedule turn spent a round re-fetching booking ids.
        try:
            upcoming = _upcoming_bookings()
            if upcoming is None:
                my_bookings_text = "The customer's WhatsApp number could not be verified."
            elif not upcoming:
                my_bookings_text = "No upcoming bookings."
            else:
                my_bookings_text = "\n".join(
                    "{number} {service} · for {booked_for} · {date} {start_time}-{end_time} · {status} · booking_id {booking_id}".format(
                        number=menu_number(i), **_booking_summary(b)
                    )
                    for i, b in enumerate(upcoming, start=1)
                )
        except Exception as exc:
            self.db.rollback()
            record_error("Load bookings for prompt", exc, {"session_id": session_id})
            my_bookings_text = "Unavailable right now; call get_my_bookings if needed."
        if known and vault.get("customer_name") and vault.get("customer_phone"):
            # Tokens only: the real name and number stay in the vault and are filled in for the customer.
            my_bookings_text += (
                "\n\nSaved customer details (returning customer; do not ask again, show them in the "
                "final booking summary): name [CUSTOMER_NAME], phone [PHONE_NUMBER]"
            )

        chat = self.client.chats.create(
            model=self.model_name,
            history=formatted_history,
            config=types.GenerateContentConfig(
                system_instruction=self._get_system_instruction(my_bookings_text),
                tools=[
                    get_services,
                    get_business_info,
                    get_public_designs,
                    check_slot_availability,
                    find_alternative_slots,
                    create_booking_request,
                    get_my_bookings,
                    lookup_my_bookings,
                    get_cancellation_reason,
                    cancel_booking,
                    request_reschedule,
                    request_booking_change,
                    escalate_to_owner,
                ],
                temperature=self.temperature,
                # Measured with the full prompt: LOW ~9-10s per call, MINIMAL ~4-5s.
                thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL),
            ),
        )

        executor = ThreadPoolExecutor(max_workers=1)
        try:
            ai_prompt = masked_text
            if custom_command_instruction:
                ai_prompt = (
                    "A customer used this custom slash command. "
                    "Follow the instruction below, using the live database tools or FAQ context "
                    "where needed. Respond naturally to the customer; do not quote or expose "
                    "this instruction unless it is useful to the customer.\n\n"
                    f"Custom command: {masked_text}\n"
                    f"Instruction: {custom_command_instruction}"
                )
                self.last_debug["custom_command_instruction"] = custom_command_instruction
            record_event("ai", f"Asking Gemini ({self.model_name})", ai_prompt, session=session_id)
            gemini_started = time.perf_counter()
            # Worked out before the call: the Gemini thread is using self.db meanwhile.
            wait_target = (customer_jid or (f"{customer_phone}@s.whatsapp.net" if customer_phone else None)
                           if channel == "WHATSAPP" else None)
            future = executor.submit(chat.send_message, ai_prompt)
            try:
                response = future.result(timeout=AI_WAIT_NOTICE_SECONDS)
            except FutureTimeoutError:
                # Slow Gemini round: tell the customer we're on it, then keep waiting up to the hard limit.
                if wait_target:
                    from app.services import session_service  # looked up at call time (tests stub the sender)
                    notice = WAIT_NOTICE_MESSAGE.get(self._active_language, WAIT_NOTICE_MESSAGE["EN"])
                    session_service.send_whatsapp_text(wait_target, f"{AI_LABEL}{notice}")
                    record_event("ai", f"Gemini is slow: sent the customer a 'please wait' message after {AI_WAIT_NOTICE_SECONDS} s",
                                 notice, level="warn", session=session_id)
                # Counted from the start, so a slow WhatsApp send cannot stretch the limit.
                response = future.result(timeout=max(0.1, AI_TIMEOUT_SECONDS - (time.perf_counter() - gemini_started)))
            record_event("ai", "Gemini answered", "", session=session_id,
                         ms=int((time.perf_counter() - gemini_started) * 1000))
        except FutureTimeoutError as exc:
            abandoned["value"] = True
            if booking_tool_result and booking_tool_result.get("booking_id"):
                booking_svc.set_ai_review(
                    booking_tool_result["booking_id"],
                    AIVerdict.AI_CHECK_SKIPPED,
                    f"Gemini request exceeded the {AI_TIMEOUT_SECONDS}-second timeout.",
                )
            self.db.rollback()
            record_error("AI response timeout", exc, {
                "session_id": session_id,
                "timeout_seconds": AI_TIMEOUT_SECONDS,
                # Which tool rounds finished before the cut-off: the usual cause is too many rounds.
                "tool_calls": [entry["tool"] for entry in debug_trace],
            })
            self.last_debug["error"] = "AI response generation timed out."
            return recorded_reply("timeout")
        except Exception as exc:
            if booking_tool_result and booking_tool_result.get("booking_id"):
                booking_svc.set_ai_review(
                    booking_tool_result["booking_id"],
                    AIVerdict.AI_CHECK_SKIPPED,
                    "Gemini request failed before a reliable response was returned.",
                )
            self.db.rollback()
            record_error("AI response generation", exc, {"session_id": session_id})
            if is_quota_error(exc):
                # Google's own quota (free tier): recorded for the owner, no live chat.
                abandoned["value"] = True
                self.last_debug["error"] = "Gemini quota reached."
                return recorded_reply("quota")
            self.last_debug["error"] = "AI response generation failed."
            return recorded_reply("error")
        finally:
            executor.shutdown(wait=False)

        raw_reply = (response.text or "").strip()
        if raw_reply in {"", "-", "—", "_", "..."}:
            if booking_tool_result and booking_tool_result.get("booking_id"):
                booking_svc.set_ai_review(
                    booking_tool_result["booking_id"],
                    AIVerdict.AI_CHECK_SKIPPED,
                    "The AI returned an empty response.",
                )
            self.last_debug["error"] = "AI returned an empty reply."
            return recorded_reply("empty")

        # AFC can occasionally produce a natural-language confirmation without
        # invoking the persistence tool. Never let that become a false booking.
        reply_lower = raw_reply.lower()
        confirmation_phrases = (
            "booking confirmed",
            "reservation confirmed",
            "appointment confirmed",
            "successfully booked",
            "your appointment is booked",
            "your appointment has been booked",
            "i've booked",
            "i have booked",
            "booked your appointment",
        )
        if booking_tool_result is None and any(
            phrase in reply_lower for phrase in confirmation_phrases
        ):
            raw_reply = (
                "I couldn't complete that booking in the database. "
                "No appointment was created. Please try again and I'll re-check the slot."
            )
        elif booking_tool_result and booking_tool_result.get("status") == "pending_review":
            # The request was saved: always send the fixed acknowledgement, nothing else.
            raw_reply = booking_tool_result.get("customer_message") or BOOKING_RECEIVED_MESSAGE["EN"]  # received, or standby
        elif change_request:
            # Cancel/reschedule is with Claudia: a fixed "wait for her update" reply, no live-chat queue.
            raw_reply = self._change_request_reply(change_request)
            self.last_debug["change_request"] = change_request["change"]

        # ── 7. Save Masked Model Turn in History ────────────────────────
        self.session_service.append_message(session_id, role="model", content=raw_reply)

        # ── 8. Re-hydrate Reply for WhatsApp Delivery ───────────────────
        final_personalized_reply = PIIScrubberService.hydrate_reply(raw_reply, vault).strip()
        for token, real_name in name_tokens.items():
            final_personalized_reply = final_personalized_reply.replace(token, real_name)
        if escalation.get("reason"):
            # FR-AI-01 E1/E4: hand over to the owner after the AI's short reply.
            handoff_reply = request_live_chat_handoff(
                self.db,
                session_id,
                reason=f"escalated: {escalation['reason']}",
                customer_phone=customer_phone,
                customer_jid=customer_jid,
            )
            final_personalized_reply = f"{final_personalized_reply}\n\n{handoff_reply}"
            self.last_debug["live_chat"] = "escalated"
        return final_personalized_reply
