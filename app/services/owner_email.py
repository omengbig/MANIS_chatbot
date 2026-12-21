"""Plain-text email to the salon owner, sent through the SMTP account in .env."""
import smtplib
import ssl
import threading
from datetime import date, datetime, time
from email.message import EmailMessage
from typing import Callable, List, Optional

from app.core.config import settings
from app.core.error_store import record_error, record_event

TIMEOUT_SECONDS = 20


def owner_addresses() -> List[str]:
    return [e.strip() for e in settings.OWNER_EMAILS.split(",") if e.strip()]


def email_configured() -> bool:
    return bool(owner_addresses() and settings.SMTP_HOST and settings.SMTP_USER and settings.SMTP_PASSWORD)


def send_owner_email(subject: str, body: str) -> Optional[str]:
    """Returns None when sent, else why not: email_offline (certainly not sent) or unsure (the
    connection broke while sending, so it may have arrived)."""
    message = EmailMessage()
    message["Subject"] = " ".join(subject.split())  # a line break in a customer's name is not allowed in a header
    message["From"] = settings.SMTP_FROM or settings.SMTP_USER
    message["To"] = ", ".join(owner_addresses())
    message.set_content(body)

    context = ssl.create_default_context()
    server = None
    try:
        if settings.SMTP_PORT == 465:
            server = smtplib.SMTP_SSL(settings.SMTP_HOST, settings.SMTP_PORT, timeout=TIMEOUT_SECONDS, context=context)
        else:
            server = smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=TIMEOUT_SECONDS)
            server.starttls(context=context)
        server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
    except (OSError, smtplib.SMTPException) as exc:
        if server:
            server.close()
        record_error("Owner email", exc)
        return "email_offline"
    try:
        server.send_message(message)
        return None
    except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused) as exc:  # the server said no
        record_error("Owner email", exc)
        return "email_offline"
    except (OSError, smtplib.SMTPException) as exc:
        record_error("Owner email", exc)
        return "unsure"
    finally:
        server.close()


# SMTP can take up to TIMEOUT_SECONDS; the customer's WhatsApp reply must not wait for it.
# Tests replace this to send right away.
run_in_background: Callable[[Callable[[], None]], None] = (
    lambda job: threading.Thread(target=job, daemon=True).start()
)


def _when(day: date, at: time) -> str:
    return f"{day.strftime('%a, %d %b %Y')} at {at.strftime('%I:%M %p').lstrip('0')}"


def change_request_email(booking, local_start, change: str,
                         new_date: Optional[date] = None, new_time: Optional[time] = None):
    """Subject and body of the email telling the owner a customer wants to cancel or reschedule."""
    customer = booking.customer
    account_name = customer.name if customer else None
    name = booking.booked_for or account_name or "Not recorded"
    phone = (customer.whatsapp_phone if customer else None) or "Not recorded"
    service = booking.service.name if booking.service else "Appointment"
    status = getattr(booking.status, "value", booking.status)
    title = "Cancellation request" if change == "cancel" else "Reschedule request"
    lines = [f"A customer asked to {change} this booking.", "", f"Name: {name}"]
    if account_name and account_name != name:
        lines.append(f"Booked by: {account_name}")
    lines += [
        f"Phone: {phone}",
        f"Service: {service}",
        f"Date: {local_start.strftime('%a, %d %b %Y')}",
        f"Time: {local_start.strftime('%I:%M %p').lstrip('0')}",
        f"Status: {status}",
    ]
    if change == "reschedule":
        if new_date and new_time:
            lines.append(f"Requested new date and time: {_when(new_date, new_time)}")
        elif new_date:
            lines.append(f"Requested new date: {new_date.strftime('%a, %d %b %Y')}")
        else:
            lines.append("Requested new date and time: not given yet")
    lines += ["", "Reply to the customer on WhatsApp, then make the change in the MANIS app."]
    subject = f"{title}: {name}, {_when(local_start.date(), local_start.time())}"
    return subject, "\n".join(lines) + "\n"


AI_FAILURE_REASONS = {
    "timeout": "The AI did not answer in time.",
    "quota": "The Gemini free-tier quota was reached.",
    "error": "The AI failed while writing a reply.",
    "empty": "The AI returned an empty reply.",
    "daily_limit": "The salon's daily automated-message limit was reached.",
}


def ai_failure_email(reason: str, customer_name: Optional[str], customer_phone: Optional[str],
                     message: str, when: datetime):
    """Subject and body of the email telling the owner the AI could not answer a customer's message."""
    name = customer_name or "Not recorded"
    phone = customer_phone or "Not recorded"
    # The AI passed the message on (it could not answer it, or the customer asked for Claudia).
    passed_on = reason.startswith(("escalated", "customer asked"))
    if passed_on:
        why = reason.removeprefix("escalated:").strip()
        reason_line = f"The chatbot could not answer this and passed it to you: {why}"
    else:
        reason_line = AI_FAILURE_REASONS.get(reason, reason)
    lines = [
        "The chatbot could not answer this customer message, so the customer was told it is recorded.",
        "",
        f"Reason: {reason_line}",
        f"Name: {name}",
        f"Phone: {phone}",
        f"Time: {when.strftime('%a, %d %b %Y at %I:%M %p').replace(' 0', ' ')}",
        "",
        "Customer message:",
        message.strip() or "(empty)",
        "",
        "Reply to the customer on WhatsApp.",
    ]
    subject = f"{'Needs your reply' if passed_on else 'AI unavailable'}: message from {name} ({phone})"
    return subject, "\n".join(lines) + "\n"


def email_ai_failure(reason: str, customer_name: Optional[str], customer_phone: Optional[str],
                     message: str) -> bool:
    """Emails the owner about a customer message the AI could not answer, in the background.
    False if email is not set up."""
    if not email_configured():
        record_event("ai", "A customer message the AI could not answer was not emailed: set OWNER_EMAILS, "
                     "SMTP_USER and SMTP_PASSWORD in .env", level="warn")
        return False
    subject, body = ai_failure_email(reason, customer_name, customer_phone, message, datetime.now())

    def job():
        failure = send_owner_email(subject, body)  # failures are recorded by send_owner_email
        if not failure:
            record_event("ai", f"Emailed the owner: {subject}")

    run_in_background(job)
    return True


def email_change_request(booking, local_start, change: str,
                         new_date: Optional[date] = None, new_time: Optional[time] = None) -> bool:
    """Emails the owner about a cancel/reschedule request in the background. False if email is not set up."""
    if not email_configured():
        record_event("message_out", "A cancel/reschedule request was not emailed: set OWNER_EMAILS, "
                     "SMTP_USER and SMTP_PASSWORD in .env", level="warn")
        return False
    subject, body = change_request_email(booking, local_start, change, new_date, new_time)

    def job():
        failure = send_owner_email(subject, body)  # failures are recorded by send_owner_email
        if not failure:
            record_event("message_out", f"Emailed the owner: {subject}")

    run_in_background(job)
    return True
