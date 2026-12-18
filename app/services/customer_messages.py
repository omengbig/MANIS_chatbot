"""Where to reach the customer of a booking on WhatsApp."""
import re
from typing import Optional

from app.models.booking import Booking
from app.services.pii_scrubber import PIIScrubberService
from app.services.session_service import find_session_for_booking, session_context, session_target


def whatsapp_address(raw: Optional[str]) -> Optional[str]:
    """A WhatsApp address for a saved number, internal ID (LID) or address; None if unusable."""
    value = (raw or "").strip()
    user, _, server = value.partition("@")
    if server == "lid":
        return value
    if server and server != "s.whatsapp.net":
        return None  # groups, broadcasts, newsletters
    digits = re.sub(r"\D", "", user.split(":")[0])
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0"):  # local Malaysian format: 012... -> 6012...
        digits = "6" + digits
    if len(digits) < 9:
        return None
    # Some customers were saved under WhatsApp's internal ID, which is not a phone number.
    return f"{digits}@lid" if PIIScrubberService._is_raw_lid(digits) else f"{digits}@s.whatsapp.net"


def is_ignored_contact(ignored_numbers, *contacts: Optional[str]) -> bool:
    """True if any of these numbers/addresses is on the owner's never-auto-reply list."""
    ignored = {whatsapp_address(str(n)) for n in ignored_numbers or []} - {None}
    return any(whatsapp_address(c) in ignored for c in contacts)


def booking_address(booking: Booking) -> Optional[str]:
    """The chat the booking was made in, else that chat from memory, else the customer's saved number."""
    phone = booking.customer.whatsapp_phone if booking.customer else None
    address = whatsapp_address(booking.customer_jid)
    if not address:
        session_id = find_session_for_booking(str(booking.appointment_id), phone)
        if session_id:
            address = whatsapp_address(session_target(session_id, session_context(session_id)))
    return address or whatsapp_address(phone)
