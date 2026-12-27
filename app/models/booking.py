import enum
import secrets
import uuid
from datetime import datetime, timezone
from sqlalchemy import (
    Column,
    String,
    Integer,
    Boolean,
    Time,
    Date,
    DateTime,
    ForeignKey,
    Text,
    Enum,
    Float,
    Numeric,
    JSON,
    Uuid,
    CheckConstraint,
    UniqueConstraint,
    Index,
    func,
    text,
)
from sqlalchemy.orm import relationship
from app.core.database import Base


BOOKING_ID_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def generate_booking_id() -> str:
    """Generate a compact, customer-facing booking reference."""
    return "".join(secrets.choice(BOOKING_ID_ALPHABET) for _ in range(6))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class AppointmentStatus(str, enum.Enum):
    PENDING = "Pending"
    CONFIRMED = "Confirmed"
    COMPLETED = "Completed"
    CANCELLED = "Cancelled"
    # The customer asked to cancel or move a confirmed booking; the owner decides in MANIS.
    # The booking keeps its slot until then.
    CANCELLATION_REQUESTED = "Cancellation Requested"
    RESCHEDULE_REQUESTED = "Reschedule Requested"


# Backward-compat alias
BookingStatus = AppointmentStatus

# Statuses that keep an owner slot taken (mirrors HOLDING_STATUSES in booking_service).
HELD_SLOT_SQL = (
    "status IN ('Pending', 'Confirmed', 'Cancellation Requested', 'Reschedule Requested')"
)


class PaymentMethod(str, enum.Enum):
    TNG_EWALLET = "Touch n Go eWallet"
    CASH = "Cash"


class AIVerdict(str, enum.Enum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    AI_CHECK_SKIPPED = "AI_CHECK_SKIPPED"


class DepositStatus(str, enum.Enum):
    UNPAID = "UNPAID"
    RECEIVED = "RECEIVED"
    REJECTED = "REJECTED"


class BookingChannel(str, enum.Enum):
    WHATSAPP = "WHATSAPP"
    FLUTTER_APP = "FLUTTER_APP"
    ADMIN = "ADMIN"
    WEB = "WEB"


# ---------------------------------------------------------------------------
# Customer & Profile
# ---------------------------------------------------------------------------

class Customer(Base):
    """Normalised customer record — one row per unique person."""
    __tablename__ = "customers"

    customer_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    whatsapp_phone = Column(String, nullable=False, unique=True, index=True)
    name = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), default=_utcnow, nullable=False)

    profile = relationship("CustomerProfile", back_populates="customer", uselist=False, cascade="all, delete-orphan")
    appointments = relationship("Appointment", back_populates="customer")
    chat_messages = relationship("ChatMessage", back_populates="customer")
    notifications = relationship("Notification", back_populates="customer")


class CustomerProfile(Base):
    """Extended preferences / medical notes for a customer (1-to-1 with Customer)."""
    __tablename__ = "customer_profiles"

    profile_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    customer_id = Column(Uuid, ForeignKey("customers.customer_id"), nullable=False, unique=True)
    preferred_nail_shape = Column(String, nullable=True)
    allergy_alert = Column(Text, nullable=True)
    treatment_notes = Column(Text, nullable=True)

    customer = relationship("Customer", back_populates="profile")


# ---------------------------------------------------------------------------
# Service & related tables
# ---------------------------------------------------------------------------

class Service(Base):
    """Types of appointments available for booking."""
    __tablename__ = "services"
    __table_args__ = (
        CheckConstraint("price_rm > 0", name="ck_services_price_rm_positive"),
        CheckConstraint("duration_max > 0", name="ck_services_duration_max_positive"),
    )

    service_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)
    service_type = Column(String, nullable=False)
    price_rm = Column(Numeric, nullable=False)
    duration_max = Column(Integer, nullable=False)
    is_active = Column(Boolean, server_default="true", default=True, nullable=False)

    appointments = relationship("Appointment", back_populates="service")
    designs = relationship("Design", back_populates="service")
    service_item_usages = relationship("ServiceItemUsage", back_populates="service")
    sales = relationship("Sale", back_populates="service")


