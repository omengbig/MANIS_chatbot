"""Sends the customer messages MANIS asks for through the customer_message_requests table.

MANIS and the bot only share the database, so the phone never needs to reach the bot. A request names a
booking, never a phone number, so it can only reach that booking's customer."""
import asyncio
import base64
import io
import logging
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from PIL import Image
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.error_store import record_error, record_event
from app.models.booking import Booking, BookingStatus, CustomerMessageRequest
from app.services import session_service
from app.services.ai_agent import AI_LABEL, send_booking_message
from app.services.booking_service import BookingService
from app.services.customer_messages import booking_address

CHECK_SECONDS = 3
EXPIRES_AFTER = timedelta(hours=24)
STUCK_AFTER = timedelta(minutes=2)  # longer than any send can take
MAX_RECEIPT_BYTES = 5 * 1024 * 1024
RECEIPT_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg"}

EVENT_STATUS = {
    "confirmed": BookingStatus.CONFIRMED,
    "rejected": BookingStatus.CANCELLED,
    "cancelled": BookingStatus.CANCELLED,
    "cancellation_approved": BookingStatus.CANCELLED,
    "cancellation_declined": BookingStatus.CONFIRMED,
    "reschedule_approved": BookingStatus.CONFIRMED,
    "reschedule_declined": BookingStatus.CONFIRMED,
}
CERTAINLY_NOT_SENT = ("bot_off", "whatsapp_offline")

# With DEBUG on, SQL is printed; the idle check would bury everything else in the bot's window.
_quiet: ContextVar[bool] = ContextVar("quiet_sql", default=False)
logging.getLogger("sqlalchemy.engine.Engine").addFilter(lambda record: not _quiet.get())


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def requester_email(db: Session, user_id: uuid.UUID) -> Optional[str]:
    """The confirmed login email of a MANIS user. An unconfirmed sign-up only claims an address."""
    return db.execute(
        text("SELECT email FROM auth.users WHERE id = :id AND email_confirmed_at IS NOT NULL"), {"id": user_id}
    ).scalar()


def _is_owner(db: Session, user_id: uuid.UUID) -> bool:
    owners = {e.strip().lower() for e in settings.OWNER_EMAILS.split(",") if e.strip()}
    return bool(owners) and (requester_email(db, user_id) or "").lower() in owners


def _receipt_image(encoded: Optional[str]) -> Optional[Tuple[bytes, str]]:
    """The picture in a receipt request and its type (image/png or image/jpeg), or None if it is
    not a valid PNG or JPEG of at most 5 MB."""
    try:
        content = base64.b64decode(encoded or "", validate=True)
        with Image.open(io.BytesIO(content)) as image:
            kind = RECEIPT_TYPES.get(image.format)
            image.verify()
    except Exception:
        return None
    return (content, kind) if kind and len(content) <= MAX_RECEIPT_BYTES else None


def _move(db: Session, request_id: uuid.UUID, old: str, new: str, **values) -> bool:
    """Changes a request only if it is still in status `old`, so two running bots can't both take it."""
    changed = (
        db.query(CustomerMessageRequest)
        .filter(CustomerMessageRequest.id == request_id, CustomerMessageRequest.status == old)
        .update({"status": new, **values}, synchronize_session=False)
    )
    db.commit()
    return changed == 1


def _finish(db: Session, request_id: uuid.UUID, old: str, failure: Optional[str]) -> None:
    done = _move(db, request_id, old, "failed" if failure else "sent", reason=failure, receipt_png=None,
                 finished_at=datetime.now(timezone.utc))
    if done and failure:
        record_event("message_out", f"A message requested in MANIS was not sent: {failure}", level="warn")


def _refusal(db: Session, request: CustomerMessageRequest, booking: Optional[Booking]) -> Optional[str]:
    """Why this request must never be sent, or None."""
    if not _is_owner(db, request.requested_by):
        return "not_owner"
    now = datetime.now(timezone.utc)
    if now - _utc(request.created_at) > EXPIRES_AFTER:
        return "expired"
    if request.event == "receipt":
        return None if _receipt_image(request.receipt_png) else "bad_receipt"
    if not booking or booking.status != EVENT_STATUS.get(request.event):
        return "outdated"  # the owner changed their mind while it waited
    return "expired" if _utc(booking.start_at) < now else None


def _process(db: Session, request_id: uuid.UUID) -> None:
    request = db.get(CustomerMessageRequest, request_id)
    if not request or request.status != "waiting":
        return
    booking = db.get(Booking, request.appointment_id)
    failure = _refusal(db, request, booking)
    target = None if failure else booking_address(booking)
    if not failure and not target:
        failure = "no_contact"
    if failure:
        _finish(db, request_id, "waiting", failure)
        return
    problem = session_service.whatsapp_problem(target)
    if problem:  # keep it waiting, and tell the owner why
        if request.reason != problem:
            _move(db, request_id, "waiting", "waiting", reason=problem)
        return

    event, receipt = request.event, _receipt_image(request.receipt_png)
    if not _move(db, request_id, "waiting", "sending", reason=None, claimed_at=datetime.now(timezone.utc)):
        return  # another copy of the bot took it
    try:
        if event == "receipt":
            local_start = BookingService(db)._to_local_dt(booking.start_at)
            caption = f"{AI_LABEL}Here is your receipt for your booking on {local_start.strftime('%d %b %Y')}. Thank you!"
            image, image_type = receipt
            failure = session_service.deliver_whatsapp(target, caption, image=image, image_type=image_type)
        else:
            # D23: a rejection tells the customer the owner's reason, which MANIS saves in
            # appointments.cancel_reason (the template falls back to "Rejected by owner.").
            reason = booking.cancel_reason if event == "rejected" else None
            failure = send_booking_message(db, booking, event, reason=reason)
    except Exception as exc:
        db.rollback()
        record_error("Customer message queue", exc)
        failure = "unsure"
    if failure in CERTAINLY_NOT_SENT:
        _move(db, request_id, "sending", "waiting", reason=failure)
    else:
        _finish(db, request_id, "sending", failure)


def process_requests_once() -> int:
    """Handles every open request. Returns how many there were."""
    db = SessionLocal()
    try:
        token = _quiet.set(True)
        try:
            open_requests = (
                db.query(CustomerMessageRequest.id, CustomerMessageRequest.status, CustomerMessageRequest.claimed_at)
                .filter(CustomerMessageRequest.status.in_(("waiting", "sending")))
                .order_by(CustomerMessageRequest.created_at)
                .limit(20)
                .all()
            )
            db.rollback()  # end the read; nothing is held between checks
        finally:
            _quiet.reset(token)
        for request_id, status, claimed_at in open_requests:
            try:
                if status == "waiting":
                    _process(db, request_id)
                elif claimed_at and datetime.now(timezone.utc) - _utc(claimed_at) > STUCK_AFTER:
                    # The bot stopped mid-send. Sending again could message the customer twice.
                    _finish(db, request_id, "sending", "unsure")
            except Exception as exc:  # one bad request must not block the others
                db.rollback()
                record_error("Customer message queue", exc)
        return len(open_requests)
    finally:
        db.close()


async def message_queue_loop() -> None:
    failing = False
    while True:
        try:
            await asyncio.to_thread(process_requests_once)
            failing = False
        except Exception as exc:
            if not failing:  # once per outage, not every 3 seconds
                record_error("Customer message queue", exc)
            failing = True
        await asyncio.sleep(30 if failing else CHECK_SECONDS)
