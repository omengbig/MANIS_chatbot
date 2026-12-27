"""Self-check for the WhatsApp bot rules. Runs on a throwaway SQLite DB with a fake Gemini.

    .venv\\Scripts\\python.exe tests\\check_bot_rules.py

Never touches Supabase: DATABASE_URL is overridden before the app is imported.
"""
import os
import sys
import tempfile
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

TMP_DB = Path(tempfile.mkdtemp()) / "bot_rules.db"
os.environ["DATABASE_URL"] = f"sqlite:///{TMP_DB.as_posix()}"
os.environ["DEBUG"] = "false"
os.environ["GEMINI_API_KEY"] = "test-key"
# SQLite drops tz info and the app reads naive timestamps as UTC, so run the salon clock in UTC.
os.environ["DEFAULT_TIMEZONE"] = "UTC"
os.environ["WA_BRIDGE_URL"] = "http://127.0.0.1:9"  # nothing listens: outbound sends fail fast
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core import bot_config as _bot_config  # noqa: E402

_bot_config._sync_to_env = lambda *args: None  # save_config must not rewrite the real .env

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.models.booking import (  # noqa: E402
    Booking, BookingStatus, Customer, Notification, OwnerSlot, Service,
)
from app.schemas.booking import BookingCreate  # noqa: E402
from app.services import ai_agent  # noqa: E402
from app.services.booking_service import BookingService  # noqa: E402
from app.services.pii_scrubber import PIIScrubberService  # noqa: E402
from app.services.session_service import SessionService  # noqa: E402

assert engine.dialect.name == "sqlite", "refusing to run against a real database"
Base.metadata.create_all(bind=engine)

db = SessionLocal()
SID, OLD_SID = uuid.uuid4(), uuid.uuid4()
db.add(Service(service_id=SID, name="Gel Extension", duration_max=120, price_rm=60, service_type="Extensions"))
db.add(Service(service_id=OLD_SID, name="Old Promo", duration_max=120, price_rm=10, service_type="Promo", is_active=False))
# Owner slots: every day for 90 days, 2-hour slots 08:00-20:00 (the times the bot may offer).
for _offset in range(-1, 90):
    for _hour in range(8, 20, 2):
        db.add(OwnerSlot(slot_date=date.today() + timedelta(days=_offset),
                         start_time=time(_hour, 0), end_time=time(_hour + 2, 0)))
db.commit()
svc = BookingService(db)
assert svc.tz.zone == "UTC", svc.tz
future = date.today() + timedelta(days=10)


def book(phone, hhmm, d=future, status=BookingStatus.PENDING):
    return svc.create_booking(
        BookingCreate(service_id=SID, customer_name="Test", customer_phone=phone,
                      booking_date=d, start_time=datetime.strptime(hhmm, "%H:%M").time()),
        status=status,
    )


def local(dt):
    return svc._to_local_dt(dt)


def by_phone(phone):
    return db.query(Booking).join(Customer).filter(Customer.whatsapp_phone == phone)


# Only the owner's slots are offered.
slots = svc.get_available_slots(future, SID)
assert slots[0] == "08:00" and slots[-1] == "18:00", slots
# Past dates and inactive services have no slots.
assert svc.get_available_slots(datetime.now(svc.tz).date() - timedelta(days=1), SID) == []  # the bot's clock, not the PC's
assert svc.get_available_slots(future, OLD_SID) == []

# First come, first served: a pending request holds its slot; a later request for it is refused
# with the owner's nearest other slots.
b1 = book("60111111111", "08:00")
assert b1.slot_id is not None and "08:00" not in svc.get_available_slots(future, SID)
try:
    book("60122222222", "08:00")
    raise AssertionError("second request for a held slot accepted")
except ValueError as exc:
    db.rollback()
    assert "is unavailable" in str(exc) and "10:00" in str(exc), exc
assert svc.find_alternative_slots(future, time(8, 0), SID) == ["10:00", "12:00", "14:00"]

# Owner slots decide everything: no slot that day -> nothing offered; a slot shorter than the
# service is skipped; a service-specific slot is only offered for that service.
gap_day = date.today() + timedelta(days=95)  # past the seeded range
assert svc.get_available_slots(gap_day, SID) == []
SHORT_SID = uuid.uuid4()
db.add(Service(service_id=SHORT_SID, name="Quick Polish", duration_max=60, price_rm=20, service_type="Manicure"))
db.add(OwnerSlot(slot_date=gap_day, start_time=time(9, 0), end_time=time(10, 0)))  # 1h: too short for gel (2h)
db.add(OwnerSlot(slot_date=gap_day, start_time=time(13, 0), end_time=time(16, 0), service_id=SID))
db.commit()
assert svc.get_available_slots(gap_day, SID) == ["13:00"], svc.get_available_slots(gap_day, SID)
assert svc.get_available_slots(gap_day, SHORT_SID) == ["09:00"], svc.get_available_slots(gap_day, SHORT_SID)
db.get(Service, SHORT_SID).is_active = False  # later tests expect a one-service menu
db.commit()
try:
    book("60122222222", "11:00", d=gap_day)  # no owner slot at 11:00
    raise AssertionError("booking outside the owner's slots accepted")
except ValueError:
    db.rollback()
# Alternatives jump to the next date that has an open owner slot (never invented times).
far_day = gap_day + timedelta(days=20)
db.add(OwnerSlot(slot_date=far_day, start_time=time(15, 0), end_time=time(17, 0)))
db.commit()
gap_booking = book("60122222222", "13:00", d=gap_day)
assert svc.get_available_slots(gap_day, SID) == []
assert svc.find_alternative_slots(gap_day, time(13, 0), SID) == [f"{far_day} 15:00"]
gap_booking.status = BookingStatus.CANCELLED
db.commit()
assert svc.get_available_slots(gap_day, SID) == ["13:00"]  # a cancelled request releases its slot

# BR-03: a confirmed booking blocks overlapping slots.
for hhmm in ("10:00", "12:00", "14:00", "16:00"):
    book("60133333333", hhmm, status=BookingStatus.CONFIRMED)
try:
    book("60122222222", "11:00")
    raise AssertionError("overlap with a confirmed booking accepted")
except ValueError:
    db.rollback()
# The pending 08:00 request and the 4 confirmed bookings all hold their slots...
assert svc.get_available_slots(future, SID) == ["18:00"], svc.get_available_slots(future, SID)
# ...and taking the last owner slot fills the day (no separate daily cap).
book("60133333333", "18:00", status=BookingStatus.CONFIRMED)
assert svc.get_available_slots(future, SID) == [], "day should be full once every owner slot is taken"

# FR-11: customer + profile auto-created; allergy stored on the profile (appointments have no notes column).
b_allergy = svc.create_booking(
    BookingCreate(service_id=SID, customer_name="Aisyah", customer_phone="60144444444",
                  booking_date=future + timedelta(days=1), start_time=time(8, 0)),
    status=BookingStatus.PENDING, allergy_note="latex",
)
cust = db.query(Customer).filter_by(whatsapp_phone="60144444444").one()
assert cust.profile and cust.profile.allergy_alert == "latex" and b_allergy.customer_id == cust.customer_id

# Replacing a same-day request cancels (never deletes) the old one.
b_new = svc.create_booking(
    BookingCreate(service_id=SID, customer_name="Aisyah", customer_phone="60144444444",
                  booking_date=future + timedelta(days=1), start_time=time(10, 0)),
    status=BookingStatus.PENDING, replace_booking_id=b_allergy.appointment_id,
)
db.refresh(b_allergy)
assert b_allergy.status == BookingStatus.CANCELLED and b_new.status == BookingStatus.PENDING

# FR-04 reschedule: moves to a free slot, refuses a taken one.
moved = svc.reschedule_booking(b_new, future + timedelta(days=2), time(14, 0))
assert local(moved.start_at).date() == future + timedelta(days=2) and local(moved.end_at).time() == time(16, 0)
try:
    svc.reschedule_booking(b_new, future, time(8, 0))
    raise AssertionError("reschedule into a full day accepted")
except ValueError:
    db.rollback()

# BR-05: unpaid pending older than the 24h hold (counted from created_at) is cancelled.
b1.created_at = datetime.utcnow() - timedelta(hours=25)
db.commit()
expired = svc.expire_unpaid_pending()
assert [b.appointment_id for b in expired] == [b1.appointment_id] and b1.status == BookingStatus.CANCELLED

# BR-08: cancelling by ID enforces the owner's phone.
other = by_phone("60133333333").first()
try:
    svc.cancel_booking_by_id_or_prefix(other.appointment_id, phone="60199999999")
    raise AssertionError("cancelled someone else's booking")
except ValueError:
    pass

# PII: dates are not phones; Malay names/allergies are masked.
masked, vault = PIIScrubberService.scrub_inbound_message("slot on 2026-12-01 at 10:00")
assert "[PHONE_NUMBER]" not in masked and "customer_phone" not in vault
masked, vault = PIIScrubberService.scrub_inbound_message("nama saya Aisyah binti Ahmad, alah kepada lateks")
assert vault.get("customer_name") == "Aisyah Binti Ahmad" and vault.get("allergies") == "lateks", vault
assert "Aisyah" not in masked and "lateks" not in masked


# ── Agent flows with a fake Gemini that calls the real tools ────────
class FakeChat:
    script = None

    def __init__(self, tools):
        self.tools = {fn.__name__: fn for fn in tools}

    def send_message(self, prompt):
        return SimpleNamespace(text=FakeChat.script(self.tools, prompt))


system_instructions = []


def _fake_create(model, history, config):
    system_instructions.append(config.system_instruction)
    return FakeChat(config.tools)


class FakeClient:
    chats = SimpleNamespace(create=_fake_create)


ai_agent.get_genai_client = lambda api_key: FakeClient()
# The suite sends far more messages than the real free-tier limits allow; the limits are tested at the end.
_real_limits = (ai_agent.usage_limiter.global_per_minute, ai_agent.usage_limiter.global_per_day,
                ai_agent.usage_limiter.customer_per_day)
ai_agent.usage_limiter.global_per_minute = ai_agent.usage_limiter.global_per_day = 10_000
ai_agent.usage_limiter.customer_per_day = 10_000


class _Midday(datetime):
    """The bot refuses booking requests after 9 PM; pin its clock so the suite passes at any hour."""
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz).replace(hour=12, minute=0)


ai_agent.datetime = _Midday


def say(phone, text):
    agent = ai_agent.AIAgentService(db)
    return agent.process_message(f"wa_{phone}", text, customer_phone=phone,
                                 customer_jid=f"{phone}@s.whatsapp.net")


seen_prompts = []


def booking_script(tools, prompt):
    seen_prompts.append(prompt)
    if "my bookings" in prompt:
        return str(tools["get_my_bookings"]())
    if any(k in prompt for k in ("book", "[PHONE_NUMBER]", "[ALLERGY_NOTE]", "no allergies")):
        result = tools["create_booking_request"]("[CUSTOMER_NAME]", "[PHONE_NUMBER]", str(future + timedelta(days=3)), "08:00", str(SID), "APPROVE", "looks fine")
        if result.get("need_allergy"):  # a real model asks the exact question it is given
            return ai_agent.ALLERGY_QUESTION
        return f"Done: {result['status']} {result.get('booking_id')} need_phone={result.get('need_phone')} need_name={result.get('need_name')} err={result.get('error')}"
    return "ok"


