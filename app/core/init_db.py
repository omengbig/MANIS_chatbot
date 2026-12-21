from datetime import time
from pathlib import Path

from sqlalchemy import text

from app.core.database import engine, Base, SessionLocal
from app.core.error_store import record_error
from app.models.booking import (
    AppointmentStatus,
    BusinessSchedule,
    Service,
    Design,
    InventoryItem,
    BotConfiguration,
    FaqEntry,
)


MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase/migrations"
QUEUE_SQL = MIGRATIONS / "20261214150000_customer_message_requests.sql"
REMINDERS_SQL = MIGRATIONS / "20261214170000_appointment_reminders.sql"


def create_message_queue_table():
    """Adds the table MANIS uses to ask for customer messages, if it is missing."""
    try:
        with engine.begin() as conn:
            if conn.execute(text("SELECT to_regclass('public.customer_message_requests')")).scalar() is None:
                conn.exec_driver_sql(QUEUE_SQL.read_text(encoding="utf-8"))
    except Exception as exc:
        record_error("Customer message queue setup", exc)
        print(f"Warning: Customer message queue setup: {exc}")


def create_reminder_index():
    """Stops two running copies of the bot from both sending the same appointment reminder."""
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(REMINDERS_SQL.read_text(encoding="utf-8"))
    except Exception as exc:
        record_error("Appointment reminder setup", exc)
        print(f"Warning: Appointment reminder setup: {exc}")


def status_check_sql() -> str:
    """Replaces the appointments status check with one that allows every AppointmentStatus value."""
    values = ", ".join("'" + s.value.replace("'", "''") + "'" for s in AppointmentStatus)
    return (
        "ALTER TABLE appointments DROP CONSTRAINT IF EXISTS appointments_status_check, "
        f"ADD CONSTRAINT appointments_status_check CHECK (status IN ({values}))"
    )


def add_request_statuses():
    """Lets appointments hold Cancellation/Reschedule Requested, whether status is the enum type or
    text with a check constraint. Without this, saving a customer's change request is refused."""
    try:
        with engine.begin() as conn:
            uses_enum = conn.execute(text(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
                "AND table_name = 'appointments' AND column_name = 'status' AND udt_name = 'appointment_status'"
            )).first()
            if uses_enum:
                conn.execute(text("ALTER TYPE appointment_status ADD VALUE IF NOT EXISTS 'Cancellation Requested'"))
                conn.execute(text("ALTER TYPE appointment_status ADD VALUE IF NOT EXISTS 'Reschedule Requested'"))
            else:
                check = conn.execute(text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'public.appointments'::regclass AND conname = 'appointments_status_check'"
                )).scalar()
                if check is not None and any(s.value not in check for s in AppointmentStatus):
                    conn.execute(text(status_check_sql()))
    except Exception as exc:
        record_error("Appointment request statuses setup", exc)
        print(f"Warning: Appointment request statuses setup: {exc}")