class Design(Base):
    """Design/style catalogue linked to a service."""
    __tablename__ = "designs"

    design_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    service_id = Column(Uuid, ForeignKey("services.service_id"), nullable=False)
    gel_polish_used = Column(String, nullable=False)
    colour_code = Column(String, nullable=False)
    add_on = Column(String, nullable=True)
    image_url = Column(Text, nullable=False)
    cloudinary_public_id = Column(Text, nullable=False)
    is_public = Column(Boolean, server_default="false", default=False, nullable=False)

    service = relationship("Service", back_populates="designs")


class InventoryItem(Base):
    """Consumable or product tracked in inventory."""
    __tablename__ = "inventory_items"
    __table_args__ = (
        CheckConstraint("quantity >= 0", name="ck_inventory_items_quantity_non_negative"),
        CheckConstraint("reorder_level >= 0", name="ck_inventory_items_reorder_level_non_negative"),
    )

    item_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)
    unit = Column(String, nullable=False)
    quantity = Column(Integer, server_default="0", default=0, nullable=False)
    reorder_level = Column(Integer, server_default="0", default=0, nullable=False)

    service_usages = relationship("ServiceItemUsage", back_populates="inventory_item")


class ServiceItemUsage(Base):
    """How much of an inventory item a service consumes."""
    __tablename__ = "service_item_usage"
    __table_args__ = (
        CheckConstraint("quantity_used > 0", name="ck_service_item_usage_quantity_used_positive"),
    )

    service_id = Column(Uuid, ForeignKey("services.service_id"), primary_key=True, nullable=False)
    item_id = Column(Uuid, ForeignKey("inventory_items.item_id"), primary_key=True, nullable=False)
    quantity_used = Column(Integer, nullable=False)

    service = relationship("Service", back_populates="service_item_usages")
    inventory_item = relationship("InventoryItem", back_populates="service_usages")


# ---------------------------------------------------------------------------
# OwnerSlot: the only times the bot may offer (set by the owner in MANIS)
# ---------------------------------------------------------------------------

class OwnerSlot(Base):
    """One bookable slot on one date. A booking starts at start_time and runs for the service's
    length, so the slot must be at least that long. service_id NULL = any service."""
    __tablename__ = "owner_slots"
    __table_args__ = (
        CheckConstraint("end_time > start_time", name="owner_slots_time_order"),
        UniqueConstraint("slot_date", "start_time", "service_id", name="owner_slots_unique_start",
                         postgresql_nulls_not_distinct=True),
        Index("ix_owner_slots_slot_date", "slot_date"),
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    slot_date = Column(Date, nullable=False)
    start_time = Column(Time, nullable=False)
    end_time = Column(Time, nullable=False)
    service_id = Column(Uuid, ForeignKey("services.service_id"), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), default=_utcnow)


# ---------------------------------------------------------------------------
# Appointment (formerly Booking)
# ---------------------------------------------------------------------------