FakeChat.script = booking_script
phone = "60155555555"
assert "English" in say(phone, "please book gel for me, my name is Sarah")  # language menu
reply = say(phone, "1")  # language choice answers the saved first message
# The name was typed, the phone number not yet: the WhatsApp number is never assumed.
assert "need_phone=True" in reply and by_phone(phone).count() == 0, reply
# Before the summary, the allergy question; nothing is booked until it is answered.
reply = say(phone, "my number is 60155555555")
assert reply == ai_agent.AI_LABEL + ai_agent.ALLERGY_QUESTION and by_phone(phone).count() == 0, reply
assert "2" not in ai_agent.NO_ALLERGY_REPLIES
reply = say(phone, "latex and acrylic")
received = ai_agent.AI_LABEL + ai_agent.BOOKING_RECEIVED_MESSAGE["EN"]
assert reply == received, reply
# The answer never reached Gemini, only the token; it is saved on the customer's profile.
assert seen_prompts[-1] == "[ALLERGY_NOTE]" and not any("latex" in p for p in seen_prompts), seen_prompts[-1]
assert seen_prompts and "Sarah" not in seen_prompts[-1], "name reached Gemini"
created = by_phone(phone).one()
assert created.customer.profile.allergy_alert == "latex and acrylic", created.customer.profile.allergy_alert
# Asked again for the next booking: the flag and the vault note are reset.
_ctx = SessionService(db).get_or_create_session(f"wa_{phone}").context_data
assert _ctx.get("booking_allergy_given") is False and "allergies" not in (_ctx.get("pii_vault") or {})
assert SessionService(db).get_vault(f"wa_{phone}").get("customer_name") == "Sarah"  # a reply isn't read as a name
assert created.customer_jid == f"{phone}@s.whatsapp.net"  # the chat it was made in, for later updates
# A returning customer is not asked again: the saved details reach Gemini as tokens only.
ctx = SessionService(db).get_or_create_session(f"wa_{phone}").context_data
assert ctx["booking_name_given"] is True and ctx["booking_phone_given"] is True
FakeChat.script = lambda tools, prompt: "ok"
say(phone, "I'd like another appointment")
assert "Saved customer details" in system_instructions[-1] and "[CUSTOMER_NAME]" in system_instructions[-1]
assert "Sarah" not in system_instructions[-1] and phone not in system_instructions[-1]
FakeChat.script = booking_script
assert by_phone(phone).count() == 1
assert created.status == BookingStatus.PENDING  # AI verdict is advisory only: not stored in the new schema
created_ref = str(created.appointment_id)
listed = say(phone, "my bookings")
assert created_ref in listed and created.booked_for == "Sarah"


# Booking for someone else from the same WhatsApp number (typed number differs): it stays on this
# WhatsApp number, so "my bookings" lists both, each with who it is for; real names never reach Gemini.
def family_script(tools, prompt):
    if "my bookings" in prompt:
        return str(tools["get_my_bookings"]())
    result = tools["create_booking_request"]("Siti Aminah", "[PHONE_NUMBER]", str(future + timedelta(days=4)), "08:00", str(SID), "APPROVE", "ok")
    return ai_agent.ALLERGY_QUESTION if result.get("need_allergy") else str(result)


FakeChat.script = family_script
assert ai_agent.ALLERGY_QUESTION in say(phone, "book for my daughter, her name is Siti Aminah")
say(phone, "2")  # a bare other number is not an answer: asked again
assert not SessionService(db).get_or_create_session(f"wa_{phone}").context_data.get("booking_allergy_given")
say(phone, "shellac")  # her allergy: saved on the account holder's profile, tagged with whom it is for
# The details are remembered, so the bookings go through without asking for them again.
assert sorted(b.booked_for for b in by_phone(phone) if b.status != BookingStatus.CANCELLED) == ["Sarah", "Siti Aminah"]
db.refresh(created.customer.profile)
assert created.customer.profile.allergy_alert == "latex and acrylic; shellac (for Siti Aminah)", created.customer.profile.allergy_alert
# "None" in Malay counts as no allergies: nothing more is saved.
assert {"tiada", "takde", "1", "no"} <= ai_agent.NO_ALLERGY_REPLIES
SessionService(db).append_message(f"wa_{phone}", role="model", content=ai_agent.ALLERGY_QUESTION_MS)
FakeChat.script = lambda tools, prompt: "Baik."
_agent = ai_agent.AIAgentService(db)
_agent.process_message(f"wa_{phone}", "tiada", customer_phone=phone, customer_jid=f"{phone}@s.whatsapp.net")
assert _agent.last_debug["allergy_answer"] == "none" and _agent.last_debug["masked_text"] == "1 (no allergies)"
FakeChat.script = family_script
# Claudia sees the allergy on the request in the app.
from app.api.v1 import dashboard_router as _dr  # noqa: E402
_reqs = {r["id"]: r for r in _dr.list_ai_requests(db=db)["requests"]}
assert "latex and acrylic" in _reqs[str(created.appointment_id)]["allergy_alert"]
listed = say(phone, "my bookings")
assert "Sarah" in listed and "Siti Aminah" in listed and "[BOOKED_FOR_" not in listed, listed
assert "Sarah" not in system_instructions[-1] and "Siti" not in system_instructions[-1]
FakeChat.script = booking_script

# Another WhatsApp number cannot see or cancel that booking.
SessionService(db).clear_session(f"wa_{phone}")
intruder = "60166666666"


def intruder_script(tools, prompt):
    return str(tools["cancel_booking"](created_ref, True)) + str(tools["lookup_my_bookings"](created_ref))


FakeChat.script = intruder_script
say(intruder, "2")
reply = say(intruder, "cancel " + created_ref)
db.refresh(created)
assert created.status == BookingStatus.PENDING and "failed" in reply and "'found': False" in reply


# Cancel flow: warning first, then cancel + owner notice.
def cancel_script(tools, prompt):
    first = tools["cancel_booking"](created_ref, False)
    second = tools["cancel_booking"](created_ref, True)
    return f"{first['status']}|{second['status']}"


SessionService(db).clear_session(f"wa_{intruder}")
FakeChat.script = cancel_script
# A returning customer skips the language menu: "hi" goes straight to the main menu.
back = say(phone, "hi")
assert back == ai_agent.AI_LABEL + ai_agent.MAIN_MENU_TEXT["EN"], back
assert ai_agent.SessionService(db).get_language(f"wa_{phone}") == "EN"
assert "confirmation_required|cancelled" in say(phone, "cancel please")
# The notifications table only allows reminder/low_stock, so owner notices are stored as push "reminder".
assert db.query(Notification).filter_by(appointment_id=created.appointment_id, channel="push").count() == 1


# FR-AI-02: Gemini timeout / quota / error -> "recorded" reply + owner email, no live chat.
from app.services import owner_email as _oe
_oe_saved = (_oe.email_configured, _oe.send_owner_email, _oe.run_in_background)
_ai_mails = []
_oe.email_configured = lambda: True
_oe.send_owner_email = lambda subject, body: _ai_mails.append((subject, body)) or None
_oe.run_in_background = lambda job: job()


def _ai_fail_mails():
    return [mail for mail in _ai_mails if mail[0].startswith("AI unavailable")]


def slow_script(tools, prompt):
    import time as _t
    _t.sleep(ai_agent.AI_TIMEOUT_SECONDS + 0.5)
    return "too late"


SessionService(db).clear_session(f"wa_{phone}")
from app.services import session_service as _sess_mod
_sent, _send_before = [], _sess_mod.send_whatsapp_text
_sess_mod.send_whatsapp_text = lambda target, text: _sent.append((target, text)) or True
ai_agent.AI_TIMEOUT_SECONDS, ai_agent.AI_WAIT_NOTICE_SECONDS = 1, 0.3  # shortened only here so the test runs fast
timeout_phone = "60177777777"
say(timeout_phone, "1")
# Slow but within the limit: the customer first gets "please wait", then the real answer.
FakeChat.script = lambda tools, prompt: __import__("time").sleep(0.6) or "late but fine"
reply = say(timeout_phone, "any slots?")
assert "late but fine" in reply and len(_sent) == 1 and ai_agent.WAIT_NOTICE_MESSAGE["EN"] in _sent[0][1], (reply, _sent)
# Past the hard limit: "the bot is busy, your message is recorded", no live chat, and the bot answers the next message.
FakeChat.script = slow_script
reply = say(timeout_phone, "hello?")
assert reply == ai_agent.AI_LABEL + ai_agent.SLOW_MESSAGE["EN"], reply
assert SessionService(db).get_or_create_session(f"wa_{timeout_phone}").context_data.get("live_chat_active") is not True
assert len(_ai_fail_mails()) == 1 and "did not answer in time" in _ai_fail_mails()[0][1] and "hello?" in _ai_fail_mails()[0][1], _ai_mails
FakeChat.script = lambda tools, prompt: "Back to normal"
assert say(timeout_phone, "hello again") == ai_agent.AI_LABEL + "Back to normal"
# Something saved before the cut-off gets its fixed message, so the customer doesn't ask twice.
stall_booking = book(timeout_phone, "08:00", d=future + timedelta(days=18), status=BookingStatus.CONFIRMED)


def change_then_stall(tools, prompt):
    tools["request_booking_change"](str(stall_booking.appointment_id), "cancel")
    return slow_script(tools, prompt)


FakeChat.script = change_then_stall
reply = say(timeout_phone, "cancel my booking")
assert reply.startswith(ai_agent.AI_LABEL + "Your request to cancel"), reply
assert len(_ai_fail_mails()) == 2 and "did not answer in time" in _ai_fail_mails()[1][1], _ai_mails


# Google's own quota (free tier 429): "recorded" reply + owner email, no live chat.
class _QuotaError(Exception):
    code = 429


def quota_script(tools, prompt):
    raise _QuotaError("429 RESOURCE_EXHAUSTED. You exceeded your current quota.")


FakeChat.script = quota_script
assert say(timeout_phone, "slots tomorrow?") == ai_agent.AI_LABEL + ai_agent.RECORDED_MESSAGE["EN"]
assert SessionService(db).get_or_create_session(f"wa_{timeout_phone}").context_data.get("live_chat_active") is not True
assert len(_ai_fail_mails()) == 3 and "free-tier quota" in _ai_fail_mails()[2][1], _ai_mails
# Any other Gemini error: same recorded reply and owner email, still no live chat.
FakeChat.script = lambda tools, prompt: (_ for _ in ()).throw(RuntimeError("500 INTERNAL"))
assert say(timeout_phone, "hello?") == ai_agent.AI_LABEL + ai_agent.RECORDED_MESSAGE["EN"]
assert SessionService(db).get_or_create_session(f"wa_{timeout_phone}").context_data.get("live_chat_active") is not True
assert len(_ai_fail_mails()) == 4 and "failed while writing a reply" in _ai_fail_mails()[3][1], _ai_mails
_sess_mod.send_whatsapp_text = _send_before
_oe.email_configured, _oe.send_owner_email, _oe.run_in_background = _oe_saved


# FR-AI-01 E4: escalation never opens a live chat: recorded reply + "Needs your reply" email to the owner.
def escalate_script(tools, prompt):
    tools["escalate_to_owner"]("payment dispute")
    return "The owner has been notified."


