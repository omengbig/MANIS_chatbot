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
    BusinessSchedule,
    DepositProof,
    Service,
    Customer,
    CustomerProfile,
    Notification,
)
from app.schemas.booking import BookingCreate

# Salon rules from the SRS (BR-01, BR-02, BR-05).
OPENING_TIME = time(8, 0)
CLOSING_TIME = time(21, 0)
MAX_BOOKINGS_PER_DAY = 5
PENDING_HOLD_HOURS = 24
# A confirmed booking with an open cancel/reschedule request is still on until Claudia decides in MANIS.
REQUEST_STATUSES = (BookingStatus.CANCELLATION_REQUESTED, BookingStatus.RESCHEDULE_REQUESTED)
ACTIVE_STATUSES = (BookingStatus.CONFIRMED, BookingStatus.PENDING) + REQUEST_STATUSES
# Only a booking Claudia has confirmed holds its slot (and counts toward the daily cap). A slot with an
# unconfirmed request is still offered; a later request for it waits behind the earlier one (a backup).
HOLDING_STATUSES = (BookingStatus.CONFIRMED,) + REQUEST_STATUSES
DISPLACED_REASON = "Another customer's earlier request for this slot was approved."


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

    def get_available_slots(
        self,
        target_date: date,
        service_id: Union[str, uuid.UUID],
        exclude_booking_id: Optional[Union[str, uuid.UUID]] = None,
    ) -> List[str]:
        """
        Calculate available time slots for a given date and service duration.
        Returns a list of formatted slot strings, e.g. ['09:00', '09:30', '14:00'].
        """
        service = self.get_service_by_id(service_id)
        if not service or not service.is_active:
            return []
        now = datetime.now(self.tz)
        if target_date < now.date():
            return []

        # 1. Check weekly business schedule for the target day of week (0=Mon, 6=Sun)
        day_of_week = target_date.weekday()
        schedule = (
            self.db.query(BusinessSchedule)
            .filter(
                and_(
                    BusinessSchedule.day_of_week == day_of_week,
                    BusinessSchedule.is_active == True,
                )
            )
            .first()
        )
        if not schedule:
            return []  # Closed on this day

        # 2. Fetch the confirmed bookings for this date (pending requests don't hold a slot)
        day_start, day_end = self._day_bounds(target_date)
        query = self.db.query(Booking).filter(
            Booking.start_at >= day_start,
            Booking.start_at < day_end,
            Booking.status.in_(HOLDING_STATUSES),
        )
        if exclude_booking_id:
            query = query.filter(Booking.appointment_id != self._to_uuid(exclude_booking_id))
        existing_bookings = query.all()
        if len(existing_bookings) >= MAX_BOOKINGS_PER_DAY:
            return []  # BR-02: day is fully booked

        # 3. Generate time intervals between schedule.start_time and schedule.end_time
        slot_duration = timedelta(minutes=service.duration_max)
        # BR-01: never outside 08:00-21:00, whatever the schedule row says
        start_dt = datetime.combine(target_date, max(schedule.start_time, OPENING_TIME))
        end_dt = datetime.combine(target_date, min(schedule.end_time, CLOSING_TIME))

        available_slots: List[str] = []
        current_dt = start_dt

        while current_dt + slot_duration <= end_dt:
            slot_start_time = current_dt.time()
            slot_end_time = (current_dt + slot_duration).time()

            # Skip slots in the past if checking for today
            if target_date == now.date() and slot_start_time <= now.time():
                current_dt += slot_duration
                continue

            # Check overlap against any existing booking
            is_conflicted = False
            for booking in existing_bookings:
                b_start = self._to_local_dt(booking.start_at).time()
                b_end = self._to_local_dt(booking.end_at).time()
                if max(slot_start_time, b_start) < min(slot_end_time, b_end):
                    is_conflicted = True
                    break

            if not is_conflicted:
                available_slots.append(slot_start_time.strftime("%H:%M"))

            current_dt += slot_duration

        return available_slots

    def check_slot_available(
        self,
        target_date: date,
        requested_time: time,
        service_id: Union[str, uuid.UUID],
        exclude_booking_id: Optional[Union[str, uuid.UUID]] = None,
    ) -> bool:
        """Check whether a specific date and time is available."""
        slots = self.get_available_slots(target_date, service_id, exclude_booking_id)
        time_str = requested_time.strftime("%H:%M")
        return time_str in slots

    def find_alternative_slots(
        self,
        target_date: date,
        preferred_time: Optional[time] = None,
        service_id: Union[str, uuid.UUID] = None,
        limit: int = 3,
    ) -> List[str]:
        """
        Suggest the closest alternative available slots on the same day (or next available day).
        """
        if service_id is None:
            first_service = self.list_services(active_only=True)
            if not first_service:
                return []
            service_id = first_service[0].service_id

        slots = self.get_available_slots(target_date, service_id)
        if not slots:
            for day_offset in range(1, 8):
                next_date = target_date + timedelta(days=day_offset)
                next_slots = self.get_available_slots(next_date, service_id)
                if next_slots:
                    return [f"{next_date.strftime('%Y-%m-%d')} {s}" for s in next_slots[:limit]]
            return []

        if not preferred_time:
            return slots[:limit]

        def time_distance(slot_str: str) -> int:
            h, m = map(int, slot_str.split(":"))
            pref_min = preferred_time.hour * 60 + preferred_time.minute
            slot_min = h * 60 + m
            return abs(slot_min - pref_min)

        sorted_slots = sorted(slots, key=time_distance)
        return sorted_slots[:limit]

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
        Raises ValueError if slot is already occupied or outside business hours.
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

        if not self.check_slot_available(
            payload.booking_date,
            payload.start_time,
            service.service_id,
            exclude_booking_id=previous_booking.appointment_id if previous_booking else None,
        ):
            self.db.rollback()
            alternatives = self.find_alternative_slots(
                payload.booking_date, payload.start_time, service.service_id
            )
            alt_msg = f" Available alternatives: {', '.join(alternatives)}" if alternatives else ""
            raise ValueError(
                f"The slot {payload.booking_date} at {payload.start_time.strftime('%H:%M')} is unavailable.{alt_msg}"
            )

        booking = Booking(
            service_id=service.service_id,
            customer_id=customer.customer_id if customer else None,
            booked_for=name_clean or None,
            customer_jid=customer_jid,
            start_at=start_at,
            end_at=end_at,
            status=status,
            booking_source="WhatsApp",
        )
        if previous_booking:
            previous_booking.status = BookingStatus.CANCELLED
            previous_booking.cancel_reason = "Replaced by a newer request from the customer."
        self.db.add(booking)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise RuntimeError("Unable to save the booking. Please try again.")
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
        if not self.check_slot_available(
            new_date, new_time, booking.service_id, exclude_booking_id=booking.appointment_id
        ):
            self.db.rollback()
            alternatives = self.find_alternative_slots(new_date, new_time, booking.service_id)
            alt_msg = f" Available alternatives: {', '.join(alternatives)}" if alternatives else ""
            raise ValueError(
                f"The slot {new_date} at {new_time.strftime('%H:%M')} is unavailable.{alt_msg}"
            )
        duration = booking.end_at - booking.start_at
        new_start = self.tz.localize(datetime.combine(new_date, new_time))
        booking.start_at = new_start
        booking.end_at = new_start + duration
        self.db.commit()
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

    def earlier_requests(self, booking: Booking) -> List[Booking]:
        """Pending requests for an overlapping time made before this one (it waits behind them)."""
        def order(b: Booking):
            created = b.created_at or datetime.max
            if created.tzinfo is not None:
                created = created.astimezone(timezone.utc).replace(tzinfo=None)
            return created, str(b.appointment_id)

        mine = order(booking)
        return [other for other in self._overlapping(booking, (BookingStatus.PENDING,)) if order(other) < mine]

    def later_requests(self, booking: Booking) -> List[Booking]:
        """Pending requests for an overlapping time made after this one (its backups)."""
        earlier = {other.appointment_id for other in self.earlier_requests(booking)}
        return [other for other in self._overlapping(booking, (BookingStatus.PENDING,))
                if other.appointment_id not in earlier]

    def confirm_pending_booking(
        self,
        booking_id: Union[str, uuid.UUID],
        reviewer: str = "dashboard",
        require_deposit: bool = True,
    ) -> Booking:
        """Confirm a pending booking (it now holds the slot). Later requests for the same time are
        cancelled and returned in `booking.displaced` so their customers can be told."""
        booking = self.get_booking_by_id(booking_id)
        if not booking:
            raise ValueError(f"Booking with ID {booking_id} not found.")
        if booking.status != BookingStatus.PENDING:
            raise ValueError("Only pending bookings can be confirmed.")
        local_start = self._to_local_dt(booking.start_at)
        if self._overlapping(booking, HOLDING_STATUSES):
            raise ValueError(
                f"{local_start.strftime('%d %b %Y %I:%M %p')} overlaps a booking that is already confirmed. "
                "Reject this request or move it."
            )
        earlier = self.earlier_requests(booking)
        if earlier:
            first = earlier[0]
            first_start = self._to_local_dt(first.start_at)
            who = first.booked_for or (first.customer.name if first.customer else None) or "another customer"
            raise ValueError(
                f"An earlier request for this slot ({who}, {first_start.strftime('%d %b %Y %I:%M %p')}) "
                "is still waiting. Approve or reject it first."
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
        displaced = self.later_requests(booking)
        booking.status = BookingStatus.CONFIRMED
        for other in displaced:
            other.status = BookingStatus.CANCELLED
            other.cancel_reason = DISPLACED_REASON
        self.db.commit()
        self.db.refresh(booking)
        booking.displaced = displaced  # not a column: read by the approve endpoint to tell those customers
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
