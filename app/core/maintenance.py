"""Periodic housekeeping for the bot (runs inside the FastAPI process)."""
import asyncio
from datetime import datetime, timedelta, timezone

from app.core.database import SessionLocal
from app.core.error_store import record_error
from app.models.booking import ChatMessage
from app.services.booking_service import BookingService
from app.services.customer_messages import booking_address
from app.services.reminders import send_due_reminders
from app.services.session_service import SessionService, send_whatsapp_text

INTERVAL_SECONDS = 300
CHAT_RETENTION_DAYS = 30  # SRS Table 3.27: ChatMessage kept 30 days


def run_maintenance_once() -> dict:
    db = SessionLocal()
    try:
        booking_svc = BookingService(db)
        # BR-05 / FR-15 step 4: cancel unpaid requests after 24h and tell the customer.
        expired = booking_svc.expire_unpaid_pending()
        for booking in expired:
            target = booking_address(booking)
            if target:
                local_start = booking_svc._to_local_dt(booking.start_at)
                send_whatsapp_text(
                    target,
                    f"Your booking request {booking.appointment_id} on {local_start.date()} at "
                    f"{local_start.strftime('%H:%M')} was cancelled because the RM15 "
                    "deposit was not received within 24 hours. You are welcome to book again.",
                )

        released = SessionService(db).release_idle_bot_sessions()
        # No reply for CHAT_IDLE_END_MINUTES: say goodbye and close the conversation (history kept).
        ended = SessionService(db).end_idle_conversations()

        # Delete chat messages older than 30 days.
        cutoff = datetime.now(timezone.utc) - timedelta(days=CHAT_RETENTION_DAYS)
        deleted = (
            db.query(ChatMessage)
            .filter(ChatMessage.created_at < cutoff)
            .delete(synchronize_session=False)
        )
        db.commit()
        return {
            "expired_bookings": len(expired),
            "released_idle_sessions": len(released),
            "ended_idle_conversations": len(ended),
            "deleted_messages": deleted,
            "deleted_sessions": 0,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


async def maintenance_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(run_maintenance_once)
        except Exception as exc:
            record_error("Maintenance job", exc, {})
        try:
            await asyncio.to_thread(send_due_reminders)
        except Exception as exc:
            record_error("Appointment reminders", exc, {})
        await asyncio.sleep(INTERVAL_SECONDS)