def expect_recorded(phone, text, mails_before):
    """The message got the recorded reply, no queue number or live chat, and exactly one owner email."""
    got = say(phone, text)
    assert got == ai_agent.AI_LABEL + ai_agent.RECORDED_MESSAGE["EN"], got
    assert "turn number" not in got.lower()
    assert SessionService(db).get_or_create_session(f"wa_{phone}").context_data.get("live_chat_active") is not True
    new = _ai_mails[mails_before:]
    assert len(new) == 1 and new[0][0].startswith("Needs your reply") and text in new[0][1], new
    return new[0]


_oe_test = (_oe.email_configured, _oe.send_owner_email, _oe.run_in_background)
_oe.email_configured = lambda: True
_oe.send_owner_email = lambda subject, body: _ai_mails.append((subject, body)) or None
_oe.run_in_background = lambda job: job()
SessionService(db).clear_session(f"wa_{timeout_phone}")
FakeChat.script = escalate_script
esc_phone = "60188888888"
say(esc_phone, "1")
assert "payment dispute" in expect_recorded(esc_phone, "I paid twice!", len(_ai_mails))[1]
# Gemini says "Claudia will reply shortly" without calling the tool: same recorded reply + email.
FakeChat.script = lambda tools, prompt: "Claudia will reply shortly."
expect_recorded(esc_phone, "can i ask about your nail products", len(_ai_mails))
# After a tool that changes a booking, "Claudia has been notified" is genuine and is left alone.
FakeChat.script = lambda tools, prompt: (tools["cancel_booking"]("XXXXXX", True), "Claudia has been notified and will check.")[1]
assert say(esc_phone, "cancel it") == ai_agent.AI_LABEL + "Claudia has been notified and will check."
# /livechat: no queue, recorded reply, and the owner gets what the customer wrote.
FakeChat.script = lambda tools, prompt: "should not be asked"
mail = expect_recorded(esc_phone, "/livechat", len(_ai_mails))
assert "can i ask about your nail products" in mail[1], mail
# The bot keeps answering afterwards.
FakeChat.script = lambda tools, prompt: "Happy to help"
assert say(esc_phone, "hello") == ai_agent.AI_LABEL + "Happy to help"
# Daily AI limit: recorded reply + owner email, no live chat.
_saved_customer_day = ai_agent.usage_limiter.customer_per_day
ai_agent.usage_limiter.customer_per_day = 0
n = len(_ai_mails)
got = say(esc_phone, "any slots friday?")
assert got == ai_agent.AI_LABEL + ai_agent.RECORDED_MESSAGE["EN"] and "turn number" not in got.lower(), got
assert len(_ai_mails) == n + 1 and "daily automated-message limit" in _ai_mails[-1][1], _ai_mails[n:]
ai_agent.usage_limiter.customer_per_day = _saved_customer_day
_oe.email_configured, _oe.send_owner_email, _oe.run_in_background = _oe_test

# ── SRS alignment: AI label, lead time, rejected slots, owner-handled reschedule, late changes ──
SessionService(db).clear_session(f"wa_{esc_phone}")
rp = "60191919191"
target = book(rp, "08:00", d=future + timedelta(days=3))
target_ref = str(target.appointment_id)
taken_day = future + timedelta(days=4)
book("60192929292", "10:00", d=taken_day, status=BookingStatus.CONFIRMED)  # confirmed: holds the slot
soon = book(rp, "12:00", d=future + timedelta(days=6))
mid = book(rp, "14:00", d=future + timedelta(days=6))
now_utc = datetime.utcnow()
soon.start_at, soon.end_at = now_utc + timedelta(hours=2), now_utc + timedelta(hours=4)
mid.start_at, mid.end_at = now_utc + timedelta(hours=10), now_utc + timedelta(hours=12)
db.commit()
foreign_ref = str(by_phone("60192929292").first().appointment_id)

# FR-AI-03: backend-built replies carry exactly one "AI Assistant:" prefix.
welcome = say("60190000001", "hi")  # a new number still gets the welcome + language menu
assert welcome.startswith(ai_agent.AI_LABEL + "👋") and welcome.count("AI Assistant") == 1, welcome
menu = say(rp, "hi")  # rp has bookings: no language menu, straight to the main menu
assert menu.startswith(ai_agent.AI_LABEL + "How can I help") and "👋" not in menu, menu
assert "2️⃣ View my booking" in menu and "3️⃣ Notify Claudia to cancel/reschedule" in menu and "4️⃣" not in menu, menu
assert "Check available slots" not in menu
help_reply = say(rp, "/help")
assert help_reply.startswith(ai_agent.AI_LABEL) and help_reply.count("AI Assistant") == 1, help_reply
assert ai_agent.AIAgentService._with_label("AI Assistant: hello\n_🤖 Automated Assistant_") == "AI Assistant: hello"

captured = {}


def srs_script(tools, prompt):
    captured["today"] = tools["check_slot_availability"](str(date.today()), str(SID))
    captured["taken"] = tools["create_booking_request"]("Zara", "[PHONE_NUMBER]", str(taken_day), "10:00", str(SID), "APPROVE", "ok")
    captured["resched_taken"] = tools["request_reschedule"](target_ref, str(taken_day), "10:00")
    captured["late_3h"] = tools["cancel_booking"](str(soon.appointment_id), True)
    captured["late_24h"] = tools["cancel_booking"](str(mid.appointment_id), True)
    captured["not_cancelled"] = tools["get_cancellation_reason"](target_ref)
    captured["foreign_reason"] = tools["get_cancellation_reason"](foreign_ref)
    return "ok"


FakeChat.script = srs_script
SessionService(db).update_context(f"wa_{rp}", {"booking_name_given": True, "booking_phone_given": True, "booking_allergy_given": True})
say(rp, "check things")
# The customer's own bookings are in the prompt (saves a tool round); other customers' are not.
assert target_ref in system_instructions[-1] and foreign_ref not in system_instructions[-1]
# BR-01: no slot under 3 hours away is offered.
for hhmm in captured["today"].get("available_slots", []):
    slot_start = datetime.combine(date.today(), datetime.strptime(hhmm, "%H:%M").time())
    bot_now = _Midday.now().replace(tzinfo=None)  # the bot's pinned clock, not the PC's
    assert slot_start - bot_now >= timedelta(hours=3) - timedelta(minutes=1), captured["today"]
# FR-01 E2: slot taken mid-flow -> other open slots on the same day.
taken = captured["taken"]
assert taken.get("slot_taken") and taken["alternative_slots"]["same_day"] and taken["alternative_slots"]["slots"], taken
assert "10:00" not in taken["alternative_slots"]["slots"], taken
assert captured["resched_taken"]["status"] == "slot_unavailable" and captured["resched_taken"]["alternative_slots"]["slots"]
# Late changes: <3h refused in chat, <24h needs Claudia.
assert captured["late_3h"]["status"] == "too_late", captured["late_3h"]
assert captured["late_24h"]["status"] == "needs_owner_approval", captured["late_24h"]
db.refresh(soon)
db.refresh(mid)
assert soon.status == BookingStatus.PENDING and mid.status == BookingStatus.PENDING
assert captured["not_cancelled"]["found"] and captured["not_cancelled"]["cancelled"] is False
assert captured["foreign_reason"]["found"] is False

# FR-04: a reschedule to a free slot goes to Claudia; the booking itself is not moved.
SessionService(db).clear_session(f"wa_{rp}")
notices_before = db.query(Notification).filter_by(appointment_id=target.appointment_id).count()


def resched_free(tools, prompt):
    captured["resched_free"] = tools["request_reschedule"](target_ref, str(future + timedelta(days=5)), "12:00")
    return "Claudia will review your reschedule request."


FakeChat.script = resched_free
say(rp, "hi")
reply = say(rp, "please move my booking")
assert captured["resched_free"]["status"] == "sent_to_owner", captured["resched_free"]
# The fixed "wait for Claudia" reply: no live-chat queue number, and the bot stays on.
assert reply.startswith(ai_agent.AI_LABEL + "Your request to reschedule") and "wait for an update from her" in reply, reply
assert "turn number" not in reply.lower() and reply.count("AI Assistant") == 1, reply
assert SessionService(db).get_or_create_session(f"wa_{rp}").context_data.get("live_chat_active") is not True
db.refresh(target)
assert local(target.start_at).date() == future + timedelta(days=3) and local(target.start_at).time() == time(8, 0)
assert db.query(Notification).filter_by(appointment_id=target.appointment_id).count() == notices_before + 1

# Cancellation reason for the customer's own cancelled booking.
SessionService(db).clear_session(f"wa_{rp}")
svc.cancel_booking_by_id_or_prefix(target.appointment_id)


def reason_script(tools, prompt):
    captured["reason"] = tools["get_cancellation_reason"](target_ref)
    return "ok"


FakeChat.script = reason_script
say(rp, "hi")
say(rp, "why was it cancelled?")
assert captured["reason"]["cancelled"] and captured["reason"]["reason"], captured["reason"]
SessionService(db).clear_session(f"wa_{rp}")

# FR-10 E2: Claudia's approve/reject sends a labelled update to the chat the request came from.
from app.api.v1 import dashboard_router  # noqa: E402
from app.services import session_service as session_module  # noqa: E402

outbox = []
_real_send_whatsapp_text = session_module.send_whatsapp_text
_real_deliver = session_module.deliver_whatsapp
session_module.deliver_whatsapp = lambda target, text, image=None: outbox.append((target, text))
upd_phone = "60193939393"
to_approve = book(upd_phone, "08:00", d=future + timedelta(days=7))
to_reject = book(upd_phone, "12:00", d=future + timedelta(days=7))
# Customer chats from a LID session in Bahasa Melayu; the update must reach that chat.
SessionService(db).update_context("wa_lid123", {
    "language": "MS",
    "booking_ids": [str(to_approve.appointment_id)],
    "pii_vault": {"customer_jid": "123@lid"},
})
res = dashboard_router.approve_ai_request(
    to_approve.appointment_id, dashboard_router.BookingReviewRequest(), db=db
)
db.refresh(to_approve)
assert res["status"] == "confirmed" and res["notification"] == "sent" and to_approve.status == BookingStatus.CONFIRMED
target_jid, text = outbox[-1]
assert target_jid == "123@lid" and text.startswith(ai_agent.AI_LABEL + "Berita baik!"), outbox[-1]
assert "RM15" not in text and "deposit" not in text.lower()
assert SessionService(db).get_history("wa_lid123")[-1]["content"].startswith("Berita baik!")
res = dashboard_router.reject_ai_request(
    to_reject.appointment_id,
    dashboard_router.BookingCancellationRequest(reason="Claudia is away that day"),
    db=db,
)
db.refresh(to_reject)
assert res["status"] == "rejected" and to_reject.status == BookingStatus.CANCELLED
target_jid, text = outbox[-1]
# No session knows this booking: falls back to the phone number, in English.
assert target_jid == f"{upd_phone}@s.whatsapp.net", outbox[-1]
assert text.startswith(ai_agent.AI_LABEL + "Sorry, your booking request") and "Claudia is away that day" in text, text
SessionService(db).clear_session("wa_lid123")

# Saved numbers come in several shapes; each must become the right WhatsApp address or none at all.
from app.services.customer_messages import booking_address, whatsapp_address  # noqa: E402

for raw, expected in {
    "0123456789": "60123456789@s.whatsapp.net",
    "+60 12-345 6789": "60123456789@s.whatsapp.net",
    "60123456789": "60123456789@s.whatsapp.net",
    "60123456789:4@s.whatsapp.net": "60123456789@s.whatsapp.net",
    "123456789012345": "123456789012345@lid",
    "123456789012345@s.whatsapp.net": "123456789012345@lid",
    "123@lid": "123@lid",
    "123456789-1@g.us": None, "admin_simulator_session": None, "": None, None: None,
}.items():
    assert whatsapp_address(raw) == expected, (raw, whatsapp_address(raw))

