from typing import Optional, Dict, Any
from datetime import datetime, date, timezone
import uuid
import mimetypes
from pathlib import Path
import pytz
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy import text
import httpx

from app.core.config import settings
from app.core.database import get_db
from app.core.bot_config import load_config, save_config
from app.core.error_store import get_events, get_recent_errors, record_error
from app.services.ai_agent import AI_LABEL, AIAgentService, DEFAULT_DEV_RULES, send_booking_update
from app.services.booking_service import BookingService
from app.services.customer_messages import whatsapp_address
from app.services.ocr_service import ReceiptOCRService
from app.services.session_service import SIMULATOR_PHONES, SessionService, get_simulator_inbox
from app.models.booking import (
    AIVerdict,
    Appointment,
    Booking,
    BookingStatus,
    ChatMessage,
    Customer,
    CustomerProfile,
    DepositProof,
    DepositStatus,
    Design,
    FaqEntry,
    InventoryItem,
    Notification,
    Sale,
    Service,
    ServiceItemUsage,
)
from app.schemas.booking import (
    CustomerCreate,
    CustomerProfileCreate,
    DesignCreate,
    InventoryItemCreate,
    SaleCreate,
    NotificationCreate,
    FaqEntryCreate,
)

router = APIRouter(prefix="/dashboard", tags=["Dashboard & Bot Management"])


# ─── Pydantic Schemas ───────────────────────────────────────────────

class ConfigUpdateRequest(BaseModel):
    model_name: Optional[str] = Field(None, description="Gemini model name")
    temperature: Optional[float] = Field(None, ge=0.0, le=1.0, description="Sampling temperature")
    default_timezone: Optional[str] = Field(None, description="Default IANA timezone")
    bot_trigger_prefix: Optional[str] = Field(None, description="Legacy: no longer required to reach the bot")
    whatsapp_bot_enabled: Optional[bool] = Field(
        None,
        description="Temporarily enable or disable WhatsApp bot processing",
    )
    system_prompt: Optional[str] = Field(None, description="System instructions for the AI bot")
    faq_context: Optional[str] = Field(None, description="FAQ and business knowledge context")
    ignored_numbers: Optional[list[str]] = Field(
        None,
        description="WhatsApp numbers the bot never replies to",
    )
    receive_receipts: Optional[bool] = Field(
        None,
        description="Allow customers to upload deposit receipts",
    )
    night_booking_cutoff: Optional[bool] = Field(
        None,
        description="Refuse new booking requests after 9 PM",
    )
    custom_commands: Optional[list[Dict[str, str]]] = Field(
        None,
        description="Customer-facing slash commands and their responses",
    )
    deposit_instructions: Optional[str] = Field(None, description="RM15 deposit / Touch 'n Go instructions sent after a booking request")
    social_links: Optional[str] = Field(None, description="Owner TikTok/Instagram links shown with the service menu")
    dev_rules: Optional[str] = Field(None, description="Developer rules override; empty string resets to the built-in default")


class TestChatRequest(BaseModel):
    message: str = Field(..., example="What appointments are open tomorrow?")
    session_id: str = Field("admin_preview_user", example="admin_preview_user")
    simulated_phone: Optional[str] = Field(None, description="One of /simulator-users; chat as that WhatsApp customer")
    ocr_context: Optional[Dict[str, Optional[str]]] = Field(
        None,
        description="Extracted receipt text and fields from an attached image or PDF",
    )
    ocr_file_name: Optional[str] = Field(None, max_length=255)


class ClearSessionRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64)


class BookingReviewRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=500)
    reviewer: str = Field("dashboard", min_length=1, max_length=120)


class BookingCancellationRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)
    reviewer: str = Field("dashboard", min_length=1, max_length=120)


class MessageFeedbackRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64)
    message_index: int = Field(..., ge=0)
    reason: Optional[str] = Field(None, max_length=500)
    reviewer: str = Field("dashboard", min_length=1, max_length=120)


# ─── Configuration Endpoints ────────────────────────────────────────

@router.get("/config", summary="Get current bot configuration")
def get_configuration(db: Session = Depends(get_db)):
    """Retrieve current dynamic bot settings."""
    cfg = load_config(db)
    api_key = settings.GEMINI_API_KEY or ""

    return {
        "config": cfg,
        "masked_api_key": _mask_api_key(api_key),
        "has_api_key": bool(api_key),
        "default_dev_rules": DEFAULT_DEV_RULES,
    }


@router.post("/config", summary="Update bot configuration")
def update_configuration(payload: ConfigUpdateRequest, db: Session = Depends(get_db)):
    """Save new bot settings and sync runtime settings."""
    data_to_update = {k: v for k, v in payload.model_dump().items() if v is not None}
    if "ignored_numbers" in data_to_update:
        numbers = [n.strip() for n in data_to_update["ignored_numbers"] if n.strip()]
        invalid = [n for n in numbers if not whatsapp_address(n)]
        if invalid:
            raise HTTPException(status_code=422, detail=f"Not a valid phone number: {', '.join(invalid)}")
        data_to_update["ignored_numbers"] = list(dict.fromkeys(numbers))
    try:
        updated = save_config(data_to_update, db=db)
    except Exception as exc:
        # Return the cause as JSON (shown in the dashboard toast and the Errors list)
        # instead of a bare "Internal Server Error".
        record_error("Save bot configuration", exc, {"fields": sorted(data_to_update)})
        detail = " ".join(str(exc).split())[:300]
        raise HTTPException(
            status_code=500,
            detail=f"Could not save settings ({type(exc).__name__}): {detail}",
        ) from exc
    if "whatsapp_bot_enabled" in data_to_update:
        bridge_url = f"{settings.WA_BRIDGE_URL.rstrip('/')}/bot-state"
        try:
            httpx.post(
                bridge_url,
                json={"enabled": bool(data_to_update["whatsapp_bot_enabled"])},
                timeout=3.0,
            ).raise_for_status()
        except Exception as exc:
            record_error(
                "WhatsApp bot state update",
                exc,
                {"enabled": bool(data_to_update["whatsapp_bot_enabled"])},
            )
    return {
        "status": "success",
        "message": "Configuration updated successfully.",
        "config": updated,
    }