def init_db():
    """Create missing database tables and seed initial configuration/data."""
    print("Initializing database tables...")
    tables = list(Base.metadata.sorted_tables)
    if engine.dialect.name == "postgresql":
        # Supabase exposes new tables to app users; this one is only created together with its access rules.
        tables = [t for t in tables if t.name != "customer_message_requests"]
    Base.metadata.create_all(bind=engine, tables=tables)

    # create_all never adds columns to existing tables; without this every booking query fails.
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS booked_for text"))
            conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS customer_jid text"))
            conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS cancel_reason text"))
            conn.execute(text(
                "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS booking_source text NOT NULL DEFAULT 'WhatsApp'"
            ))
            conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS requested_start_at timestamptz"))
            conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS requested_end_at timestamptz"))
        add_request_statuses()
        create_message_queue_table()
        create_reminder_index()

    # 1. Seed or update bot_configuration (structured columns + legacy config_data)
    try:
        from app.core.bot_config import load_config
        db = SessionLocal()
        try:
            row = db.query(BotConfiguration).filter(BotConfiguration.id == 1).first()
            fallback = load_config()
            fallback.pop("gemini_api_key", None)
            if not row:
                row = BotConfiguration(
                    id=1,
                    model_name=fallback.get("model_name", "gemini-3.5-flash-lite"),
                    temperature=float(fallback.get("temperature", 0.3)),
                    default_timezone=fallback.get("default_timezone", "Asia/Singapore"),
                    whatsapp_bot_enabled=bool(fallback.get("whatsapp_bot_enabled", True)),
                    receive_receipts=bool(fallback.get("receive_receipts", True)),
                    system_prompt=fallback.get("system_prompt", ""),
                    faq_context=fallback.get("faq_context", ""),
                    config_data=fallback,
                )
                db.add(row)
                db.commit()
            else:
                # Sync any unset structured columns from existing config_data
                cdata = dict(row.config_data or {})
                if row.model_name is None:
                    row.model_name = cdata.get("model_name", fallback.get("model_name"))
                if row.temperature is None:
                    row.temperature = float(cdata.get("temperature", fallback.get("temperature", 0.3)))
                if row.default_timezone is None:
                    row.default_timezone = cdata.get("default_timezone", fallback.get("default_timezone"))
                if row.system_prompt is None:
                    row.system_prompt = cdata.get("system_prompt", fallback.get("system_prompt"))
                if row.faq_context is None:
                    row.faq_context = cdata.get("faq_context", fallback.get("faq_context"))
                db.commit()
        finally:
            db.close()
    except Exception as exc:
        print(f"Warning: Bot configuration setup: {exc}")

    # 1b. Opening hours: an empty table means closed every day, so no booking is possible.
    # Default daily 08:00-21:00 (SRS BR-01, matches the FAQ); edit business_schedules rows to change.
    try:
        db = SessionLocal()
        try:
            if db.query(BusinessSchedule).count() == 0:
                for day in range(7):
                    db.add(BusinessSchedule(day_of_week=day, start_time=time(8, 0), end_time=time(21, 0)))
                db.commit()
        finally:
            db.close()
    except Exception as exc:
        print(f"Warning: Business hours setup: {exc}")

    # 2. Seed initial FaqEntry rows from bot config faq_context if empty
    try:
        db = SessionLocal()
        try:
            faq_count = db.query(FaqEntry).count()
            if faq_count == 0:
                sample_faqs = [
                    (
                        "What are your opening hours?",
                        "Appointments are between 8:00 AM and 9:00 PM, with at most 5 appointments a day.",
                    ),
                    (
                        "What is your cancellation policy?",
                        "You can cancel or reschedule through the chat. The RM15 deposit is non-refundable, "
                        "and changes less than 24 hours before the appointment need the owner's approval.",
                    ),
                    (
                        "Where are you located?",
                        "We are a home-based nail salon in Siburan, Sarawak. The exact address is shared after your booking is confirmed.",
                    ),
                    (
                        "Do you require a deposit?",
                        "Yes. An RM15 non-refundable deposit via Touch 'n Go eWallet holds your slot for 24 hours. "
                        "The owner confirms your booking once the deposit is received.",
                    ),
                    (
                        "How long does an appointment take?",
                        "Each appointment takes about 2 to 3 hours depending on the service.",
                    ),
                ]
                for q, a in sample_faqs:
                    db.add(FaqEntry(question=q, answer=a))
                db.commit()
        finally:
            db.close()
    except Exception as exc:
        print(f"Warning: FAQ initialization: {exc}")

    # 3. Seed sample designs and inventory if empty
    try:
        db = SessionLocal()
        try:
            if db.query(InventoryItem).count() == 0:
                items = [
                    InventoryItem(name="Gel Nail Polish (Base/Top)", unit="bottles", quantity=15, reorder_level=5),
                    InventoryItem(name="Cuticle Oil", unit="bottles", quantity=25, reorder_level=8),
                    InventoryItem(name="Acrylic Powder (Pink)", unit="pots", quantity=4, reorder_level=5),  # Low stock
                    InventoryItem(name="UV Lamp Bulbs", unit="pcs", quantity=10, reorder_level=4),
                ]
                db.add_all(items)
                db.commit()

            service1 = db.query(Service).first()
            if service1 and db.query(Design).count() == 0:
                designs = [
                    Design(
                        service_id=service1.service_id,
                        gel_polish_used="French Tip Minimalist",
                        colour_code="Natural Pink",
                        image_url="https://images.unsplash.com/photo-1604654894610-df63bc536371?w=500",
                        cloudinary_public_id="sample/french_tip_minimalist",
                        is_public=True,
                    ),
                    Design(
                        service_id=service1.service_id,
                        gel_polish_used="Cat Eye Velvet",
                        colour_code="Velvet Burgundy",
                        image_url="https://images.unsplash.com/photo-1632345031435-8727f6897d53?w=500",
                        cloudinary_public_id="sample/cat_eye_velvet",
                        is_public=True,
                    ),
                    Design(
                        service_id=service1.service_id,
                        gel_polish_used="Floral Pastel Art",
                        colour_code="Pastel Mix",
                        image_url="https://images.unsplash.com/photo-1519014816548-bf5fe059798b?w=500",
                        cloudinary_public_id="sample/floral_pastel_art",
                        is_public=True,
                    ),
                ]
                db.add_all(designs)
                db.commit()
        finally:
            db.close()
    except Exception as exc:
        print(f"Warning: Sample data seeding: {exc}")

    print("Database initialization complete.")


if __name__ == "__main__":
    init_db()