# A booking made in a chat is still reached there after a restart wipes the bot's memory.
jid_booking = svc.create_booking(
    BookingCreate(service_id=SID, customer_name="Lid User", customer_phone="0121212121",
                  booking_date=future + timedelta(days=8), start_time=time(8, 0)),
    status=BookingStatus.PENDING, customer_jid="987654321098765@lid",
)
old_booking = book("0131313131", "12:00", d=future + timedelta(days=8))  # made before customer_jid existed
_saved_contexts = dict(session_module._SESSION_CONTEXTS)
session_module._SESSION_CONTEXTS.clear()
assert booking_address(jid_booking) == "987654321098765@lid"
assert booking_address(old_booking) == "60131313131@s.whatsapp.net"
for decision in ("confirmed", "rejected", "cancelled", "cancellation_approved", "cancellation_declined"):
    assert ai_agent.send_booking_message(db, jid_booking, decision) is None
    assert outbox[-1][0] == "987654321098765@lid" and "Gel Extension" in outbox[-1][1], outbox[-1]
    assert (decision, "MS") in ai_agent.BOOKING_UPDATE_MESSAGE
session_module._SESSION_CONTEXTS.update(_saved_contexts)
session_module.deliver_whatsapp = _real_deliver

# "booked for X": the bot asks whether X is a date/time or a person instead of guessing, without the AI.
bf_phone = "60178880001"
SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)
say(bf_phone, "hi"); say(bf_phone, "1")
bf_prompts = []
FakeChat.script = lambda tools, prompt: bf_prompts.append(prompt) or "Which service would you like?"
asked = say(bf_phone, "Can I get booked for 5pm tomorrow?")
assert asked == ai_agent.AI_LABEL + ai_agent.BOOKED_FOR_QUESTION["EN"].format(phrase="5pm tomorrow"), asked
assert not bf_prompts  # no AI call for the question
say(bf_phone, "1")
assert bf_prompts and "I want to book for 5pm tomorrow (that is the date/time I want)." in bf_prompts[-1], bf_prompts
say(bf_phone, "booked for my sister")
say(bf_phone, "2️⃣")
assert "I want to book on behalf of someone else: my sister." in bf_prompts[-1], bf_prompts[-1]
# Any other reply drops the question and goes to the AI unchanged; the flag is cleared.
say(bf_phone, "booked for Friday")
say(bf_phone, "never mind, what are your prices?")
assert bf_prompts[-1].rstrip().endswith("never mind, what are your prices?") or "never mind, what are your prices?" in bf_prompts[-1]
assert not SessionService(db).get_or_create_session(f"wa_{bf_phone}").context_data.get("booked_for_phrase")
SessionService(db).set_language(f"wa_{bf_phone}", "MS")
assert "Sekadar memastikan" in say(bf_phone, "booked for esok")
SessionService(db).clear_session(f"wa_{bf_phone}")

# Bot queue: an idle holder is released so the next customer gets the bot.
SessionService(db).clear_session(f"wa_{esc_phone}")
sessions = SessionService(db)
sessions.update_context("wa_holder", {"language": "EN"})
sessions.assign_bot_queue_ticket("wa_holder")
sessions.assign_bot_queue_ticket("wa_waiter")
assert (sessions.get_or_create_session("wa_waiter").context_data or {}).get("bot_queue_active") is False
sessions.update_context("wa_holder", {"bot_queue_last_active_at": (datetime.utcnow() - timedelta(minutes=10)).isoformat()})
assert sessions.release_idle_bot_sessions() == ["wa_holder"]
assert (sessions.get_or_create_session("wa_waiter").context_data or {}).get("bot_queue_active") is True

# Maintenance job runs end to end (expiry, idle release, 30-day retention).
from app.core.maintenance import run_maintenance_once  # noqa: E402

result = run_maintenance_once()
assert set(result) == {"expired_bookings", "released_idle_sessions", "ended_idle_conversations",
                       "deleted_messages", "deleted_sessions"}, result

db.close()
# "9" ends the chat only right after a menu that offered 9️⃣; otherwise (e.g. "9" as a time) it goes to the AI.
from app.services import session_service as _sm  # noqa: E402

end_phone = "60177770000"  # a new number: it gets the language menu first
SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)  # earlier test customers still hold the bot queue
assert "Sila pilih" not in say(end_phone, "hi")  # first message is English only
assert "9️⃣ End chat" in say(end_phone, "1")
FakeChat.script = lambda tools, prompt: "Gel Extension is RM60."
say(end_phone, "how much is gel?")
turns_before = len(SessionService(db).get_history(f"wa_{end_phone}", max_turns=100))
SessionService(db).append_message(f"wa_{end_phone}", role="model", content="Anything else?\n9️⃣ End chat")
goodbye = say(end_phone, "9")
assert goodbye == ai_agent.AI_LABEL + _sm.CHAT_ENDED_MESSAGE["EN"], goodbye
assert "monitored by Claudia" in goodbye and "See you again! 👋" in goodbye
# Paused, not cleared: every message is kept (plus the "9" and the goodbye); the conversation state is reset.
kept = SessionService(db).get_history(f"wa_{end_phone}", max_turns=100)
assert len(kept) == turns_before + 3 and kept[-1]["content"] == _sm.CHAT_ENDED_MESSAGE["EN"], kept[-3:]
assert SessionService(db).get_language(f"wa_{end_phone}") is None
assert "last_activity_at" not in SessionService(db).get_or_create_session(f"wa_{end_phone}").context_data
# Coming back: no language menu, and Gemini doesn't see the earlier conversation.
assert say(end_phone, "hi") == ai_agent.AI_LABEL + ai_agent.MAIN_MENU_TEXT["EN"]
seen_history = []
_real_fake_create = FakeClient.chats.create
FakeClient.chats = SimpleNamespace(create=lambda model, history, config: seen_history.append(history) or _fake_create(model, history, config))
FakeChat.script = lambda tools, prompt: "Which time would you like?"
say(end_phone, "book a slot tomorrow")
FakeClient.chats = SimpleNamespace(create=_real_fake_create)
assert seen_history and not any("Gel Extension is RM60" in str(h) for h in seen_history[-1]), seen_history[-1]
assert "ended" not in say(end_phone, "9")  # "9" as an answer (no 9️⃣ menu just shown) goes to the AI
# Malay goodbye.
SessionService(db).set_language(f"wa_{end_phone}", "MS")
assert say(end_phone, "/end") == ai_agent.AI_LABEL + _sm.CHAT_ENDED_MESSAGE["MS"]

# No reply for CHAT_IDLE_END_MINUTES: goodbye sent once, history kept, state reset.
_idle_sent = []
_real_send_text = _sm.send_whatsapp_text
_sm.send_whatsapp_text = lambda target, text: _idle_sent.append((target, text)) or True
idle_phone, recent_phone, live_phone = "60177771111", "60177772222", "60177773333"
for _p in (idle_phone, recent_phone, live_phone):
    SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)
    FakeChat.script = lambda tools, prompt: "Which service would you like?"
    say(_p, "hi"); say(_p, "1"); say(_p, "I want to book")
_long_ago = (datetime.utcnow() - timedelta(hours=2)).isoformat()
SessionService(db).update_context(f"wa_{idle_phone}", {"last_activity_at": _long_ago})
SessionService(db).update_context(f"wa_{recent_phone}", {
    "last_activity_at": (datetime.utcnow() - timedelta(minutes=30)).isoformat()})
SessionService(db).update_context(f"wa_{live_phone}", {"last_activity_at": _long_ago, "live_chat_active": True})
idle_turns = len(SessionService(db).get_history(f"wa_{idle_phone}", max_turns=100))
ended_now = SessionService(db).end_idle_conversations(60)
assert f"wa_{idle_phone}" in ended_now and f"wa_{recent_phone}" not in ended_now and f"wa_{live_phone}" not in ended_now
assert [t for t, _ in _idle_sent] == [f"{idle_phone}@s.whatsapp.net"], _idle_sent
assert _idle_sent[0][1] == _sm.AI_LABEL + _sm.CHAT_IDLE_ENDED_MESSAGE["EN"] and "monitored by Claudia" in _idle_sent[0][1]
assert len(SessionService(db).get_history(f"wa_{idle_phone}", max_turns=100)) == idle_turns + 1
assert SessionService(db).get_language(f"wa_{idle_phone}") is None
assert f"wa_{idle_phone}" not in SessionService(db).end_idle_conversations(60) and len(_idle_sent) == 1  # once only
assert ai_agent.AI_LABEL + ai_agent.MAIN_MENU_TEXT["EN"] == say(idle_phone, "hi")  # comes back fresh
_sm.send_whatsapp_text = _real_send_text
for _p in (idle_phone, recent_phone, live_phone):
    SessionService(db).clear_session(f"wa_{_p}")

# Dashboard test customers queue like real ones; what the bot pushes to them lands in the test inbox,
# never on WhatsApp. The owner preview (no phone) skips the queue.
from app.services import session_service as _ss
from app.services.session_service import SIMULATOR_PHONES, get_simulator_inbox
FakeChat.script = lambda tools, prompt: "sim reply"
ai_agent.usage_limiter._global_requests.clear()  # the suite already used up the 15-per-minute AI limit
_real_post, _ss.httpx.post = _ss.httpx.post, lambda *a, **k: (_ for _ in ()).throw(AssertionError("dummy number messaged"))
for _ctx in _ss._SESSION_CONTEXTS.values():  # earlier tests left customers waiting with lower tickets
    for _k in ("bot_queue_number", "bot_queue_active", "bot_queue_closed_at"):
        _ctx.pop(_k, None)
sim_a, sim_b = SIMULATOR_PHONES[:2]
_ss.send_whatsapp_text = _real_send_whatsapp_text  # the earlier stub would hide the test-inbox diversion
sim_say = lambda sim, text: ai_agent.AIAgentService(db).process_message(f"wa_{sim}", text, channel="WHATSAPP", customer_phone=sim)
sim_say(sim_a, "hi"); sim_say(sim_a, "1")
assert "sim reply" in sim_say(sim_a, "any slots tomorrow?")
sim_say(sim_b, "hi"); sim_say(sim_b, "1")
assert "Your turn number is" in sim_say(sim_b, "any slots tomorrow?")  # A holds the bot, B waits
owner_say = lambda text: ai_agent.AIAgentService(db).process_message("admin_simulator_session", text, channel="ADMIN_DASHBOARD")
owner_say("hi"); owner_say("1")
assert "sim reply" in owner_say("any slots?")  # owner preview is never queued
before = len(get_simulator_inbox())
SessionService(db).release_bot_queue(f"wa_{sim_a}")  # A done: B is promoted and told
pushed = get_simulator_inbox()[before:]
assert any(m["phone"] == sim_b and "turn" in m["text"].lower() for m in pushed), pushed
_ss.httpx.post = _real_post

