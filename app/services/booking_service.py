import uuid
from datetime import datetime, date, time, timedelta, timezone
from typing import List, Optional, Union
import pytz
from sqlalchemy.orm import Session
from sqlalchemy import and_, text
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.booking import (
    Booking,
    AIVerdict,
    AppointmentStatus,
    BookingStatus,
    OwnerSlot,
    DepositProof,
    Service,
    Customer,
    CustomerProfile,
    Notification,
)
from app.schemas.booking import BookingCreate

# BR-05: an unapproved request releases its slot after this long.
PENDING_HOLD_HOURS = 24
# How far ahead alternatives are searched for the next date with an open owner slot.
ALTERNATIVE_SEARCH_DAYS = 60
# A confirmed booking with an open cancel/reschedule request is still on until Claudia decides in MANIS.
REQUEST_STATUSES = (BookingStatus.CANCELLATION_REQUESTED, BookingStatus.RESCHEDULE_REQUESTED)
ACTIVE_STATUSES = (BookingStatus.CONFIRMED, BookingStatus.PENDING) + REQUEST_STATUSES
# First come, first served: a pending request holds its slot just like a confirmed booking, until
# Claudia approves or rejects it or it expires. Must match HELD_SLOT_SQL (the unique slot index).
HOLDING_STATUSES = ACTIVE_STATUSES