def _mask_api_key(api_key: Optional[str]) -> str:
    return "********" if api_key else ""


def _notify_booking_customer(booking: Booking, text: str) -> bool:
    """Automated bot message to the customer, so it carries the AI label (FR-AI-03)."""
    from app.services.customer_messages import booking_address
    from app.services.session_service import send_whatsapp_text

    target = booking_address(booking)
    return bool(target) and send_whatsapp_text(target, f"{AI_LABEL}{text}")


def _confirm_with_deposit(db: Session, booking: Booking, reviewer: str) -> Booking:
    """FR-15 / BR-04: recording the deposit is what confirms a pending booking."""
    if booking.status == BookingStatus.CANCELLED:
        raise ValueError("This booking was cancelled or its 24-hour hold expired. Ask the customer to book again.")
    if booking.status == BookingStatus.PENDING:
        booking.status = BookingStatus.CONFIRMED
    db.commit()
    db.refresh(booking)
    return booking


def _local_dt(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    tz = pytz.timezone(settings.DEFAULT_TIMEZONE)
    if dt.tzinfo is None:
        return pytz.utc.localize(dt).astimezone(tz)
    return dt.astimezone(tz)


# ─── WhatsApp Bridge Relay Endpoints ────────────────────────────────

@router.get("/whatsapp/status", summary="Get WhatsApp connection status from bridge")
async def get_whatsapp_status():
    """Fetch live status from the Node.js Baileys bridge."""
    bridge_url = f"{settings.WA_BRIDGE_URL.rstrip('/')}/status"
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(bridge_url)
            if resp.status_code == 200:
                return resp.json()
            return {"status": "error", "message": f"Bridge returned status {resp.status_code}"}
    except Exception as e:
        return {
            "status": "offline",
            "message": "WhatsApp Bridge service is offline or unreachable.",
            "bridge_url": settings.WA_BRIDGE_URL,
            "error": str(e),
        }


@router.get("/whatsapp/qr", summary="Get latest QR code from bridge")
async def get_whatsapp_qr():
    """Fetch current QR code string and connection state."""
    bridge_url = f"{settings.WA_BRIDGE_URL.rstrip('/')}/qr"
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(bridge_url)
            if resp.status_code == 200:
                return resp.json()
            return {"status": "error", "qr": None}
    except Exception as e:
        return {"status": "offline", "qr": None, "error": str(e)}


@router.post("/whatsapp/restart", summary="Trigger bridge reconnect/restart")
async def restart_whatsapp():
    """Trigger WhatsApp socket restart on the bridge."""
    bridge_url = f"{settings.WA_BRIDGE_URL.rstrip('/')}/restart"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(bridge_url)
            return resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to communicate with bridge: {e}")


@router.post("/whatsapp/logout", summary="Logout current WhatsApp session")
async def logout_whatsapp():
    """Clear credentials and logout from WhatsApp."""
    bridge_url = f"{settings.WA_BRIDGE_URL.rstrip('/')}/logout"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(bridge_url)
            return resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to communicate with bridge: {e}")


# ─── Test Chat / AI Simulator ───────────────────────────────────────

@router.get("/simulator-users", summary="Dummy WhatsApp numbers for the bot simulator")
def get_simulator_users():
    return {"phones": list(SIMULATOR_PHONES)}


@router.get("/simulator-inbox", summary="Messages the bot pushed to test customers")
def get_simulator_messages(after: int = 0):
    """Turn-arrived notices, booking updates and owner replies sent to dummy numbers after id `after`."""
    all_messages = get_simulator_inbox(0)
    # last_id lets the dashboard notice a backend restart (ids start over).
    return {"messages": [m for m in all_messages if m["id"] > after],
            "last_id": all_messages[-1]["id"] if all_messages else 0}


@router.post("/test-chat", summary="Test message directly in dashboard")
def test_chat_with_agent(payload: TestChatRequest, db: Session = Depends(get_db)):
    """Simulates a user message turn and returns Gemini's direct response."""
    try:
        agent = AIAgentService(db)
        incoming_text = payload.message
        if payload.ocr_context:
            extracted = payload.ocr_context
            ocr_details = [
                f"Attached file: {payload.ocr_file_name or 'receipt'}",
                f"Receipt date and time: {extracted.get('ocr_date') or 'Not detected'}",
                f"Reference ID: {extracted.get('ocr_reference_id') or 'Not detected'}",
                f"Amount: {extracted.get('ocr_amount') or 'Not detected'}",
                f"Recipient: {extracted.get('recipient_name') or 'Not detected'}",
                "OCR text:",
                extracted.get("ocr_text") or "No text was extracted.",
            ]
            incoming_text = (
                "The user attached a receipt document. Use the extracted OCR "
                "content below as authoritative document context.\n\n"
                + "\n".join(ocr_details)
                + "\n\nUser message: "
                + payload.message
            )
        session_id, phone = payload.session_id, None
        if payload.simulated_phone:
            # Only the fixed dummy numbers: simulating a real number would expose that customer's bookings.
            if payload.simulated_phone not in SIMULATOR_PHONES:
                raise HTTPException(status_code=400, detail="Unknown simulated user.")
            phone = payload.simulated_phone
            session_id = f"wa_{phone}"  # same session/customer mapping as a real WhatsApp chat
        reply = agent.process_message(
            session_id=session_id,
            incoming_text=incoming_text,
            # Test customers use the WhatsApp channel so queue turns and booking updates reach them
            # (send_whatsapp_text diverts dummy numbers to the test inbox).
            channel="WHATSAPP" if phone else "ADMIN_DASHBOARD",
            customer_phone=phone,
        )
        return {
            "status": "success",
            "reply": reply,
            "session_id": session_id,
            "debug": agent.last_debug,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/database-status", summary="Check database connectivity")
def get_database_status(db: Session = Depends(get_db)):
    """Run a live database query and return safe connection diagnostics."""
    try:
        db.execute(text("SELECT 1"))
        return {
            "status": "connected",
            "database_type": "sqlite" if db.bind.dialect.name == "sqlite" else db.bind.dialect.name,
            "database_name": db.bind.url.database,
        }
    except Exception as e:
        db.rollback()
        return {
            "status": "disconnected",
            "message": "Database query failed.",
            "error": str(e),
        }


@router.get("/activity", summary="Live backend activity feed")
def get_dashboard_activity(after: int = 0):
    """Messages, AI steps, API requests and errors newer than event id `after` (in memory only)."""
    events = get_events(0)
    return {"events": [e for e in events if e["id"] > after], "last_id": events[-1]["id"] if events else 0}


@router.get("/errors", summary="Get recent application errors")
def get_dashboard_errors():
    """Return recent errors for the local dashboard."""
    return {"errors": get_recent_errors()}


@router.post("/ocr/test", summary="Extract OCR data from an uploaded test file")
async def test_ocr_upload(file: UploadFile = File(...)):
    """Run receipt OCR without storing or attaching the file to a booking."""
    allowed_types = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
    content_type = file.content_type or mimetypes.guess_type(file.filename or "")[0]
    guessed_type = mimetypes.guess_type(file.filename or "")[0]
    if content_type not in allowed_types and guessed_type in allowed_types:
        content_type = guessed_type
    if content_type not in allowed_types:
        raise HTTPException(
            status_code=400,
            detail="Only PDF, JPEG, PNG, and WebP files are accepted.",
        )

    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File must be 10 MB or smaller.")

    extracted = ReceiptOCRService().extract(content, content_type)
    return {
        "status": "success",
        "file_name": file.filename or "uploaded-file",
        "content_type": content_type,
        "size_bytes": len(content),
        "extracted": extracted,
    }


@router.get("/deposit-proofs", summary="List deposit proofs awaiting review")
def list_deposit_proofs(db: Session = Depends(get_db)):
    proofs = (
        db.query(DepositProof)
        .join(Booking)
        .order_by(DepositProof.uploaded_at.desc())
        .limit(100)
        .all()
    )
    return {
        "proofs": [
            {
                "id": proof.id,
                "booking_id": str(proof.booking_id),
                "file_name": proof.file_name,
                "content_type": proof.content_type,
                "status": proof.status,
                "uploaded_at": proof.uploaded_at.isoformat(),
                "customer_name": proof.booking.customer.name if proof.booking and proof.booking.customer else None,
                "customer_phone": proof.booking.customer.whatsapp_phone if proof.booking and proof.booking.customer else None,
                "booking_date": str(_local_dt(proof.booking.start_at).date()) if proof.booking else None,
                "start_time": _local_dt(proof.booking.start_at).strftime("%H:%M") if proof.booking else None,
                "view_url": f"/api/v1/dashboard/deposit-proofs/{proof.id}/file",
                "ocr_date": proof.ocr_date,
                "ocr_reference_id": proof.ocr_reference_id,
                "ocr_amount": proof.ocr_amount,
                "recipient_name": proof.recipient_name,
                "ocr_text": proof.ocr_text,
            }
            for proof in proofs
        ]
    }


@router.get("/ai-requests", summary="List pending AI booking requests")
def list_ai_requests(db: Session = Depends(get_db)):
    """Return pending requests."""
    bookings = (
        db.query(Booking)
        .filter(Booking.status == BookingStatus.PENDING)
        .order_by(Booking.created_at.asc())
        .limit(100)
        .all()
    )
    requests = []
    svc = BookingService(db)
    for booking in bookings:
        local_start = _local_dt(booking.start_at)
        local_end = _local_dt(booking.end_at)
        earlier = svc.earlier_requests(booking)
        backup_for = None
        if earlier:  # a later request for the same time: it waits behind the first one
            first_start = _local_dt(earlier[0].start_at)
            backup_for = {
                "id": str(earlier[0].appointment_id),
                "booked_for": earlier[0].booked_for or (earlier[0].customer.name if earlier[0].customer else None),
                "booking_date": str(first_start.date()),
                "start_time": first_start.strftime("%H:%M"),
            }
        requests.append({
            "backup_for": backup_for,
            # From the booking's allergy question (customer_profiles.allergy_alert): for Claudia only.
            "allergy_alert": (booking.customer.profile.allergy_alert
                              if booking.customer and booking.customer.profile else None),
            "id": str(booking.appointment_id),
            "customer_name": booking.customer.name if booking.customer else None,
            "booked_for": booking.booked_for,
            "customer_phone": booking.customer.whatsapp_phone if booking.customer else None,
            "booking_date": str(local_start.date()),
            "start_time": local_start.strftime("%H:%M"),
            "status": booking.status.value,
            "service_name": booking.service.name if booking.service else None,
            "end_time": local_end.strftime("%H:%M"),
            "receipt_status": (
                max(booking.deposit_proofs, key=lambda p: p.uploaded_at).status
                if booking.deposit_proofs
                else None
            ),
        })
    return {"requests": requests}


@router.post("/ai-requests/{booking_id}/approve", summary="Approve an AI booking request")
def approve_ai_request(
    booking_id: uuid.UUID,
    payload: BookingReviewRequest,
    db: Session = Depends(get_db),
):
    """Owner approval confirms the request and blocks the slot; no deposit step (BR-04)."""
    booking = db.query(Booking).filter(Booking.appointment_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found.")
    try:
        booking = BookingService(db).confirm_pending_booking(
            booking_id,
            reviewer=payload.reviewer,
            require_deposit=False,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    displaced = list(getattr(booking, "displaced", []) or [])
    notification_sent = send_booking_update(db, booking, "confirmed")
    # Backup requests for the same time were cancelled: ask those customers to pick another slot.
    for other in displaced:
        send_booking_update(db, other, "displaced")
    return {
        "status": "confirmed",
        "booking_id": str(booking.appointment_id),
        "notification": "sent" if notification_sent else "failed",
        "displaced": len(displaced),
    }


@router.post("/ai-requests/{booking_id}/reject", summary="Reject an AI booking request")
def reject_ai_request(
    booking_id: uuid.UUID,
    payload: BookingCancellationRequest,
    db: Session = Depends(get_db),
):
    reason = payload.reason or "Rejected by owner."
    try:
        booking = BookingService(db).reject_pending_booking(
            booking_id,
            reason=reason,
            reviewer=payload.reviewer,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    notification_sent = send_booking_update(db, booking, "rejected", reason=payload.reason)
    return {
        "status": "rejected",
        "booking_id": str(booking.appointment_id),
        "notification": "sent" if notification_sent else "failed",
    }


@router.post("/ai-requests/{booking_id}/override", summary="Override an AI booking verdict")
def override_ai_request(
    booking_id: uuid.UUID,
    payload: BookingReviewRequest,
    db: Session = Depends(get_db),
):
    booking = db.query(Booking).filter(Booking.appointment_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found.")
    if booking.status != BookingStatus.PENDING:
        raise HTTPException(status_code=409, detail="Only pending bookings can be overridden.")
    return {"status": "overridden", "booking_id": str(booking.appointment_id)}


@router.post("/chat-messages/feedback", summary="Mark an AI reply as wrong")
def mark_chat_message_wrong(
    payload: MessageFeedbackRequest,
    db: Session = Depends(get_db),
):
    try:
        SessionService(db).mark_message_wrong(
            payload.session_id,
            payload.message_index,
            reviewer=payload.reviewer,
            reason=payload.reason,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "recorded", "feedback": "WRONG"}


@router.get("/deposit-proofs/{proof_id}/file", summary="View a deposit proof")
def view_deposit_proof(proof_id: str, db: Session = Depends(get_db)):
    proof = db.query(DepositProof).filter(DepositProof.id == proof_id).first()
    if not proof or not proof.stored_path:
        raise HTTPException(status_code=404, detail="Deposit proof not found.")
    if proof.stored_path.startswith("local:"):
        local_path = Path(proof.stored_path.removeprefix("local:"))
        if not local_path.is_file():
            raise HTTPException(status_code=404, detail="Deposit proof file not found.")
        return FileResponse(
            path=str(local_path),
            media_type=proof.content_type,
            filename=proof.file_name,
        )
    return RedirectResponse(proof.stored_path)


@router.post("/deposit-proofs/{proof_id}/approve", summary="Approve a deposit proof")
def approve_deposit_proof(proof_id: str, db: Session = Depends(get_db)):
    proof = db.query(DepositProof).filter(DepositProof.id == proof_id).first()
    if not proof:
        raise HTTPException(status_code=404, detail="Deposit proof not found.")
    if proof.status != "PENDING":
        raise HTTPException(status_code=409, detail="This deposit proof has already been reviewed.")

    try:
        booking = _confirm_with_deposit(db, proof.booking, reviewer="dashboard")
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    proof.status = "APPROVED"
    proof.reviewed_at = datetime.utcnow()
    db.commit()

    local_start = _local_dt(booking.start_at)
    sent = _notify_booking_customer(
        booking,
        (
            f"Your RM15 deposit has been received. Your booking on {local_start.date()} at "
            f"{local_start.strftime('%H:%M')} (ID {booking.appointment_id}) is confirmed. See you then!"
        ),
    )
    if not sent:
        return {
            "status": "approved",
            "booking_id": str(proof.booking_id),
            "notification": "failed",
            "message": "Booking approved, but the WhatsApp notification could not be sent.",
        }

    return {"status": "approved", "booking_id": str(proof.booking_id)}


@router.post("/deposit-proofs/{proof_id}/reject", summary="Reject a deposit proof")
def reject_deposit_proof(proof_id: str, db: Session = Depends(get_db)):
    proof = db.query(DepositProof).filter(DepositProof.id == proof_id).first()
    if not proof:
        raise HTTPException(status_code=404, detail="Deposit proof not found.")
    if proof.status != "PENDING":
        raise HTTPException(status_code=409, detail="This deposit proof has already been reviewed.")

    proof.status = "REJECTED"
    proof.reviewed_at = datetime.utcnow()
    # The booking stays Pending (and holds its slot) until a valid receipt or the 24h expiry.
    db.commit()

    local_start = _local_dt(proof.booking.start_at)
    sent = _notify_booking_customer(
        proof.booking,
        (
            f"Your RM15 deposit receipt for the booking on "
            f"{local_start.date()} at {local_start.strftime('%H:%M')} "
            "could not be verified. Please send a valid payment receipt within the 24-hour hold."
        ),
    )
    if not sent:
        return {
            "status": "rejected",
            "booking_id": str(proof.booking_id),
            "notification": "failed",
        }
    return {"status": "rejected", "booking_id": str(proof.booking_id), "notification": "sent"}


@router.post("/clear-session", summary="Clear a chat session")
def clear_dashboard_session(payload: ClearSessionRequest, db: Session = Depends(get_db)):
    """Delete all saved messages and temporary context for a chat session."""
    try:
        SessionService(db).clear_session(payload.session_id, delete_row=True)
        return {
            "status": "success",
            "message": "Session history and temporary data cleared.",
            "session_id": payload.session_id,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unable to clear session: {e}")


# ─── Statistics & Overview ──────────────────────────────────────────

# ─── Statistics & Overview ──────────────────────────────────────────

@router.get("/bot-queue", summary="List the active bot queue")
def list_bot_queue(db: Session = Depends(get_db)):
    """Return bot sessions waiting for or currently holding the bot slot."""
    from app.services.session_service import _SESSION_STATE_LOCK, _SESSION_CONTEXTS, _SESSION_CHANNELS

    queue = []
    with _SESSION_STATE_LOCK:
        for sid, context in _SESSION_CONTEXTS.items():
            number = context.get("bot_queue_number")
            if isinstance(number, int):
                vault = context.get("pii_vault") or {}
                queue.append({
                    "session_id": sid,
                    "customer_phone": vault.get("customer_phone"),
                    "channel": _SESSION_CHANNELS.get(sid, "WHATSAPP"),
                    "queue_number": number,
                    "current_number": context.get("bot_queue_current_number"),
                    "active": context.get("bot_queue_active") is True,
                    "language": context.get("language"),
                })
    queue.sort(key=lambda item: item["queue_number"])
    active_numbers = [item["queue_number"] for item in queue if item["active"]]
    current_number = min(active_numbers) if active_numbers else None
    return {"queue": queue, "current_number": current_number}


@router.get("/live-chats", summary="List active live chat handoffs")
def list_live_chats(db: Session = Depends(get_db)):
    """Return customer sessions where the AI has been paused for a real agent."""
    from app.services.session_service import _SESSION_STATE_LOCK, _SESSION_CONTEXTS, _SESSION_CHANNELS

    live_chats = []
    with _SESSION_STATE_LOCK:
        for sid, context in _SESSION_CONTEXTS.items():
            if context.get("live_chat_active") is True:
                vault = context.get("pii_vault") or {}
                live_chats.append({
                    "session_id": sid,
                    "customer_phone": vault.get("customer_phone"),
                    "requested_at": context.get("live_chat_requested_at"),
                    "channel": _SESSION_CHANNELS.get(sid, "WHATSAPP"),
                    "queue_number": context.get("live_chat_queue_number"),
                    "current_number": context.get("live_chat_current_number"),
                    "language": context.get("language"),
                })
    live_chats.sort(
        key=lambda item: item["requested_at"] or "",
        reverse=True,
    )
    return {"live_chats": live_chats}


@router.post("/bot-queue/{session_id}/release", summary="Release a session from the bot queue")
def release_bot_queue_session(session_id: str, db: Session = Depends(get_db)):
    """Release a customer session from the bot queue and notify the next waiting customer."""
    session_service = SessionService(db)
    next_number = session_service.release_bot_queue(session_id)
    return {
        "status": "released",
        "session_id": session_id,
        "current_number": next_number,
    }


@router.post("/live-chats/{session_id}/close", summary="End a live chat handoff")
def close_live_chat(session_id: str, db: Session = Depends(get_db)):
    """Resume AI handling for a customer session and notify the next waiting customer."""
    from app.services.session_service import (
        _SESSION_STATE_LOCK,
        _SESSION_CONTEXTS,
        _SESSION_CHANNELS,
        send_whatsapp_text,
        session_target,
    )

    with _SESSION_STATE_LOCK:
        context = _SESSION_CONTEXTS.get(session_id)
        if not context:
            raise HTTPException(status_code=404, detail="Chat session not found.")
        context["live_chat_active"] = False
        context["live_chat_closed_at"] = datetime.utcnow().isoformat()
        chan = _SESSION_CHANNELS.get(session_id, "WHATSAPP")
        lang = context.get("language") or "EN"
        target = session_target(session_id, context)

        active_numbers = []
        for q_ctx in _SESSION_CONTEXTS.values():
            number = q_ctx.get("live_chat_queue_number")
            if q_ctx.get("live_chat_active") is True and isinstance(number, int):
                active_numbers.append(number)
        current_number = min(active_numbers) if active_numbers else None
        next_sid = None
        next_ctx = None
        if current_number is not None:
            for q_sid, q_ctx in _SESSION_CONTEXTS.items():
                if q_ctx.get("live_chat_active") is True:
                    q_ctx["live_chat_current_number"] = current_number
                    if q_ctx.get("live_chat_queue_number") == current_number:
                        next_sid = q_sid
                        next_ctx = dict(q_ctx)

    end_msg = (
        "Sesi sembang langsung anda telah selesai. Pembantu AI kini aktif semula untuk membantu anda."
        if lang == "MS"
        else "Your live chat session has ended. The AI assistant is now resumed to assist you."
    )
    if chan == "WHATSAPP" and target:
        send_whatsapp_text(target, end_msg)

    if next_sid is not None and next_ctx is not None:
        SessionService(db).notify_turn(
            next_sid,
            _SESSION_CHANNELS.get(next_sid, "WHATSAPP"),
            next_ctx,
            "live_chat",
        )

    return {"status": "closed", "session_id": session_id}


@router.get("/stats", summary="Overview metrics and recent bookings")
def get_dashboard_stats(db: Session = Depends(get_db)):
    """Aggregates booking metrics, customer counts, inventory status, and sales."""
    booking_svc = BookingService(db)
    day_start, day_end = booking_svc._day_bounds(date.today())
    total_bookings = db.query(Booking).count()
    confirmed = db.query(Booking).filter(Booking.status == BookingStatus.CONFIRMED).count()
    pending = db.query(Booking).filter(Booking.status == BookingStatus.PENDING).count()
    today_count = db.query(Booking).filter(Booking.start_at >= day_start, Booking.start_at < day_end).count()

    total_customers = db.query(Customer).count()
    total_sales = db.query(Sale).count()
    total_revenue_rm = 0.0
    for s in db.query(Sale).all():
        total_revenue_rm += float(s.amount_rm or 0.0)

    # Low stock items: quantity <= reorder_level
    low_stock_items = (
        db.query(InventoryItem)
        .filter(InventoryItem.quantity <= InventoryItem.reorder_level)
        .count()
    )

    recent = (
        db.query(Booking)
        .order_by(Booking.created_at.desc())
        .limit(10)
        .all()
    )

    recent_list = []
    for b in recent:
        local_start = _local_dt(b.start_at)
        recent_list.append({
            "id": str(b.appointment_id),
            "customer_name": b.customer.name if b.customer else "Unknown",
            "booked_for": b.booked_for,
            "customer_phone": b.customer.whatsapp_phone if b.customer else "-",
            "booking_date": str(local_start.date()) if local_start else "",
            "start_time": local_start.strftime("%H:%M") if local_start else "",
            "status": b.status.value,
        })

    return {
        "metrics": {
            "total_bookings": total_bookings,
            "confirmed_bookings": confirmed,
            "pending_bookings": pending,
            "today_bookings": today_count,
            "total_customers": total_customers,
            "total_sales": total_sales,
            "total_revenue_rm": round(total_revenue_rm, 2),
            "low_stock_items": low_stock_items,
        },
        "recent_bookings": recent_list,
    }


# ─── Customer & Profile Endpoints ───────────────────────────────────

@router.get("/customers", summary="List all customers with profiles")
def list_customers(db: Session = Depends(get_db)):
    customers = db.query(Customer).order_by(Customer.created_at.desc()).all()
    result = []
    for c in customers:
        profile_data = None
        if c.profile:
            profile_data = {
                "id": str(c.profile.profile_id),
                "preferred_nail_shape": c.profile.preferred_nail_shape,
                "allergy_alert": c.profile.allergy_alert,
                "treatment_notes": c.profile.treatment_notes,
            }
        result.append({
            "id": str(c.customer_id),
            "whatsapp_phone": c.whatsapp_phone,
            "name": c.name,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "profile": profile_data,
            "appointments_count": len(c.appointments) if c.appointments else 0,
        })
    return {"customers": result}


@router.get("/customers/{customer_id}", summary="Get customer detail")
def get_customer(customer_id: uuid.UUID, db: Session = Depends(get_db)):
    cust = db.query(Customer).filter(Customer.customer_id == customer_id).first()
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found.")
    profile_data = None
    if cust.profile:
        profile_data = {
            "id": str(cust.profile.profile_id),
            "preferred_nail_shape": cust.profile.preferred_nail_shape,
            "allergy_alert": cust.profile.allergy_alert,
            "treatment_notes": cust.profile.treatment_notes,
        }
    appointments = []
    for appt in cust.appointments or []:
        local_start = _local_dt(appt.start_at)
        appointments.append({
            "id": str(appt.appointment_id),
            "date": str(local_start.date()) if local_start else "",
            "start_time": local_start.strftime("%H:%M") if local_start else "",
            "status": appt.status.value,
            "service_name": appt.service.name if appt.service else None,
        })
    return {
        "id": str(cust.customer_id),
        "whatsapp_phone": cust.whatsapp_phone,
        "name": cust.name,
        "created_at": cust.created_at.isoformat() if cust.created_at else None,
        "profile": profile_data,
        "appointments": appointments,
    }


class ProfileUpdateRequest(BaseModel):
    preferred_nail_shape: Optional[str] = None
    allergy_alert: Optional[str] = None
    treatment_notes: Optional[str] = None


@router.put("/customers/{customer_id}/profile", summary="Upsert customer profile")
def upsert_customer_profile(
    customer_id: uuid.UUID,
    payload: ProfileUpdateRequest,
    db: Session = Depends(get_db),
):
    cust = db.query(Customer).filter(Customer.customer_id == customer_id).first()
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found.")
    profile = cust.profile
    if not profile:
        profile = CustomerProfile(
            customer_id=customer_id,
            preferred_nail_shape=payload.preferred_nail_shape,
            allergy_alert=payload.allergy_alert,
            treatment_notes=payload.treatment_notes,
        )
        db.add(profile)
    else:
        if payload.preferred_nail_shape is not None:
            profile.preferred_nail_shape = payload.preferred_nail_shape
        if payload.allergy_alert is not None:
            profile.allergy_alert = payload.allergy_alert
        if payload.treatment_notes is not None:
            profile.treatment_notes = payload.treatment_notes
    db.commit()
    return {
        "status": "success",
        "profile": {
            "customer_id": str(customer_id),
            "preferred_nail_shape": profile.preferred_nail_shape,
            "allergy_alert": profile.allergy_alert,
            "treatment_notes": profile.treatment_notes,
        },
    }


# ─── Design Catalogue Endpoints ─────────────────────────────────────

@router.get("/designs", summary="List all designs")
def list_designs(db: Session = Depends(get_db)):
    designs = db.query(Design).all()
    return {
        "designs": [
            {
                "id": str(d.design_id),
                "service_id": str(d.service_id),
                "service_name": d.service.name if d.service else None,
                "gel_polish_used": d.gel_polish_used,
                "colour_code": d.colour_code,
                "add_on": d.add_on,
                "image_url": d.image_url,
                "cloudinary_public_id": d.cloudinary_public_id,
                "is_public": d.is_public,
            }
            for d in designs
        ]
    }


@router.post("/designs", summary="Create a design")
def create_design(payload: DesignCreate, db: Session = Depends(get_db)):
    service = db.query(Service).filter(Service.service_id == payload.service_id).first()
    if not service:
        raise HTTPException(status_code=400, detail="Service not found.")
    design = Design(
        service_id=payload.service_id,
        gel_polish_used=payload.gel_polish_used,
        colour_code=payload.colour_code,
        add_on=payload.add_on,
        image_url=payload.image_url,
        cloudinary_public_id=payload.cloudinary_public_id,
        is_public=payload.is_public,
    )
    db.add(design)
    db.commit()
    db.refresh(design)
    return {"status": "success", "design": {"id": str(design.design_id), "gel_polish_used": design.gel_polish_used}}


@router.delete("/designs/{design_id}", summary="Delete a design")
def delete_design(design_id: uuid.UUID, db: Session = Depends(get_db)):
    design = db.query(Design).filter(Design.design_id == design_id).first()
    if not design:
        raise HTTPException(status_code=404, detail="Design not found.")
    db.delete(design)
    db.commit()
    return {"status": "deleted", "id": str(design_id)}


# ─── Inventory Endpoints ───────────────────────────────────────────

@router.get("/inventory", summary="List all inventory items")
def list_inventory(db: Session = Depends(get_db)):
    items = db.query(InventoryItem).order_by(InventoryItem.name.asc()).all()
    return {
        "inventory": [
            {
                "id": str(item.item_id),
                "name": item.name,
                "unit": item.unit,
                "quantity": item.quantity,
                "reorder_level": item.reorder_level,
                "is_low_stock": item.quantity <= item.reorder_level,
            }
            for item in items
        ]
    }


@router.post("/inventory", summary="Create an inventory item")
def create_inventory_item(payload: InventoryItemCreate, db: Session = Depends(get_db)):
    item = InventoryItem(
        name=payload.name,
        unit=payload.unit,
        quantity=payload.quantity,
        reorder_level=payload.reorder_level,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return {"status": "success", "item": {"id": str(item.item_id), "name": item.name}}


class InventoryUpdateRequest(BaseModel):
    name: Optional[str] = None
    unit: Optional[str] = None
    quantity: Optional[int] = None
    reorder_level: Optional[int] = None


@router.put("/inventory/{item_id}", summary="Update an inventory item")
def update_inventory_item(
    item_id: uuid.UUID,
    payload: InventoryUpdateRequest,
    db: Session = Depends(get_db),
):
    item = db.query(InventoryItem).filter(InventoryItem.item_id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Inventory item not found.")
    if payload.name is not None:
        item.name = payload.name
    if payload.unit is not None:
        item.unit = payload.unit
    if payload.quantity is not None:
        item.quantity = payload.quantity
    if payload.reorder_level is not None:
        item.reorder_level = payload.reorder_level
    db.commit()
    return {"status": "success", "item": {"id": str(item.item_id), "quantity": item.quantity}}


@router.delete("/inventory/{item_id}", summary="Delete an inventory item")
def delete_inventory_item(item_id: uuid.UUID, db: Session = Depends(get_db)):
    item = db.query(InventoryItem).filter(InventoryItem.item_id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Inventory item not found.")
    db.delete(item)
    db.commit()
    return {"status": "deleted", "id": str(item_id)}


# ─── Sales & Payments Endpoints ─────────────────────────────────────

@router.get("/sales", summary="List all sales")
def list_sales(appointment_id: Optional[uuid.UUID] = None, db: Session = Depends(get_db)):
    query = db.query(Sale)
    if appointment_id:
        query = query.filter(Sale.appointment_id == appointment_id)
    sales = query.order_by(Sale.paid_at.desc()).all()
    return {
        "sales": [
            {
                "id": str(s.sale_id),
                "appointment_id": str(s.appointment_id),
                "service_type": str(s.service_type),
                "amount_rm": float(s.amount_rm),
                "payment_method": s.payment_method.value if s.payment_method else None,
                "paid_at": s.paid_at.isoformat() if s.paid_at else None,
            }
            for s in sales
        ]
    }


@router.post("/sales", summary="Record a sale")
def create_sale(payload: SaleCreate, db: Session = Depends(get_db)):
    appt = db.query(Appointment).filter(Appointment.appointment_id == payload.appointment_id).first()
    if not appt:
        raise HTTPException(status_code=400, detail="Appointment not found.")
    sale = Sale(
        appointment_id=payload.appointment_id,
        service_type=payload.service_type,
        amount_rm=payload.amount_rm,
        payment_method=payload.payment_method,
        paid_at=payload.paid_at or datetime.now(timezone.utc),
    )
    db.add(sale)
    db.commit()
    db.refresh(sale)
    return {"status": "success", "sale": {"id": str(sale.sale_id), "amount_rm": float(sale.amount_rm)}}


# ─── Notifications Endpoints ────────────────────────────────────────

@router.get("/notifications", summary="List all notifications")
def list_notifications(customer_id: Optional[uuid.UUID] = None, db: Session = Depends(get_db)):
    query = db.query(Notification)
    if customer_id:
        query = query.filter(Notification.customer_id == customer_id)
    notifs = query.order_by(Notification.scheduled_at.desc()).all()
    return {
        "notifications": [
            {
                "id": str(n.notification_id),
                "customer_id": str(n.customer_id) if n.customer_id else None,
                "customer_name": n.customer.name if n.customer else None,
                "appointment_id": str(n.appointment_id) if n.appointment_id else None,
                "type": n.type,
                "channel": n.channel,
                "scheduled_at": n.scheduled_at.isoformat() if n.scheduled_at else None,
                "sent_at": n.sent_at.isoformat() if n.sent_at else None,
            }
            for n in notifs
        ]
    }


@router.post("/notifications", summary="Create or schedule a notification")
def create_notification(payload: NotificationCreate, db: Session = Depends(get_db)):
    if payload.customer_id:
        cust = db.query(Customer).filter(Customer.customer_id == payload.customer_id).first()
        if not cust:
            raise HTTPException(status_code=400, detail="Customer not found.")
    notif = Notification(
        customer_id=payload.customer_id,
        appointment_id=payload.appointment_id,
        type=payload.type,
        channel=payload.channel,
        scheduled_at=payload.scheduled_at,
        sent_at=payload.sent_at,
    )
    db.add(notif)
    db.commit()
    db.refresh(notif)
    return {"status": "success", "notification": {"id": str(notif.notification_id)}}


# ─── FAQ Endpoints (backed by FaqEntry table) ───────────────────────

@router.get("/faq", summary="List all FAQ entries")
def list_faq_entries(db: Session = Depends(get_db)):
    faqs = db.query(FaqEntry).order_by(FaqEntry.updated_at.asc()).all()
    return {
        "faqs": [
            {
                "id": str(f.faq_id),
                "question": f.question,
                "answer": f.answer,
                "updated_at": f.updated_at.isoformat() if f.updated_at else None,
            }
            for f in faqs
        ]
    }


@router.post("/faq", summary="Create an FAQ entry")
def create_faq_entry(payload: FaqEntryCreate, db: Session = Depends(get_db)):
    faq = FaqEntry(question=payload.question.strip(), answer=payload.answer.strip())
    db.add(faq)
    db.commit()
    db.refresh(faq)
    return {"status": "success", "faq": {"id": str(faq.faq_id), "question": faq.question}}


class FaqUpdateRequest(BaseModel):
    question: Optional[str] = None
    answer: Optional[str] = None


@router.put("/faq/{faq_id}", summary="Update an FAQ entry")
def update_faq_entry(
    faq_id: uuid.UUID,
    payload: FaqUpdateRequest,
    db: Session = Depends(get_db),
):
    faq = db.query(FaqEntry).filter(FaqEntry.faq_id == faq_id).first()
    if not faq:
        raise HTTPException(status_code=404, detail="FAQ entry not found.")
    if payload.question is not None:
        faq.question = payload.question.strip()
    if payload.answer is not None:
        faq.answer = payload.answer.strip()
    db.commit()
    return {"status": "success", "faq": {"id": str(faq.faq_id), "question": faq.question}}


@router.delete("/faq/{faq_id}", summary="Delete an FAQ entry")
def delete_faq_entry(faq_id: uuid.UUID, db: Session = Depends(get_db)):
    faq = db.query(FaqEntry).filter(FaqEntry.faq_id == faq_id).first()
    if not faq:
        raise HTTPException(status_code=404, detail="FAQ entry not found.")
    db.delete(faq)
    db.commit()
    return {"status": "deleted", "id": str(faq_id)}