class Appointment(Base):
    """Scheduled appointments."""
    __tablename__ = "appointments"
    __table_args__ = (
        # First come, first served: one live booking per owner slot, enforced by the database.
        Index(
            "uq_appointments_slot_held",
            "slot_id",
            unique=True,
            postgresql_where=text(HELD_SLOT_SQL),
            sqlite_where=text(HELD_SLOT_SQL),
        ),
    )

    appointment_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    customer_id = Column(Uuid, ForeignKey("customers.customer_id"), nullable=True)
    # Who the appointment is for; customer_id is the WhatsApp number that booked it (may book for others).
    booked_for = Column(String, nullable=True)
    # WhatsApp chat the booking was made in: where updates and receipts go, even after a bot restart.
    customer_jid = Column(String, nullable=True)
    cancel_reason = Column(Text, nullable=True)
    service_id = Column(Uuid, ForeignKey("services.service_id"), nullable=False)
    # The owner slot this booking took (NULL for MANIS manual bookings made outside the slots).
    slot_id = Column(Uuid, ForeignKey("owner_slots.id"), nullable=True)
    start_at = Column(DateTime(timezone=True), nullable=False)
    end_at = Column(DateTime(timezone=True), nullable=False)
    # 'WhatsApp' for bookings made in chat; MANIS saves 'Manual Booking'.
    booking_source = Column(String, nullable=False, default="WhatsApp", server_default="WhatsApp")
    # The new time asked for while the status is Reschedule Requested.
    requested_start_at = Column(DateTime(timezone=True), nullable=True)
    requested_end_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(
        Enum(
            AppointmentStatus,
            name="appointment_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        default=AppointmentStatus.PENDING,
        nullable=False,
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now(), default=_utcnow, nullable=False)

    service = relationship("Service", back_populates="appointments")
    customer = relationship("Customer", back_populates="appointments")
    deposit_proofs = relationship("DepositProof", back_populates="appointment", cascade="all, delete-orphan")
    sale = relationship("Sale", back_populates="appointment", uselist=False)
    notifications = relationship("Notification", back_populates="appointment")


# Backward-compat alias — existing code that imports `Booking` still works.
Booking = Appointment


# ---------------------------------------------------------------------------
# DepositProof (kept as-is, FK updated to appointments.appointment_id)
# ---------------------------------------------------------------------------

class DepositProof(Base):
    """Uploaded image or PDF proof awaiting admin review."""
    __tablename__ = "deposit_proofs"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    booking_id = Column(Uuid, ForeignKey("appointments.appointment_id"), nullable=False, index=True)
    file_name = Column(String(255), nullable=False)
    stored_path = Column(String(500), nullable=False)
    content_type = Column(String(100), nullable=False)
    status = Column(String(20), default="PENDING", nullable=False, index=True)
    uploaded_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    reviewed_at = Column(DateTime, nullable=True)
    ocr_date = Column(String(30), nullable=True)
    ocr_reference_id = Column(String(100), nullable=True)
    ocr_amount = Column(String(50), nullable=True)
    recipient_name = Column(String(255), nullable=True)
    ocr_text = Column(Text, nullable=True)

    appointment = relationship("Appointment", back_populates="deposit_proofs")

    @property
    def booking(self):
        return self.appointment

    @booking.setter
    def booking(self, value):
        self.appointment = value


# ---------------------------------------------------------------------------
# Sale
# ---------------------------------------------------------------------------

class Sale(Base):
    """Payment record attached to a completed appointment."""
    __tablename__ = "sales"
    __table_args__ = (
        CheckConstraint("amount_rm >= 0", name="ck_sales_amount_rm_non_negative"),
    )

    sale_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    appointment_id = Column(Uuid, ForeignKey("appointments.appointment_id"), nullable=False, unique=True)
    service_type = Column(Uuid, ForeignKey("services.service_id"), nullable=False)
    amount_rm = Column(Numeric, nullable=False)
    payment_method = Column(
        Enum(
            PaymentMethod,
            name="payment_method",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    paid_at = Column(DateTime(timezone=True), server_default=func.now(), default=_utcnow, nullable=False)

    appointment = relationship("Appointment", back_populates="sale")
    service = relationship("Service", back_populates="sales")


# ---------------------------------------------------------------------------
# Notification
# ---------------------------------------------------------------------------

class Notification(Base):
    """Reminders and alerts sent (or scheduled to be sent) to customers."""
    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint("type IN ('reminder', 'low_stock')", name="ck_notifications_type"),
        CheckConstraint("channel IN ('WhatsApp', 'push', 'email')", name="ck_notifications_channel"),
        # One 24-hour reminder per appointment time and channel, even with two copies of the bot running.
        Index(
            "uq_notifications_reminder", "appointment_id", "channel", "scheduled_at", unique=True,
            postgresql_where=text("type = 'reminder' AND channel IN ('WhatsApp', 'email')"),
            sqlite_where=text("type = 'reminder' AND channel IN ('WhatsApp', 'email')"),
        ),
    )

    notification_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    customer_id = Column(Uuid, ForeignKey("customers.customer_id"), nullable=True)
    appointment_id = Column(Uuid, ForeignKey("appointments.appointment_id"), nullable=True)
    type = Column(String, nullable=False)       # "reminder" | "low_stock"
    channel = Column(String, nullable=False)    # "WhatsApp" | "push" | "email"
    scheduled_at = Column(DateTime(timezone=True), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)

    customer = relationship("Customer", back_populates="notifications")
    appointment = relationship("Appointment", back_populates="notifications")


# ---------------------------------------------------------------------------
# CustomerMessageRequest
# ---------------------------------------------------------------------------

class CustomerMessageRequest(Base):
    """A message MANIS wants sent to a booking's customer. On Postgres the table, its checks and its access
    rules come from supabase/migrations/20261214150000_customer_message_requests.sql, not from here."""
    __tablename__ = "customer_message_requests"

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    appointment_id = Column(Uuid, ForeignKey("appointments.appointment_id", ondelete="CASCADE"), nullable=False)
    event = Column(String, nullable=False)
    receipt_png = Column(Text, nullable=True)
    status = Column(String, default="waiting", nullable=False)  # waiting | sending | sent | failed
    reason = Column(String, nullable=True)
    requested_by = Column(Uuid, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), default=_utcnow, nullable=False)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)