# The name is asked once: an answer to Gemini's own wording of the question counts as the booking name
# (masked, flag set), so the booking is not refused and the customer is not asked again.
ai_agent.usage_limiter._global_requests.clear()
name_phone = "60111111111"
SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)
say(name_phone, "hi"); say(name_phone, "1")
name_prompts_seen = []
FakeChat.script = lambda tools, prompt: name_prompts_seen.append(prompt) or "Could you share the full name of the person the appointment is for?"
say(name_phone, "I want to book a manicure for my sister")
say(name_phone, "Siti Aminah")
assert "[CUSTOMER_NAME]" in name_prompts_seen[-1] and "Siti" not in name_prompts_seen[-1], name_prompts_seen[-1]
assert SessionService(db).get_or_create_session(f"wa_{name_phone}").context_data.get("booking_name_given") is True
assert ai_agent.NAME_QUESTION in system_instructions[-1]  # one agreed wording in the rules
SessionService(db).clear_session(f"wa_{name_phone}")

# Night booking cutoff switch: at 10 PM bookings are refused when on, accepted when off.
from app.core.bot_config import save_config


class _TenPm(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz).replace(hour=22, minute=0)


ai_agent.datetime = _TenPm
ai_agent.usage_limiter._global_requests.clear()
night_phone = "60199999999"
night_sid = f"wa_{night_phone}"
FakeChat.script = lambda tools, prompt: str(tools["create_booking_request"]("Nadia", "[PHONE_NUMBER]", str(future + timedelta(days=6)), "08:00", str(SID), "APPROVE", "ok"))
for cutoff, expect_blocked in ((True, True), (False, False)):
    save_config({"night_booking_cutoff": cutoff}, db=db)
    SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)
    say(night_phone, "hi"); say(night_phone, "1")
    SessionService(db).update_context(night_sid, {"booking_name_given": True, "booking_phone_given": True, "booking_allergy_given": True})
    reply = say(night_phone, "book it")
    assert ("after_hours" in reply) if expect_blocked else ("pending_review" in reply or ai_agent.BOOKING_RECEIVED_MESSAGE["EN"] in reply), (cutoff, reply)
    if not expect_blocked:  # no "End chat" once the booking is done, so "9" is ordinary text again
        assert "9️⃣" not in reply and "This conversation has ended" not in say(night_phone, "9"), reply
    SessionService(db).clear_session(night_sid)
save_config({"night_booking_cutoff": True}, db=db)
ai_agent.datetime = _Midday

# Live activity feed: errors are explained in plain words and appear in the feed.
from concurrent.futures import TimeoutError as _Timeout
from app.core.error_store import explain_error, get_events, record_error
assert "Gemini took longer" in explain_error("AI response timeout", _Timeout())
assert "connection limit" in explain_error("db", Exception("FATAL: max clients reached"))
assert "missing a table or column" in explain_error("db", Exception("UndefinedColumn: column x does not exist"))
record_error("AI response generation", Exception("429 RESOURCE_EXHAUSTED"), {"session_id": "feed_check"})
assert any(e["kind"] == "error" and "rate limit" in e["title"] for e in get_events())

# ── Messages requested in MANIS: owner-only, sent once, wait while WhatsApp is down ──
import base64
import io
from PIL import Image
from app.core.config import settings
from app.models.booking import CustomerMessageRequest as Req
from app.services import message_queue as mq

OWNER, STRANGER = uuid.uuid4(), uuid.uuid4()
mq.requester_email = lambda _db, uid: {OWNER: "Owner@Salon.test", STRANGER: "x@y.test"}.get(uid)
settings.OWNER_EMAILS = " owner@salon.test , second@salon.test"
buffer = io.BytesIO()
Image.new("RGB", (40, 40), "white").save(buffer, "PNG")
png = buffer.getvalue()
sim_phone = SIMULATOR_PHONES[2]
sim_booking = book(sim_phone, "16:00", d=future + timedelta(days=9), status=BookingStatus.CONFIRMED)
real_booking = book("0171717171", "08:00", d=future + timedelta(days=9), status=BookingStatus.CONFIRMED)


def ask(event, booking=sim_booking, by=OWNER, image=None, **extra):
    request = Req(appointment_id=booking.appointment_id, event=event, requested_by=by,
                  receipt_png=base64.b64encode(image).decode() if image else None, **extra)
    db.add(request)
    db.commit()
    mq.process_requests_once()
    db.refresh(request)
    return request


outcome = lambda request: (request.status, request.reason)
_real_get, _real_post = _ss.httpx.get, _ss.httpx.post
posts, bridge = [], {"status": "connected", "whatsapp_bot_enabled": True, "code": 200}


def fake_bridge_post(url, **kwargs):
    posts.append((url, kwargs))
    if isinstance(bridge["code"], Exception):
        raise bridge["code"]
    return _ss.httpx.Response(bridge["code"], request=_ss.httpx.Request("POST", url))


_ss.httpx.get = lambda url, **kwargs: SimpleNamespace(json=lambda: dict(bridge))
_ss.httpx.post = fake_bridge_post

# Test customers get the text and the picture in the dashboard, never on WhatsApp.
inbox_before = len(get_simulator_inbox())
assert outcome(ask("confirmed")) == ("sent", None)
sent_receipt = ask("receipt", image=png)
assert outcome(sent_receipt) == ("sent", None) and sent_receipt.receipt_png is None  # picture not kept
text_item, image_item = get_simulator_inbox()[-2:]
assert text_item["phone"] == image_item["phone"] == sim_phone and "approved" in text_item["text"]
assert image_item["image"].startswith("data:image/png;base64,") and not posts

# Refused: other accounts, nobody listed, wrong message for the booking, not a PNG, too old.
assert outcome(ask("confirmed", by=STRANGER)) == ("failed", "not_owner")
assert outcome(ask("confirmed", by=uuid.uuid4())) == ("failed", "not_owner")
settings.OWNER_EMAILS = ""
assert outcome(ask("confirmed")) == ("failed", "not_owner")
settings.OWNER_EMAILS = "owner@salon.test"
assert outcome(ask("rejected")) == ("failed", "outdated")
assert outcome(ask("receipt", image=b"not an image")) == ("failed", "bad_receipt")
assert outcome(ask("receipt")) == ("failed", "bad_receipt")
assert outcome(ask("confirmed", created_at=datetime.utcnow() - timedelta(hours=25))) == ("failed", "expired")
assert len(get_simulator_inbox()) == inbox_before + 2 and not posts, "a refused request was sent"

# Real customers: sent once, to the cleaned-up number.
assert outcome(ask("confirmed", real_booking)) == ("sent", None)
mq.process_requests_once()
assert len(posts) == 1 and posts[0][1]["json"]["to_phone"] == "60171717171@s.whatsapp.net", posts


# Receipts: MANIS sends the JPEG the owner downloads; older apps sent PNG. Anything else is refused.
def picture(fmt):
    out = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(out, fmt)
    return out.getvalue()


jpeg = picture("JPEG")
assert outcome(ask("receipt", image=jpeg)) == ("sent", None)
assert get_simulator_inbox()[-1]["image"].startswith("data:image/jpeg;base64,")
assert outcome(ask("receipt", image=picture("GIF"))) == ("failed", "bad_receipt")
for image, kind in ((jpeg, "image/jpeg"), (png, "image/png")):
    assert outcome(ask("receipt", real_booking, image=image)) == ("sent", None)
    assert posts[-1][1]["headers"]["Content-Type"] == kind, posts[-1]

# WhatsApp down or bot off: it waits with the reason, then goes out by itself.
for change, reason in (({"status": "waiting_qr"}, "whatsapp_offline"), ({"whatsapp_bot_enabled": False}, "bot_off")):
    bridge.update(change)
    waiting = ask("confirmed", real_booking)
    assert outcome(waiting) == ("waiting", reason)
    bridge.update(status="connected", whatsapp_bot_enabled=True)
    before = len(posts)
    mq.process_requests_once()
    db.refresh(waiting)
    assert outcome(waiting) == ("sent", None) and len(posts) == before + 1

# The connection drops right at the send (certainly not sent): waits. A timeout may have sent it: never repeated.
bridge["code"] = 503
late = ask("confirmed", real_booking)
assert outcome(late) == ("waiting", "whatsapp_offline")
bridge["code"] = _ss.httpx.ReadTimeout("slow")
mq.process_requests_once()
db.refresh(late)
assert outcome(late) == ("failed", "unsure")
before = len(posts)
mq.process_requests_once()
assert len(posts) == before

# The bot died mid-send: reported as unsure. A send still in progress is left alone.
stuck = ask("confirmed", real_booking, status="sending", claimed_at=datetime.utcnow() - timedelta(minutes=3))
busy = ask("confirmed", real_booking, status="sending", claimed_at=datetime.utcnow())
assert outcome(stuck) == ("failed", "unsure") and busy.status == "sending" and len(posts) == before
db.delete(busy)
db.commit()

# ── FR-14: 24-hour reminders by WhatsApp (customer) and email (owner) ──
from datetime import timezone
from sqlalchemy.exc import IntegrityError
from app.services import owner_email, reminders

mails, mail_result = [], {"failure": None}
_real_send_email = owner_email.send_owner_email
owner_email.send_owner_email = lambda subject, body: mails.append((subject, body)) or mail_result["failure"]
settings.SMTP_USER, settings.SMTP_PASSWORD = "salon@example.test", "x"
bridge["code"] = 200
_salon_tz, settings.DEFAULT_TIMEZONE = settings.DEFAULT_TIMEZONE, "UTC"  # saving settings above changed it
rem_day = future + timedelta(days=40)


def rem_book(phone, hhmm="10:00", days=0, status=BookingStatus.CONFIRMED):
    return book(phone, hhmm, d=rem_day + timedelta(days=days), status=status)


def remind(booking, hours):
    """Runs the job as if it were `hours` before the booking. Returns (WhatsApp, email) sent."""
    before = len(posts), len(mails)
    reminders.send_due_reminders(reminders._utc(booking.start_at) - timedelta(hours=hours))
    return len(posts) - before[0], len(mails) - before[1]


def reminder_rows(booking):
    db.expire_all()
    return db.query(Notification).filter(Notification.appointment_id == booking.appointment_id,
                                         Notification.channel.in_(("WhatsApp", "email"))).all()


r1 = rem_book("0181111111")
assert remind(r1, 25) == (0, 0), "too early"
assert remind(r1, 23) == (1, 1)
wa_text = posts[-1][1]["json"]["text"]
assert posts[-1][1]["json"]["to_phone"] == "60181111111@s.whatsapp.net"
assert wa_text.startswith("AI Assistant: Reminder:") and "Gel Extension" in wa_text and "10:00 AM" in wa_text, wa_text
assert "0181111111" in mails[-1][1] and "10:00 AM" in mails[-1][0] and "Gel Extension" in mails[-1][1], mails[-1]
assert remind(r1, 23) == (0, 0) and remind(r1, 1) == (0, 0), "reminded twice"
assert len(reminder_rows(r1)) == 2 and all(n.sent_at for n in reminder_rows(r1))

# Moved to another day: one new reminder, for the new time.
svc.reschedule_booking(db.get(Booking, r1.appointment_id), rem_day + timedelta(days=1), time(14, 0))
assert remind(r1, 23) == (1, 1) and "2:00 PM" in posts[-1][1]["json"]["text"]
assert remind(r1, 22) == (0, 0)

# None for pending or cancelled bookings, once it has started, or if booked less than 24 hours ahead.
for n, status in enumerate((BookingStatus.PENDING, BookingStatus.CANCELLED)):
    assert remind(rem_book(f"018222222{n}", days=3 + n, status=status), 23) == (0, 0), status
late_booking = rem_book("0183333333", days=6)
assert remind(late_booking, -1) == (0, 0)
late_booking.created_at = late_booking.start_at - timedelta(hours=20)
db.commit()
assert remind(late_booking, 19) == (0, 0)