class BookingService:
    def __init__(self, db: Session):
        self.db = db
        self.tz = pytz.timezone(settings.DEFAULT_TIMEZONE)

    def _to_uuid(self, value: Union[str, uuid.UUID]) -> uuid.UUID:
        if isinstance(value, uuid.UUID):
            return value
        try:
            return uuid.UUID(str(value).strip())
        except ValueError as exc:
            raise ValueError(f"Invalid UUID: {value}") from exc

    def _day_bounds(self, target_date: date) -> tuple[datetime, datetime]:
        start_local = self.tz.localize(datetime.combine(target_date, time.min))
        end_local = start_local + timedelta(days=1)
        return start_local, end_local

    def _to_local_dt(self, dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return pytz.utc.localize(dt).astimezone(self.tz)
        return dt.astimezone(self.tz)

    def list_services(self, active_only: bool = True) -> List[Service]:
        """Fetch all services available for booking."""
        query = self.db.query(Service)
        if active_only:
            query = query.filter(Service.is_active == True)
        return query.all()

    def get_service_by_id(self, service_id: Union[str, uuid.UUID]) -> Optional[Service]:
        """Fetch a specific service by UUID."""
        sid = self._to_uuid(service_id)
        return self.db.query(Service).filter(Service.service_id == sid).first()

    def normalize_booking_id(self, booking_id: Union[str, uuid.UUID]) -> uuid.UUID:
        """Normalize and validate an appointment UUID."""
        return self._to_uuid(booking_id)

    def get_booking_by_id(self, booking_id: Union[str, uuid.UUID]) -> Optional[Booking]:
        """Resolve an appointment by UUID."""
        normalized = self.normalize_booking_id(booking_id)
        return self.db.query(Booking).filter(Booking.appointment_id == normalized).first()

    def _holding_bookings(self, target_date: date, exclude_booking_id=None) -> List[Booking]:
        """Bookings that keep a slot taken on this date (pending requests included)."""
        day_start, day_end = self._day_bounds(target_date)
        query = self.db.query(Booking).filter(
            Booking.start_at < day_end,
            Booking.end_at > day_start,
            Booking.status.in_(HOLDING_STATUSES),
        )
        if exclude_booking_id:
            query = query.filter(Booking.appointment_id != self._to_uuid(exclude_booking_id))
        return query.all()

    def _open_slots(
        self,
        target_date: date,
        service: Service,
        exclude_booking_id: Optional[Union[str, uuid.UUID]] = None,
    ) -> List[OwnerSlot]:
        """The owner's slots on this date that this service can still take, earliest first.

        A slot qualifies when it is active, is for this service (or any service), is at least as long
        as the service, has not started, and no held booking overlaps start .. start + duration.
        When a service-specific slot and an any-service slot share a start time, the specific one wins.
        """
        if not service or not service.is_active:
            return []
        now = datetime.now(self.tz)
        if target_date < now.date():
            return []
        rows = (
            self.db.query(OwnerSlot)
            .filter(
                OwnerSlot.slot_date == target_date,
                OwnerSlot.is_active == True,
                (OwnerSlot.service_id == None) | (OwnerSlot.service_id == service.service_id),  # noqa: E711
            )
            .order_by(OwnerSlot.start_time, OwnerSlot.service_id.is_(None))
            .all()
        )
        if not rows:
            return []
        duration = timedelta(minutes=service.duration_max)
        held = [
            (self._to_local_dt(b.start_at), self._to_local_dt(b.end_at))
            for b in self._holding_bookings(target_date, exclude_booking_id)
        ]
        open_slots: List[OwnerSlot] = []
        seen_starts = set()
        for slot in rows:
            if slot.start_time in seen_starts:
                continue
            start = self.tz.localize(datetime.combine(target_date, slot.start_time))
            end = start + duration
            if self.tz.localize(datetime.combine(target_date, slot.end_time)) < end:
                continue  # too short for this service
            if start <= now:
                continue
            if any(b_start < end and b_end > start for b_start, b_end in held):
                continue
            seen_starts.add(slot.start_time)
            open_slots.append(slot)
        return open_slots

    def get_available_slots(
        self,
        target_date: date,
        service_id: Union[str, uuid.UUID],
        exclude_booking_id: Optional[Union[str, uuid.UUID]] = None,
    ) -> List[str]:
        """Start times ("HH:MM") of the owner's open slots on this date for this service.
        Empty when the owner has opened no slot that fits, or every one is taken."""
        service = self.get_service_by_id(service_id)
        return [
            slot.start_time.strftime("%H:%M")
            for slot in self._open_slots(target_date, service, exclude_booking_id)
        ]

    def find_open_slot(
        self,
        target_date: date,
        start_time: time,
        service_id: Union[str, uuid.UUID],
        exclude_booking_id: Optional[Union[str, uuid.UUID]] = None,
    ) -> Optional[OwnerSlot]:
        """The open owner slot starting at this time, or None if there is none or it is taken."""
        service = self.get_service_by_id(service_id)
        wanted = start_time.strftime("%H:%M")
        for slot in self._open_slots(target_date, service, exclude_booking_id):
            if slot.start_time.strftime("%H:%M") == wanted:
                return slot
        return None

    def check_slot_available(
        self,
        target_date: date,
        requested_time: time,
        service_id: Union[str, uuid.UUID],
        exclude_booking_id: Optional[Union[str, uuid.UUID]] = None,
    ) -> bool:
        """Check whether a specific date and time is an open owner slot."""
        return self.find_open_slot(target_date, requested_time, service_id, exclude_booking_id) is not None

    def slot_dates(self, start: date, service_id: Union[str, uuid.UUID], days: int = ALTERNATIVE_SEARCH_DAYS) -> List[date]:
        """Dates from `start` (inclusive) on which the owner has an active slot for this service.
        Some of them may be fully taken; callers check each with get_available_slots."""
        sid = self._to_uuid(service_id)
        rows = (
            self.db.query(OwnerSlot.slot_date)
            .filter(
                OwnerSlot.slot_date >= start,
                OwnerSlot.slot_date <= start + timedelta(days=days),
                OwnerSlot.is_active == True,
                (OwnerSlot.service_id == None) | (OwnerSlot.service_id == sid),  # noqa: E711
            )
            .distinct()
            .order_by(OwnerSlot.slot_date)
            .all()
        )
        return [row[0] for row in rows]

    def find_alternative_slots(
        self,
        target_date: date,
        preferred_time: Optional[time] = None,
        service_id: Union[str, uuid.UUID] = None,
        limit: int = 3,
    ) -> List[str]:
        """The owner's open slots nearest the preferred time on the same day ("HH:MM"), else the
        first open slots on the next date that has any ("YYYY-MM-DD HH:MM"). Never invents times."""
        if service_id is None:
            first_service = self.list_services(active_only=True)
            if not first_service:
                return []
            service_id = first_service[0].service_id

        slots = self.get_available_slots(target_date, service_id)
        if not slots:
            for next_date in self.slot_dates(target_date + timedelta(days=1), service_id):
                next_slots = self.get_available_slots(next_date, service_id)
                if next_slots:
                    return [f"{next_date.strftime('%Y-%m-%d')} {s}" for s in next_slots[:limit]]
            return []

        if not preferred_time:
            return slots[:limit]

        def time_distance(slot_str: str) -> int:
            h, m = map(int, slot_str.split(":"))
            pref_min = preferred_time.hour * 60 + preferred_time.minute
            return abs(h * 60 + m - pref_min)

        return sorted(slots, key=time_distance)[:limit]

    def _slot_taken_error(self, target_date: date, start_time: time, service_id) -> ValueError:
        alternatives = self.find_alternative_slots(target_date, start_time, service_id)
        alt_msg = f" Available alternatives: {', '.join(alternatives)}" if alternatives else ""
        return ValueError(
            f"The slot {target_date} at {start_time.strftime('%H:%M')} is unavailable.{alt_msg}"
        )

    def _lock_day(self, target_date: date) -> None:
        """Serialise writes for one day so two requests cannot take the same slot (NFR-04)."""
        if self.db.bind.dialect.name == "postgresql":
            self.db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": target_date.toordinal()})

    def get_or_create_customer(self, phone: str, name: str = "") -> Customer:
        """Find a customer by WhatsApp number, creating Customer + CustomerProfile (FR-11)."""
        customer = self.db.query(Customer).filter(Customer.whatsapp_phone == phone).first()
        if not customer:
            customer = Customer(whatsapp_phone=phone, name=name or None)
            self.db.add(customer)
            self.db.flush()
        elif name and (not customer.name or customer.name == "Customer"):
            customer.name = name
        if not customer.profile:
            customer.profile = CustomerProfile(customer_id=customer.customer_id)
            self.db.flush()
        return customer

    def create_booking(
        self,
        payload: BookingCreate,
        status: BookingStatus = BookingStatus.CONFIRMED,
        replace_booking_id: Optional[Union[str, uuid.UUID]] = None,
        allergy_note: Optional[str] = None,
        customer_jid: Optional[str] = None,
    ) -> Booking:
        """
        Create and persist a new appointment.
        Raises ValueError if the time is not an open owner slot (taken, or never opened).
        """
        service = self.get_service_by_id(payload.service_id)
        if not service or not service.is_active:
            raise ValueError(f"Service with ID {payload.service_id} does not exist or is inactive.")

        slot_duration = timedelta(minutes=service.duration_max)
        start_at = self.tz.localize(datetime.combine(payload.booking_date, payload.start_time))
        end_at = start_at + slot_duration

        self._lock_day(payload.booking_date)
        phone_clean = (payload.customer_phone or "").strip()
        name_clean = (payload.customer_name or "").strip()

        customer = None
        if phone_clean:
            customer = self.get_or_create_customer(phone_clean, name_clean)
            if allergy_note:
                existing = customer.profile.allergy_alert
                if not existing or allergy_note.lower() not in existing.lower():
                    customer.profile.allergy_alert = f"{existing}; {allergy_note}" if existing else allergy_note

        previous_booking = None
        if replace_booking_id and customer:
            day_start, day_end = self._day_bounds(payload.booking_date)
            previous_booking = (
                self.db.query(Booking)
                .filter(
                    Booking.appointment_id == self._to_uuid(replace_booking_id),
                    Booking.customer_id == customer.customer_id,
                    Booking.start_at >= day_start,
                    Booking.start_at < day_end,
                    Booking.service_id == service.service_id,
                    Booking.status.in_(ACTIVE_STATUSES),
                )
                .first()
            )

        slot = self.find_open_slot(
            payload.booking_date,
            payload.start_time,
            service.service_id,
            exclude_booking_id=previous_booking.appointment_id if previous_booking else None,
        )
        if slot is None:
            self.db.rollback()
            raise self._slot_taken_error(payload.booking_date, payload.start_time, service.service_id)

        if previous_booking:
            # Released before the new row is written, so a customer may re-request the same slot.
            previous_booking.status = BookingStatus.CANCELLED
            previous_booking.cancel_reason = "Replaced by a newer request from the customer."
            self.db.flush()
        booking = Booking(
            service_id=service.service_id,
            slot_id=slot.id,
            customer_id=customer.customer_id if customer else None,
            booked_for=name_clean or None,
            customer_jid=customer_jid,
            start_at=start_at,
            end_at=end_at,
            status=status,
            booking_source="WhatsApp",
        )
        self.db.add(booking)
        try:
            self.db.commit()
        except IntegrityError:
            # Another request took this slot in the same instant (uq_appointments_slot_held).
            self.db.rollback()
            raise self._slot_taken_error(payload.booking_date, payload.start_time, service.service_id)
        self.db.refresh(booking)
        return booking

    def get_customer_booking(self, booking_id: Union[str, uuid.UUID], phone: str) -> Optional[Booking]:
        """Resolve an appointment only if it belongs to this WhatsApp number (BR-08)."""
        return (
            self.db.query(Booking)
            .join(Customer, Booking.customer_id == Customer.customer_id)
            .filter(
                Booking.appointment_id == self.normalize_booking_id(booking_id),
                Customer.whatsapp_phone == phone,
            )
            .first()
        )

    def hours_until(self, booking: Booking) -> float:
        start = self._to_local_dt(booking.start_at)
        return (start - datetime.now(self.tz)).total_seconds() / 3600

    def notify_owner(self, booking: Booking, kind: str, content: str) -> None:
        """Log an owner-facing notice; the dashboard/app reads the notifications table."""
        notif_type = kind if kind in ("reminder", "low_stock") else "reminder"
        self.db.add(
            Notification(
                customer_id=booking.customer_id,
                appointment_id=booking.appointment_id,
                type=notif_type,
                channel="push",
                scheduled_at=datetime.now(timezone.utc),
            )
        )
        self.db.commit()

    def reschedule_booking(self, booking: Booking, new_date: date, new_time: time) -> Booking:
        """Move an active booking to a new slot that passes BR-01 to BR-03 (FR-04)."""
        if booking.status not in ACTIVE_STATUSES:
            raise ValueError("Only pending or confirmed bookings can be rescheduled.")
        self._lock_day(new_date)
        slot = self.find_open_slot(new_date, new_time, booking.service_id, exclude_booking_id=booking.appointment_id)
        if slot is None:
            self.db.rollback()
            raise self._slot_taken_error(new_date, new_time, booking.service_id)
        duration = booking.end_at - booking.start_at
        new_start = self.tz.localize(datetime.combine(new_date, new_time))
        booking.start_at = new_start
        booking.end_at = new_start + duration
        booking.slot_id = slot.id
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise self._slot_taken_error(new_date, new_time, booking.service_id)
        self.db.refresh(booking)
        return booking

    def record_change_request(
        self, booking: Booking, change: str, new_date: Optional[date] = None, new_time: Optional[time] = None
    ) -> bool:
        """Save a customer's cancel/reschedule request so it shows on the MANIS Requests screen.

        Only a confirmed booking (or one that already has a request) changes; a pending one is still
        waiting for Claudia anyway. A reschedule needs the new date and time. The booking keeps its slot.
        Returns True when the request was saved.
        """
        if booking.status not in (BookingStatus.CONFIRMED,) + REQUEST_STATUSES:
            return False
        if change == "cancel":
            booking.status = BookingStatus.CANCELLATION_REQUESTED
            booking.requested_start_at = booking.requested_end_at = None
        elif change == "reschedule" and new_date and new_time:
            new_start = self.tz.localize(datetime.combine(new_date, new_time))
            booking.status = BookingStatus.RESCHEDULE_REQUESTED
            booking.requested_start_at = new_start
            booking.requested_end_at = new_start + (booking.end_at - booking.start_at)
        else:
            return False
        self.db.commit()
        self.db.refresh(booking)
        return True

    def expire_unpaid_pending(self) -> List[Booking]:
        """BR-05: cancel unpaid pending requests whose 24h hold has passed."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=PENDING_HOLD_HOURS)
        pending = (
            self.db.query(Booking)
            .filter(
                Booking.status == BookingStatus.PENDING,
                Booking.created_at < cutoff,
            )
            .all()
        )
        expired: List[Booking] = []
        for booking in pending:
            has_approved_proof = (
                self.db.query(DepositProof.id)
                .filter(
                    DepositProof.booking_id == booking.appointment_id,
                    DepositProof.status == "APPROVED",
                )
                .first()
                is not None
            )
            if not has_approved_proof:
                booking.status = BookingStatus.CANCELLED
                booking.cancel_reason = f"The request was not approved within {PENDING_HOLD_HOURS} hours."
                expired.append(booking)
        self.db.commit()
        return expired

    def set_ai_review(
        self,
        booking_id: Union[str, uuid.UUID],
        verdict: AIVerdict,
        reason: str,
        hold_hours: int = 24,
    ) -> Booking:
        """Validate pending appointment for AI review (advisory fields no longer stored on appointments)."""
        booking = self.get_booking_by_id(booking_id)
        if not booking:
            raise ValueError(f"Booking with ID {booking_id} not found.")
        if booking.status != BookingStatus.PENDING:
            raise ValueError("Only pending bookings can receive an AI review.")
        return booking

    def _overlapping(self, booking: Booking, statuses) -> List[Booking]:
        """Other bookings in `statuses` whose time overlaps this booking's, oldest request first."""
        return (
            self.db.query(Booking)
            .filter(
                Booking.appointment_id != booking.appointment_id,
                Booking.status.in_(statuses),
                Booking.start_at < booking.end_at,
                Booking.end_at > booking.start_at,
            )
            .order_by(Booking.created_at.asc())
            .all()
        )

    def confirm_pending_booking(
        self,
        booking_id: Union[str, uuid.UUID],
        reviewer: str = "dashboard",
        require_deposit: bool = True,
    ) -> Booking:
        """Confirm a pending booking. It already holds its slot (first come, first served)."""
        booking = self.get_booking_by_id(booking_id)
        if not booking:
            raise ValueError(f"Booking with ID {booking_id} not found.")
        if booking.status != BookingStatus.PENDING:
            raise ValueError("Only pending bookings can be confirmed.")
        local_start = self._to_local_dt(booking.start_at)
        if self._overlapping(booking, (BookingStatus.CONFIRMED,) + REQUEST_STATUSES):
            raise ValueError(
                f"{local_start.strftime('%d %b %Y %I:%M %p')} overlaps a booking that is already confirmed. "
                "Reject this request or move it."
            )
        if require_deposit:
            has_approved_proof = (
                self.db.query(DepositProof.id)
                .filter(
                    DepositProof.booking_id == booking.appointment_id,
                    DepositProof.status == "APPROVED",
                )
                .first()
                is not None
            )
            if not has_approved_proof:
                raise ValueError("A received deposit is required before confirmation.")
        booking.status = BookingStatus.CONFIRMED
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def reject_pending_booking(
        self,
        booking_id: Union[str, uuid.UUID],
        reason: str,
        reviewer: str = "dashboard",
    ) -> Booking:
        """Reject a pending request and release its held slot."""
        booking = self.get_booking_by_id(booking_id)
        if not booking:
            raise ValueError(f"Booking with ID {booking_id} not found.")
        if booking.status != BookingStatus.PENDING:
            raise ValueError("Only pending bookings can be rejected.")
        booking.status = BookingStatus.CANCELLED
        booking.cancel_reason = reason
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def cancel_booking(self, booking_id: Union[str, uuid.UUID]) -> Booking:
        """Cancel an existing booking."""
        booking = self.get_booking_by_id(booking_id)
        if not booking:
            raise ValueError(f"Booking with ID {booking_id} not found.")

        booking.status = BookingStatus.CANCELLED
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def list_active_bookings(self, phone: str) -> List[Booking]:
        """Query active (confirmed or pending) bookings for a customer."""
        return (
            self.db.query(Booking)
            .join(Customer, Booking.customer_id == Customer.customer_id)
            .filter(
                and_(
                    Customer.whatsapp_phone == phone,
                    Booking.status.in_(ACTIVE_STATUSES),
                )
            )
            .order_by(Booking.start_at.asc())
            .all()
        )

    def cancel_customer_booking_by_date(self, phone: str, target_date: date) -> Optional[Booking]:
        """Cancel an active booking matching customer phone and target date."""
        day_start, day_end = self._day_bounds(target_date)
        booking = (
            self.db.query(Booking)
            .join(Customer, Booking.customer_id == Customer.customer_id)
            .filter(
                and_(
                    Customer.whatsapp_phone == phone,
                    Booking.start_at >= day_start,
                    Booking.start_at < day_end,
                    Booking.status.in_(ACTIVE_STATUSES),
                )
            )
            .first()
        )
        if booking:
            booking.status = BookingStatus.CANCELLED
            self.db.commit()
            self.db.refresh(booking)
            return booking
        return None

    def cancel_booking_by_id_or_prefix(
        self, booking_id: Union[str, uuid.UUID], phone: Optional[str] = None, reason: Optional[str] = None
    ) -> Booking:
        """Cancel a booking by its UUID."""
        query = self.db.query(Booking).filter(
            Booking.appointment_id == self.normalize_booking_id(booking_id)
        )

        if phone:
            query = query.join(Customer, Booking.customer_id == Customer.customer_id).filter(
                Customer.whatsapp_phone == phone
            )

        booking = query.filter(Booking.status.in_(ACTIVE_STATUSES)).first()
        if not booking:
            raise ValueError(f"No matching active booking found for reference '{booking_id}'.")

        booking.status = BookingStatus.CANCELLED
        if reason:
            booking.cancel_reason = reason
        self.db.commit()
        self.db.refresh(booking)
        return booking

    def list_bookings(
        self,
        target_date: Optional[date] = None,
        phone: Optional[str] = None,
        limit: int = 50,
    ) -> List[Booking]:
        """Query bookings with optional filters."""
        query = self.db.query(Booking)
        if target_date:
            day_start, day_end = self._day_bounds(target_date)
            query = query.filter(Booking.start_at >= day_start, Booking.start_at < day_end)
        if phone:
            query = query.join(Customer, Booking.customer_id == Customer.customer_id).filter(
                Customer.whatsapp_phone == phone
            )
        return query.order_by(Booking.start_at.desc()).limit(limit).all()