# ---------------------------------------------------------------------------
# ChatMessage (replaces ChatSession rows; keeps ChatSession alias)
# ---------------------------------------------------------------------------

class ChatMessage(Base):
    """Normalised per-message chat history."""
    __tablename__ = "chat_messages"
    __table_args__ = (
        CheckConstraint("sender IN ('customer', 'bot')", name="ck_chat_messages_sender"),
        CheckConstraint("feedback IN ('ok', 'wrong')", name="ck_chat_messages_feedback"),
    )

    message_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    customer_id = Column(Uuid, ForeignKey("customers.customer_id"), nullable=False)
    sender = Column(String, nullable=False)     # "customer" | "bot"
    content = Column(Text, nullable=False)
    feedback = Column(String, nullable=True)    # "ok" | "wrong"
    created_at = Column(DateTime(timezone=True), server_default=func.now(), default=_utcnow, nullable=False)

    customer = relationship("Customer", back_populates="chat_messages")


# Backward-compat alias — code that imports ChatSession still loads without error.
ChatSession = ChatMessage


# ---------------------------------------------------------------------------
# BotConfiguration (restructured + legacy config_data JSON column kept)
# ---------------------------------------------------------------------------

class BotConfiguration(Base):
    """Database-backed bot settings — structured columns + legacy JSON blob fallback."""
    __tablename__ = "bot_configuration"

    id = Column(Integer, primary_key=True, default=1)
    model_name = Column(String(100), nullable=True)
    temperature = Column(Float, nullable=True)
    default_timezone = Column(String(100), nullable=True)
    whatsapp_bot_enabled = Column(Boolean, default=True, nullable=False)
    receive_receipts = Column(Boolean, default=True, nullable=False)
    system_prompt = Column(Text, nullable=True)
    faq_context = Column(Text, nullable=True)
    # Every other setting (custom_commands, bot_trigger_prefix, ...) lives in this JSON blob.
    config_data = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


# ---------------------------------------------------------------------------
# FaqEntry
# ---------------------------------------------------------------------------

class FaqEntry(Base):
    """Frequently-asked questions stored in the database."""
    __tablename__ = "faq_entries"

    faq_id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    question = Column(Text, nullable=False)
    answer = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), default=_utcnow, onupdate=_utcnow, nullable=False)