# WhatsApp down: the owner is still emailed, and the customer is reminded once it is back.
r2 = rem_book("0184444444", days=8)
bridge["status"] = "waiting_qr"
assert remind(r2, 23) == (0, 1)
bridge["status"] = "connected"
assert remind(r2, 22) == (1, 0) and remind(r2, 21) == (0, 0)
# It drops right at the send: certainly not sent, so it is tried again. A timeout may have arrived: never repeated.
r3 = rem_book("0185555555", days=10)
bridge["code"] = 503
assert remind(r3, 23) == (1, 1) and [n.channel for n in reminder_rows(r3)] == ["email"]
bridge["code"] = _ss.httpx.ReadTimeout("slow")
assert remind(r3, 22) == (1, 0)
bridge["code"] = 200
assert remind(r3, 21) == (0, 0)
assert [n.sent_at for n in reminder_rows(r3) if n.channel == "WhatsApp"] == [None], "an unsure send is not logged as sent"

# Email down or not set up: WhatsApp still goes out, and the email follows later.
r4 = rem_book("0186666666", days=12)
mail_result["failure"] = "email_offline"
assert remind(r4, 23) == (1, 1) and [n.channel for n in reminder_rows(r4)] == ["WhatsApp"]
settings.SMTP_PASSWORD = ""
assert remind(r4, 22) == (0, 0)
settings.SMTP_PASSWORD, mail_result["failure"] = "x", None
assert remind(r4, 21) == (0, 1) and remind(r4, 20) == (0, 0)

# A second copy of the bot got there first: the database refuses the second claim.
r5 = rem_book("0187777777", days=14)
claim = lambda: Notification(appointment_id=r5.appointment_id, type="reminder", channel="WhatsApp",
                             scheduled_at=reminders._utc(r5.start_at) - timedelta(hours=24))
db.add(claim())
db.commit()
assert remind(r5, 23) == (0, 1)
db.add(claim())
try:
    db.commit()
    raise AssertionError("two claims for one reminder")
except IntegrityError:
    db.rollback()
svc.notify_owner(r5, "cancellation", "x")  # owner notices (push) are not limited by it
svc.notify_owner(r5, "cancellation", "x")

# A Malay chat gets Malay; a test customer gets it in the dashboard, never on WhatsApp.
_real_language = SessionService.get_language
SessionService.get_language = lambda self, sid: "MS"
_real_lookup, _ss.find_session_for_booking = _ss.find_session_for_booking, lambda *a: "wa_60188888888"
assert remind(rem_book("0188888888", days=16), 23) == (1, 1)
assert "Peringatan" in posts[-1][1]["json"]["text"], posts[-1]
SessionService.get_language, _ss.find_session_for_booking = _real_language, _real_lookup
inbox_before = len(get_simulator_inbox())
assert remind(rem_book(SIMULATOR_PHONES[3], days=18), 23) == (0, 1)
assert "Reminder:" in get_simulator_inbox()[-1]["text"] and len(get_simulator_inbox()) == inbox_before + 1

# The email itself: refused before sending can be retried; a break while sending is never repeated.
owner_email.send_owner_email = _real_send_email
_real_smtp, smtp_log = owner_email.smtplib.SMTP, []


def fake_smtp(login=None, send=None):
    def act(name, error):
        def run(*args, **kwargs):
            smtp_log.append((name, args))
            if error:
                raise error
        return run
    owner_email.smtplib.SMTP = lambda *a, **k: SimpleNamespace(
        starttls=act("tls", None), login=act("login", login), send_message=act("send", send), close=act("close", None))


fake_smtp()
assert owner_email.send_owner_email("Reminder: A\nB", "body") is None
assert [name for name, _ in smtp_log] == ["tls", "login", "send", "close"], "the password must only go over TLS"
sent_mail = smtp_log[2][1][0]
assert sent_mail["To"] == "owner@salon.test" and sent_mail["From"] == "salon@example.test" and sent_mail["Subject"] == "Reminder: A B"
fake_smtp(login=owner_email.smtplib.SMTPAuthenticationError(535, b"bad password"))
assert owner_email.send_owner_email("s", "b") == "email_offline"
fake_smtp(send=TimeoutError("slow"))
assert owner_email.send_owner_email("s", "b") == "unsure"
owner_email.smtplib.SMTP = _real_smtp
settings.SMTP_USER = settings.SMTP_PASSWORD = ""
settings.DEFAULT_TIMEZONE = _salon_tz
_ss.httpx.get, _ss.httpx.post = _real_get, _real_post

# ── Live schema: an extra column in the model breaks every settings load and save ──
from app.core.bot_config import load_config
from app.models.booking import BotConfiguration, FaqEntry

assert {c.name for c in BotConfiguration.__table__.columns} == {
    "id", "model_name", "default_timezone", "whatsapp_bot_enabled", "receive_receipts",
    "system_prompt", "faq_context", "config_data", "created_at", "updated_at", "temperature",
}
assert {c.name for c in FaqEntry.__table__.columns} == {"faq_id", "question", "answer", "updated_at"}

# The live status check must allow every status the bot saves (customer change requests included).
from app.core.init_db import status_check_sql
from app.models.booking import AppointmentStatus
assert all(f"'{s.value}'" in status_check_sql() for s in AppointmentStatus), status_check_sql()

# Why a booking was cancelled is stored, and is what the bot tells the customer.
from sqlalchemy import inspect as _inspect

for cancelled, words in ((b1, "24 hours"), (b_allergy, "newer request"), (created, "by the customer"), (to_reject, "Claudia is away")):
    stored_reason = db.get(Booking, _inspect(cancelled).identity).cancel_reason  # the session was closed above
    assert words in (stored_reason or ""), (words, stored_reason)


def fresh(sim):
    """A clean chat past the language menu, with the bot queue and AI limit out of the way."""
    SessionService(db).clear_session(f"wa_{sim}")
    SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)
    ai_agent.usage_limiter._global_requests.clear()
    first = say(sim, "hi")
    if "Bahasa Melayu" in first:  # new customer: pick English (returning ones skip this menu)
        say(sim, "1")
    return first


# Ignore list: no reply and no session for those contacts, by phone or WhatsApp ID; everyone else is answered.
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api.v1 import bridge_router

settings.WA_BRIDGE_API_KEY = ""
app = FastAPI()
app.include_router(bridge_router.router)
app.include_router(dashboard_router.router)
client = TestClient(app)
config_url = next(r.path for r in dashboard_router.router.routes if r.endpoint is dashboard_router.update_configuration)
config_method = next(iter(next(r.methods for r in dashboard_router.router.routes if r.endpoint is dashboard_router.update_configuration)))

saved = client.request(config_method, config_url, json={"ignored_numbers": ["012-888 7777", "", "112233445566778@lid"], "temperature": 0.7})
assert saved.status_code == 200, saved.text
db.expire_all()
assert load_config(db)["ignored_numbers"] == ["012-888 7777", "112233445566778@lid"] and load_config(db)["temperature"] == 0.7
bad = client.request(config_method, config_url, json={"ignored_numbers": ["mum"]})
assert bad.status_code == 422 and "mum" in bad.text, bad.text

SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)
for jid, number in (("60128887777@s.whatsapp.net", "60128887777"), ("998877665544332@lid", "60128887777"), ("112233445566778@lid", None)):
    text_reply = client.post("/webhook/wa-bridge", json={"sender_jid": jid, "sender_phone": number, "message": "hi"}).json()
    assert text_reply == {"status": "ignored", "reply": ""}, (jid, text_reply)
    form = {"session_id": "wa_x", "sender_jid": jid, **({"sender_phone": number} if number else {})}
    media = client.post("/webhook/wa-bridge/media", data=form, files={"file": ("a.png", png, "image/png")})
    assert media.json() == {"status": "ignored"}, media.text
    assert f"wa_{jid.split('@')[0]}" not in session_module._SESSION_CONTEXTS
answered = client.post("/webhook/wa-bridge", json={"sender_jid": "60126665555@s.whatsapp.net", "sender_phone": "60126665555", "message": "hi"}).json()
assert answered["status"] == "success" and "select your language" in answered["reply"], answered
assert "-bot" not in answered["reply"]
save_config({"ignored_numbers": []}, db=db)

# Numbered choices: services and bookings carry the number the customer replies with; 9 is always "End chat".
assert [ai_agent.menu_number(n) for n in (1, 8, 9, 10)] == ["1️⃣", "8️⃣", "1️⃣0️⃣", "1️⃣1️⃣"]
num_phone = "60125554444"
for hhmm in ("08:00", "12:00"):
    book(num_phone, hhmm, d=future + timedelta(days=12))
fresh(num_phone)
FakeChat.script = lambda tools, prompt: "ok"
say(num_phone, "show my options")
rules = system_instructions[-1]
assert "1️⃣ Extensions: Gel Extension" in rules and "1️⃣ Gel Extension · for" in rules and "2️⃣ Gel Extension · for" in rules
assert "time slots" in rules
prompt_text = (Path(__file__).resolve().parent.parent / "system_prompt.txt").read_text(encoding="utf-8")
assert "2️⃣ View nail designs" not in prompt_text and "numbered list" in prompt_text

# A menu reply of "1" reaches the AI; it picks custom command 1 only straight after /help.
save_config({"custom_commands": [{"command": "/parking", "response": "Park at the gate."}]}, db=db)
fresh(num_phone)


def command_run(text):
    """The custom command this message triggered, if any (its text goes to Gemini as an instruction)."""
    agent = ai_agent.AIAgentService(db)
    agent.process_message(f"wa_{num_phone}", text, customer_phone=num_phone, customer_jid=f"{num_phone}@s.whatsapp.net")
    return agent.last_debug.get("custom_command")


assert command_run("1") is None
assert "1. parking" in say(num_phone, "/help")
assert command_run("1") == "/parking"
assert command_run("1") is None and command_run("/parking") == "/parking"
save_config({"custom_commands": []}, db=db)

# Live chat set from the dashboard: the bot stays out of Claudia's conversation, even for /livechat.
fresh(num_phone)
SessionService(db).update_context(f"wa_{num_phone}", {"live_chat_active": True})
assert say(num_phone, "can I come at 3?") == ""
assert say(num_phone, "/livechat") == ""
SessionService(db).update_context(f"wa_{num_phone}", {"live_chat_active": False})
assert "This conversation has ended" in say(num_phone, "/end")

# Returning customer: the next booking goes through without typing the name or number again.
ret_phone = "60124443333"
book(ret_phone, "08:00", d=future + timedelta(days=13))  # earlier booking saved the name "Test"
fresh(ret_phone)
SessionService(db).update_context(f"wa_{ret_phone}", {"booking_allergy_given": True})  # answered "none"
FakeChat.script = lambda tools, prompt: str(tools["create_booking_request"](
    "[CUSTOMER_NAME]", "[PHONE_NUMBER]", str(future + timedelta(days=14)), "08:00", str(SID), "APPROVE", "ok"))
reply = say(ret_phone, "book a gel extension please")
assert ai_agent.BOOKING_RECEIVED_MESSAGE["EN"] in reply, reply
newest = by_phone(ret_phone).order_by(Booking.created_at.desc()).first()
assert newest.booked_for == "Test" and newest.status == BookingStatus.PENDING

