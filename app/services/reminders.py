"""FR-14: 24 hours before a confirmed appointment, remind the customer on WhatsApp and the owner by email."""
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.core.error_store import record_error, record_event
from app.models.booking import Booking, BookingStatus, Notification
from app.services import owner_email, session_service
from app.services.ai_agent import send_booking_message
from app.services.booking_service import BookingService
from app.services.customer_messages import booking_address

REMIND_BEFORE = timedelta(hours=24)
# Nothing went out, so the next check may try again. Any other failure is final: repeating it could
# remind someone twice.
RETRY_LATER = ("bot_off", "whatsapp_offline", "email_offline")

_reported: dict = {}  # channel -> last problem shown in Live activity, so an outage is reported once


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _report(channel: str, problem: Optional[str]) -> None:
    if problem and _reported.get(channel) != problem:
        record_event("message_out", f"Appointment reminders by {channel} are not going out: {problem}", level="warn")
    _reported[channel] = problem


# A confirmed booking is still on while a cancel or reschedule request waits for Claudia.
REMINDED_STATUSES = (
    BookingStatus.CONFIRMED, BookingStatus.CANCELLATION_REQUESTED, BookingStatus.RESCHEDULE_REQUESTED,
)

def _is_due(booking: Optional[Booking], now: datetime) -> bool:
    if not booking or booking.status not in REMINDED_STATUSES:
        return False
    start = _utc(booking.start_at)
    # Booked inside the last 24 hours: the customer has only just chosen the time.
    return now < start <= now + REMIND_BEFORE and _utc(booking.created_at) <= start - REMIND_BEFORE


def _claim(db: Session, booking: Booking, channel: str) -> Optional[uuid.UUID]:
    """Logs the reminder before it is sent, or None if it already was. The unique index decides when two
    copies of the bot try at once. The time is part of it, so a rescheduled booking is reminded again."""
    reminder_time = _utc(booking.start_at) - REMIND_BEFORE
    known = db.query(Notification.notification_id).filter(
        Notification.appointment_id == booking.appointment_id,
        Notification.type == "reminder",
        Notification.channel == channel,
        Notification.scheduled_at == reminder_time,
    )
    if known.first():
        return None
    notice = Notification(
        notification_id=uuid.uuid4(), customer_id=booking.customer_id, appointment_id=booking.appointment_id,
        type="reminder", channel=channel, scheduled_at=reminder_time,
    )
    notice_id = notice.notification_id
    db.add(notice)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return notice_id


def _email_owner(db: Session, booking: Booking) -> Optional[str]:
    start = BookingService(db)._to_local_dt(booking.start_at)
    customer = booking.customer
    name = (customer.name if customer else None) or "A customer"
    service = booking.service.name if booking.service else "Appointment"
    when = f"{start.strftime('%a, %d %b %Y')} at {start.strftime('%I:%M %p').lstrip('0')}"
    lines = ["Upcoming appointment", "", f"When: {when}", f"Service: {service}", f"Customer: {name}"]
    if booking.booked_for and booking.booked_for != name:
        lines.append(f"Booked for: {booking.booked_for}")
    if customer and customer.whatsapp_phone:
        lines.append(f"WhatsApp: {customer.whatsapp_phone}")
    return owner_email.send_owner_email(f"Reminder: {name}, {when}", "\n".join(lines) + "\n")


def _remind(db: Session, booking_id: uuid.UUID, channel: str, now: datetime,
            send: Callable[[Session, Booking], Optional[str]]) -> Optional[str]:
    """Sends one reminder if it is still due. Returns a RETRY_LATER problem, or None."""
    booking = db.get(Booking, booking_id, populate_existing=True)  # cancelled or moved since the list was read?
    if not _is_due(booking, now):
        return None
    if channel == "WhatsApp":
        target = booking_address(booking)
        problem = session_service.whatsapp_problem(target) if target else None
        if problem:
            return problem
    notice_id = _claim(db, booking, channel)
    if not notice_id:
        return None
    try:
        failure = send(db, booking)
    except Exception as exc:
        db.rollback()
        record_error("Appointment reminder", exc)
        failure = "unsure"
    notice = db.query(Notification).filter(Notification.notification_id == notice_id)
    if failure in RETRY_LATER:
        notice.delete(synchronize_session=False)
    elif not failure:
        notice.update({"sent_at": datetime.now(timezone.utc)}, synchronize_session=False)
    else:
        record_event("message_out", f"An appointment reminder by {channel} was not confirmed as sent: {failure}",
                     level="warn")
    db.commit()
    return failure if failure in RETRY_LATER else None


def send_due_reminders(now: Optional[datetime] = None) -> None:
    """Sends every reminder that is due and not yet sent. Safe to run as often as you like."""
    now = now or datetime.now(timezone.utc)
    channels = {"WhatsApp": lambda db, booking: send_booking_message(db, booking, "reminder"), "email": _email_owner}
    db = SessionLocal()
    try:
        due = [
            booking.appointment_id
            for booking in db.query(Booking)
            .filter(Booking.status.in_(REMINDED_STATUSES), Booking.start_at > now,
                    Booking.start_at <= now + REMIND_BEFORE)
            .order_by(Booking.start_at)
            if _is_due(booking, now)
        ]
        db.rollback()
        for channel, send in channels.items():
            problem = None
            if due and channel == "email" and not owner_email.email_configured():
                _report(channel, "set OWNER_EMAILS, SMTP_USER and SMTP_PASSWORD in .env")
                continue
            for booking_id in due:
                try:
                    problem = _remind(db, booking_id, channel, now, send) or problem
                except Exception as exc:  # one bad booking must not block the others
                    db.rollback()
                    record_error("Appointment reminder", exc)
                if problem == "email_offline":
                    break  # the mail server refused; don't make it time out once per booking
            if due:
                _report(channel, problem)
    finally:
        db.close()