# WhatsApp hid the number (LID chat): the chat still sees, and can cancel, its own bookings only.
lid_jid, lid_sid = "777777777777777@lid", "wa_777777777777777"
lid_booking = svc.create_booking(
    BookingCreate(service_id=SID, customer_name="Mei Ling", customer_phone="0127778888",
                  booking_date=future + timedelta(days=15), start_time=time(8, 0)),
    status=BookingStatus.CONFIRMED, customer_jid=lid_jid,
)
lid_ref = str(lid_booking.appointment_id)
lid_say = lambda text: ai_agent.AIAgentService(db).process_message(lid_sid, text, customer_phone=None, customer_jid=lid_jid)
SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)
ai_agent.usage_limiter._global_requests.clear()
lid_say("hi"); lid_say("1")
FakeChat.script = lambda tools, prompt: str(tools["get_my_bookings"]())
listed = lid_say("show my confirmed bookings")
assert lid_ref in listed and "Mei Ling" in listed and "Confirmed" in listed and foreign_ref not in listed, listed
assert "Saved customer details" in system_instructions[-1] and "Mei" not in system_instructions[-1]
FakeChat.script = lambda tools, prompt: str(tools["cancel_booking"](foreign_ref, True)) + "|" + str(tools["cancel_booking"](lid_ref, True))
reply = lid_say("cancel please")
db.refresh(lid_booking)
assert "'status': 'failed'" in reply.split("|")[0] and lid_booking.status == BookingStatus.CANCELLED, reply
SessionService(db).clear_session(lid_sid)

# A fully booked day (every owner slot taken) lists every open slot of the nearest open day, not just a few.
full_day = future + timedelta(days=20)
# SQLite drops time zones, so the bot must read slot times in the suite's UTC (saving settings changed it).
_salon_tz, settings.DEFAULT_TIMEZONE = settings.DEFAULT_TIMEZONE, "UTC"
for n, hhmm in enumerate(("08:00", "10:00", "12:00", "14:00", "16:00", "18:00")):
    book(f"6013000000{n}", hhmm, d=full_day, status=BookingStatus.CONFIRMED)
captured_full = {}
FakeChat.script = lambda tools, prompt: captured_full.update(r=tools["check_slot_availability"](str(full_day), str(SID))) or "ok"
fresh(num_phone)
say(num_phone, "any slot that day?")
alt = captured_full["r"]["alternative_slots"]
assert captured_full["r"]["fully_booked"] and alt["date"] == str(full_day + timedelta(days=1)), captured_full
assert alt["slots"] == svc.get_available_slots(full_day + timedelta(days=1), SID) and len(alt["slots"]) > 3, alt
# A date the owner opened no slots on says so (not "fully booked"), and still offers the nearest open date.
FakeChat.script = lambda tools, prompt: captured_full.update(r=tools["check_slot_availability"](str(gap_day - timedelta(days=1)), str(SID))) or "ok"
say(num_phone, "any slot that day?")
assert captured_full["r"]["no_slots_opened"] and not captured_full["r"]["fully_booked"], captured_full
assert "no booking slots available" in captured_full["r"]["message"] and captured_full["r"]["alternative_slots"]["date"] == str(gap_day)
settings.DEFAULT_TIMEZONE = _salon_tz

# Main menu 1 goes straight to the numbered service list, built from the database without an AI call.
def _no_ai(tools, prompt):
    raise AssertionError("the service list must not call the AI")


menu_phone = "60123334444"
fresh(menu_phone)  # ends at the main menu
FakeChat.script = _no_ai
link = load_config(db).get("social_links")
expected_menu = (
    "Please select the service you would like to book by replying with the corresponding number:\n\n"
    "1️⃣ Gel Extension (RM60, 120 min)\n"
    + (f"See more of our work: {link}\n" if link else "")
    + "0️⃣ Back to main menu\n\nKindly reply with a number only"
)
assert say(menu_phone, "1") == ai_agent.AI_LABEL + expected_menu
assert say(menu_phone, "Price list") == ai_agent.AI_LABEL + expected_menu  # asked in words
# The list is in the history, so the next number goes to Gemini, which reads it as that service.
last_turn = SessionService(db).get_history(f"wa_{menu_phone}", max_turns=1)[-1]
assert last_turn["role"] == "model" and "1️⃣ Gel Extension (RM60, 120 min)" in last_turn["content"], last_turn
FakeChat.script = lambda tools, prompt: "Gel Extension it is! Which date would you like?"
assert "Which date" in say(menu_phone, "1")
ms_menu = ai_agent.service_menu_text(db.query(Service).filter_by(is_active=True).all(), "MS")
assert ms_menu.startswith("Sila pilih servis") and "0️⃣ Kembali ke menu utama" in ms_menu and "9️⃣" not in ms_menu
assert ai_agent.service_menu_text([], "EN") == ai_agent.SERVICES_UNAVAILABLE_MESSAGE
SessionService(db).clear_session(f"wa_{menu_phone}")

# Cancel/reschedule requests email the owner the name, phone, service, date and time (stubbed: nothing is sent).
from app.services import owner_email
from app.core.error_store import get_events

sent_emails = []
_real_send_email, _real_background = owner_email.send_owner_email, owner_email.run_in_background
owner_email.send_owner_email = lambda subject, body: sent_emails.append((subject, body)) or None
owner_email.run_in_background = lambda job: job()
settings.OWNER_EMAILS, settings.SMTP_USER, settings.SMTP_PASSWORD = "owner@salon.test", "bot@salon.test", "app-password"
chg_phone = "60125556666"
chg = svc.create_booking(
    BookingCreate(service_id=SID, customer_name="Nurul Aina", customer_phone=chg_phone,
                  booking_date=future + timedelta(days=25), start_time=time(10, 0)),
    status=BookingStatus.CONFIRMED,
)
chg_ref = str(chg.appointment_id)
# The bot's clock: earlier save_config calls moved the salon timezone off the UTC the suite started with.
chg_local = BookingService(db)._to_local_dt(chg.start_at)
chg_day, chg_time = chg_local.strftime("%a, %d %b %Y"), chg_local.strftime("%I:%M %p").lstrip("0")
new_day = future + timedelta(days=26)

fresh(chg_phone)
chg_results = []
FakeChat.script = lambda tools, prompt: str(chg_results.extend([
    tools["request_booking_change"](chg_ref, "cancel"),
    tools["request_booking_change"](chg_ref, "cancel")]))  # asked twice: one email
reply = say(chg_phone, "please cancel my booking")
assert [r["status"] for r in chg_results] == ["sent_to_owner", "sent_to_owner"], chg_results
# The customer gets the fixed "wait for Claudia" message: no live-chat queue, and the bot stays on.
expected_cancel = ai_agent.CHANGE_REQUEST_MESSAGE[("cancel", "EN")].format(
    service="Gel Extension", date=chg_local.strftime("%d %b %Y"), time=chg_time)
assert reply == ai_agent.AI_LABEL + expected_cancel, reply
assert "turn number" not in reply.lower()
assert SessionService(db).get_or_create_session(f"wa_{chg_phone}").context_data.get("live_chat_active") is not True
FakeChat.script = lambda tools, prompt: "Anything else I can help with?"
assert "Anything else" in say(chg_phone, "thanks")  # the bot still answers
assert len(sent_emails) == 1, sent_emails
subject, body = sent_emails[0]
assert subject == f"Cancellation request: Nurul Aina, {chg_day} at {chg_time}", subject
for detail in ("Name: Nurul Aina", f"Phone: {chg_phone}", "Service: Gel Extension", f"Date: {chg_day}",
               f"Time: {chg_time}", "Status: Confirmed"):
    assert detail in body, (detail, body)
db.refresh(chg)
# Saved for the MANIS Requests screen; only Claudia changes the booking itself.
assert chg.status == BookingStatus.CANCELLATION_REQUESTED
assert BookingService(db)._to_local_dt(chg.start_at) == chg_local

fresh(chg_phone)
# A reschedule needs the new date and time first.
chg_results.clear()
FakeChat.script = lambda tools, prompt: str(chg_results.append(tools["request_booking_change"](chg_ref, "reschedule"))) \
    and "Which date would you like?"
assert "Which date" in say(chg_phone, "can I move it?")
assert chg_results[-1]["status"] == "need_new_slot" and len(sent_emails) == 1, chg_results
# A taken slot offers every other free slot that day.
blocker = book("60125550000", "08:00", d=new_day, status=BookingStatus.CONFIRMED)
utc_offset = chg_local.replace(tzinfo=None) - chg.start_at.replace(tzinfo=None)  # salon clock vs stored UTC
blocker.start_at = datetime.combine(new_day, time(14, 0)) - utc_offset  # 2:00 PM salon time
blocker.end_at = blocker.start_at + timedelta(hours=2)
db.commit()
FakeChat.script = lambda tools, prompt: str(chg_results.append(
    tools["request_booking_change"](chg_ref, "reschedule", str(new_day), "14:00"))) and "That time is taken."
say(chg_phone, "2pm")
taken_res = chg_results[-1]
assert taken_res["status"] == "slot_unavailable" and taken_res["alternative_slots"]["slots"], taken_res
assert "14:00" not in taken_res["alternative_slots"]["slots"] and len(sent_emails) == 1
FakeChat.script = lambda tools, prompt: str(tools["request_booking_change"](chg_ref, "reschedule", str(new_day), "18:00"))
reply = say(chg_phone, "6pm then")
assert reply.startswith(ai_agent.AI_LABEL + "Your request to reschedule your Gel Extension booking"), reply
assert f"to {new_day.strftime('%d %b %Y')} at 6:00 PM" in reply and "turn number" not in reply.lower(), reply
subject, body = sent_emails[-1]
assert len(sent_emails) == 2 and subject.startswith("Reschedule request: Nurul Aina"), sent_emails
assert f"Requested new date and time: {new_day.strftime('%a, %d %b %Y')} at 6:00 PM" in body, body

# Someone else's booking: refused, no email.
fresh(chg_phone)
FakeChat.script = lambda tools, prompt: str(tools["request_booking_change"](foreign_ref, "cancel"))
assert "'status': 'failed'" in say(chg_phone, "cancel booking") and len(sent_emails) == 2

# The older tools email too: cancel inside 24 hours, and a reschedule request.
late = book(chg_phone, "08:00", d=future + timedelta(days=27), status=BookingStatus.CONFIRMED)
late.start_at, late.end_at = datetime.utcnow() + timedelta(hours=10), datetime.utcnow() + timedelta(hours=12)
db.commit()
fresh(chg_phone)
FakeChat.script = lambda tools, prompt: str(tools["cancel_booking"](str(late.appointment_id), True))
assert "Your request to cancel" in say(chg_phone, "cancel the late one")  # needs_owner_approval
assert len(sent_emails) == 3 and sent_emails[-1][0].startswith("Cancellation request"), sent_emails[-1]
fresh(chg_phone)
FakeChat.script = lambda tools, prompt: str(tools["request_reschedule"](chg_ref, str(new_day), "16:00"))
assert "Your request to reschedule" in say(chg_phone, "move it to 4pm")
assert len(sent_emails) == 4 and "at 4:00 PM" in sent_emails[-1][1], sent_emails[-1]

# Email not set up: nothing is sent, the owner sees a warning, and the chat still goes to Claudia.
settings.SMTP_USER = ""
fresh(chg_phone)
FakeChat.script = lambda tools, prompt: str(tools["request_booking_change"](chg_ref, "cancel"))
assert "Your request to cancel" in say(chg_phone, "cancel please") and len(sent_emails) == 4
assert any("was not emailed" in e["title"] for e in get_events()), "no warning about missing email settings"
owner_email.send_owner_email, owner_email.run_in_background = _real_send_email, _real_background
SessionService(db).clear_session(f"wa_{chg_phone}")

# Returning customer writing in Malay: no language menu, answered by the bot in Bahasa Melayu.
SessionService(db).release_idle_bot_sessions(max_idle_minutes=0)
ai_agent.usage_limiter._global_requests.clear()
FakeChat.script = lambda tools, prompt: "Baik, servis mana?"
ms_reply = say(chg_phone, "saya nak tempah lagi")
assert ms_reply == ai_agent.AI_LABEL + "Baik, servis mana?", ms_reply
assert SessionService(db).get_language(f"wa_{chg_phone}") == "MS"
SessionService(db).clear_session(f"wa_{chg_phone}")
assert say(chg_phone, "hello") == ai_agent.AI_LABEL + ai_agent.MAIN_MENU_TEXT["EN"]  # greeting -> main menu
assert ai_agent.looks_malay("boleh tukar tarikh?") and not ai_agent.looks_malay("can I change the date?")
SessionService(db).clear_session(f"wa_{chg_phone}")

# A complaint (not a cancel/reschedule) is recorded for Claudia; no live chat.
fresh(chg_phone)
FakeChat.script = escalate_script
assert say(chg_phone, "I was charged twice!") == ai_agent.AI_LABEL + ai_agent.RECORDED_MESSAGE["EN"]
SessionService(db).clear_session(f"wa_{chg_phone}")

# AI usage limits: free-tier defaults from settings; per-minute burst -> AIBusy, daily -> AILimitExceeded.
from app.services.ai_controls import AIBusy, AILimitExceeded, AIUsageLimiter  # noqa: E402

assert _real_limits == (settings.AI_GLOBAL_PER_MINUTE, settings.AI_GLOBAL_PER_DAY, settings.AI_CUSTOMER_PER_DAY)
assert (settings.AI_GLOBAL_PER_MINUTE, settings.AI_GLOBAL_PER_DAY, settings.AI_CUSTOMER_PER_DAY) == (8, 450, 40)


def _raises(limiter, key, error):
    try:
        limiter.check(key)
    except error:
        return True
    return False


lim = AIUsageLimiter(global_per_minute=2, global_per_day=100, customer_per_day=100)
lim.check("a"); lim.check("b")
assert _raises(lim, "c", AIBusy)  # 3rd message this minute
lim = AIUsageLimiter(global_per_minute=100, global_per_day=100, customer_per_day=2)
lim.check("a"); lim.check("a")
assert _raises(lim, "a", AILimitExceeded) and not _raises(lim, "b", AILimitExceeded)  # others still served
lim = AIUsageLimiter(global_per_minute=100, global_per_day=2, customer_per_day=100)
lim.check("a"); lim.check("b")
err = None
try:
    lim.check("c")
except AILimitExceeded as e:
    err = e
assert err is not None and not isinstance(err, AIBusy)
lim._day_key = "2000-01-01"  # a new salon day resets the daily counts
lim.check("c")

# Through the bot: a busy minute asks the customer to send again; no live chat.
busy_phone = "60124443333"
fresh(busy_phone)
_saved_minute = ai_agent.usage_limiter.global_per_minute
ai_agent.usage_limiter.global_per_minute = 0
FakeChat.script = lambda tools, prompt: "should not be asked"
assert say(busy_phone, "any slots tomorrow?") == ai_agent.AI_LABEL + ai_agent.BUSY_MESSAGE["EN"]
assert SessionService(db).get_or_create_session(f"wa_{busy_phone}").context_data.get("live_chat_active") is not True
ai_agent.usage_limiter.global_per_minute = _saved_minute
SessionService(db).clear_session(f"wa_{busy_phone}")

# First come, first served through the bot: customer A's pending request holds 10:00, so customer B
# is refused and shown the owner's other open slots. Nothing waits behind A.
from app.core.error_store import get_events  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

fcfs_day = future + timedelta(days=30)
_salon_tz, settings.DEFAULT_TIMEZONE = settings.DEFAULT_TIMEZONE, "UTC"  # SQLite: read slot times in UTC
first_phone, second_phone = "60135550001", "60135550002"
first_req = book(first_phone, "10:00", d=fcfs_day)  # customer A asks first (pending)
assert first_req.slot_id and "10:00" not in svc.get_available_slots(fcfs_day, SID)
fresh(second_phone)
SessionService(db).update_context(f"wa_{second_phone}", {"booking_name_given": True, "booking_phone_given": True, "booking_allergy_given": True})
SessionService(db).update_vault(f"wa_{second_phone}", {"customer_name": "Batrisya"})
captured_fcfs = {}
FakeChat.script = lambda tools, prompt: str(captured_fcfs.update(r=tools["create_booking_request"](
    "[CUSTOMER_NAME]", "[PHONE_NUMBER]", str(fcfs_day), "10:00", str(SID), "APPROVE", "ok"))) and "ok"
events_before = max([e["id"] for e in get_events()] or [0])
say(second_phone, "book 10am please")
res_b = captured_fcfs["r"]
assert res_b["status"] == "failed" and res_b["slot_taken"] is True, res_b
assert res_b["alternative_slots"]["same_day"] and "10:00" not in res_b["alternative_slots"]["slots"], res_b
assert "08:00" in res_b["alternative_slots"]["slots"] and "standby" not in res_b, res_b
assert by_phone(second_phone).count() == 0  # nothing saved for B
taken_events = [e for e in get_events(events_before) if e["kind"] == "booking"]
assert taken_events and "outcome=taken" in taken_events[-1]["detail"] and "requested_at=" in taken_events[-1]["detail"], taken_events
listed_reqs = {r["id"]: r for r in dashboard_router.list_ai_requests(db=db)["requests"]}
assert "backup_for" not in listed_reqs[str(first_req.appointment_id)]
# Approving just confirms: no one is displaced.
outbox.clear()
session_module.deliver_whatsapp = lambda target, text, image=None: outbox.append((target, text))
res = dashboard_router.approve_ai_request(first_req.appointment_id, dashboard_router.BookingReviewRequest(), db=db)
db.refresh(first_req)
assert res["status"] == "confirmed" and "displaced" not in res and first_req.status == BookingStatus.CONFIRMED
assert not [t for to, t in outbox if to.startswith(second_phone)], outbox
# Rejecting (or expiry) releases the slot for the next customer.
third_req = book(first_phone, "14:00", d=fcfs_day)
assert "14:00" not in svc.get_available_slots(fcfs_day, SID)
dashboard_router.reject_ai_request(third_req.appointment_id, dashboard_router.BookingCancellationRequest(reason="Away"), db=db)
assert "14:00" in svc.get_available_slots(fcfs_day, SID)
fourth_req = book(second_phone, "14:00", d=fcfs_day)
assert fourth_req.slot_id == third_req.slot_id and fourth_req.status == BookingStatus.PENDING
session_module.deliver_whatsapp = _real_deliver
# The database refuses a second live booking on one slot even if the app check is skipped
# (two requests landing in the same instant).
db.add(Booking(service_id=SID, slot_id=fourth_req.slot_id, start_at=fourth_req.start_at,
               end_at=fourth_req.end_at, status=BookingStatus.PENDING))
try:
    db.commit()
    raise AssertionError("two live bookings saved on one owner slot")
except IntegrityError:
    db.rollback()
# The winner's attempt is logged too.
FakeChat.script = lambda tools, prompt: str(captured_fcfs.update(r=tools["create_booking_request"](
    "[CUSTOMER_NAME]", "[PHONE_NUMBER]", str(fcfs_day), "16:00", str(SID), "APPROVE", "ok"))) and "ok"
SessionService(db).update_context(f"wa_{second_phone}", {"booking_allergy_given": True})
events_before = max([e["id"] for e in get_events()] or [0])
reply = say(second_phone, "4pm then")
assert captured_fcfs["r"]["status"] == "pending_review", captured_fcfs["r"]
assert reply == ai_agent.AI_LABEL + ai_agent.BOOKING_RECEIVED_MESSAGE["EN"], reply
assert any("outcome=won" in e["detail"] for e in get_events(events_before) if e["kind"] == "booking")
SessionService(db).clear_session(f"wa_{second_phone}")
settings.DEFAULT_TIMEZONE = _salon_tz

# booking_source: chat bookings are tagged WhatsApp (MANIS tags its own "Manual Booking").
req_day = future + timedelta(days=41)
req_phone = "60199990001"
assert book(req_phone, "08:00", d=req_day).booking_source == "WhatsApp"

# Cancel/reschedule requests are saved for the MANIS Requests screen; the booking keeps its slot.
kept = book(req_phone, "12:00", d=req_day, status=BookingStatus.CONFIRMED)
pending_one = book(req_phone, "16:00", d=req_day)
assert svc.record_change_request(pending_one, "cancel") is False  # still waiting for Claudia anyway
assert pending_one.status == BookingStatus.PENDING
assert svc.record_change_request(kept, "reschedule") is False  # no new time given
assert kept.status == BookingStatus.CONFIRMED
moved_to = req_day + timedelta(days=1)
assert svc.record_change_request(kept, "reschedule", moved_to, time(10, 0)) is True
db.refresh(kept)
assert kept.status == BookingStatus.RESCHEDULE_REQUESTED
assert local(kept.requested_start_at) == svc.tz.localize(datetime.combine(moved_to, time(10, 0)))
assert kept.requested_end_at - kept.requested_start_at == kept.end_at - kept.start_at
assert local(kept.start_at).date() == req_day and local(kept.start_at).time() == time(12, 0)
assert not svc.check_slot_available(req_day, time(12, 0), SID)  # still held
assert svc.record_change_request(kept, "cancel") is True
db.refresh(kept)
assert kept.status == BookingStatus.CANCELLATION_REQUESTED and kept.requested_start_at is None
assert not svc.check_slot_available(req_day, time(12, 0), SID)
assert kept in svc.list_active_bookings(req_phone)

# Through the chat tool: a confirmed booking's reschedule request is saved too.
chat_kept = book(rp, "10:00", d=future + timedelta(days=44), status=BookingStatus.CONFIRMED)
SessionService(db).clear_session(f"wa_{rp}")


def resched_saved(tools, prompt):
    captured["resched_saved"] = tools["request_reschedule"](
        str(chat_kept.appointment_id), str(future + timedelta(days=45)), "14:00")
    return "Claudia will review your reschedule request."


FakeChat.script = resched_saved
say(rp, "hi")
say(rp, "please move my booking")
assert captured["resched_saved"]["status"] == "sent_to_owner", captured["resched_saved"]
db.refresh(chat_kept)
assert chat_kept.status == BookingStatus.RESCHEDULE_REQUESTED
assert local(chat_kept.requested_start_at).time() == time(14, 0)
SessionService(db).clear_session(f"wa_{rp}")

# The owner's answer in MANIS reaches the customer, and reminders still go out meanwhile.
for event in ("reschedule_approved", "reschedule_declined"):
    assert mq.EVENT_STATUS[event] == BookingStatus.CONFIRMED
    for language in ("EN", "MS"):
        assert "{date}" in ai_agent.BOOKING_UPDATE_MESSAGE[(event, language)]
assert BookingStatus.RESCHEDULE_REQUESTED in reminders.REMINDED_STATUSES
assert BookingStatus.CANCELLATION_REQUESTED in reminders.REMINDED_STATUSES

print("All bot rule checks passed.")
