from typing import Optional
from pydantic import BaseModel, Field
import secrets
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.bot_config import load_config
from app.core.error_store import record_error
from app.services.ai_agent import AIAgentService, request_live_chat_handoff
from app.services.customer_messages import is_ignored_contact
from app.services.pii_scrubber import PIIScrubberService
from app.services.deposit_service import save_deposit_proof
import logging

logger = logging.getLogger(__name__)


def verify_bridge_key(x_bridge_key: Optional[str] = Header(None)) -> None:
    """Only the Baileys bridge may post customer messages (stops spoofed phone numbers)."""
    expected = settings.WA_BRIDGE_API_KEY
    if expected and not secrets.compare_digest(x_bridge_key or "", expected):
        raise HTTPException(status_code=401, detail="Invalid bridge key.")


router = APIRouter(
    prefix="/webhook",
    tags=["WhatsApp Webhook"],
    dependencies=[Depends(verify_bridge_key)],
)


class BridgeMessageRequest(BaseModel):
    sender_phone: Optional[str] = Field(None, example="60123456789")
    sender_jid: Optional[str] = Field(None, example="60123456789@s.whatsapp.net")
    message: str = Field(..., example="Can I book an appointment tomorrow?")


class BridgeMessageResponse(BaseModel):
    status: str = "success"
    reply: str


@router.post("/wa-bridge", response_model=BridgeMessageResponse, summary="WhatsApp QR Bridge Webhook")
def handle_bridge_incoming_message(
    payload: BridgeMessageRequest, db: Session = Depends(get_db)
):
    """
    Receives incoming WhatsApp messages from your Personal WhatsApp Number
    via the local Baileys QR-Bridge (Node.js).
    """
    # Build unique session ID based on sender_jid or phone
    raw_identifier = payload.sender_jid or payload.sender_phone or "unknown_user"

    # Security Guard: Strictly avoid replying to group chats or broadcast channels
    if any(grp in raw_identifier.lower() for grp in ("@g.us", "@broadcast", "@newsletter")):
        logger.warning("Rejected message from group/broadcast identifier: %s", raw_identifier)
        return BridgeMessageResponse(status="ignored", reply="")

    # Personal contacts the owner excluded: no reply, no session, nothing stored.
    if is_ignored_contact(load_config(db).get("ignored_numbers"), payload.sender_phone, payload.sender_jid):
        return BridgeMessageResponse(status="ignored", reply="")

    clean_id = (
        raw_identifier.replace("@s.whatsapp.net", "")
        .replace("@lid", "")
        .replace("+", "")
        .split(":")[0]
        .strip()
    )
    session_id = f"wa_{clean_id}"

    # Verify if sender_phone is a genuine phone number or a WhatsApp internal LID
    validated_phone: Optional[str] = None
    if payload.sender_phone:
        clean_phone = payload.sender_phone.replace("+", "").replace("-", "").strip()
        # If it's not an internal WhatsApp LID (e.g. 15+ digits random device ID)
        if not PIIScrubberService._is_raw_lid(clean_phone):
            validated_phone = clean_phone

    try:
        agent = AIAgentService(db)
        reply_text = agent.process_message(
            session_id=session_id,
            incoming_text=payload.message.strip(),
            channel="WHATSAPP",
            customer_phone=validated_phone,
            customer_jid=payload.sender_jid,
        )
    except Exception as exc:
        logger.exception("AI processing failed for WhatsApp bridge session %s", session_id)
        record_error("WhatsApp bridge", exc, {"session_id": session_id})
        reply_text = request_live_chat_handoff(
            db,
            session_id,
            reason="ai_processing_failed",
            customer_phone=validated_phone,
            customer_jid=payload.sender_jid,
        )

    return BridgeMessageResponse(reply=reply_text)


@router.post("/wa-bridge/media", summary="Receive a WhatsApp deposit proof")
def handle_bridge_media(
    session_id: str = Form(...),
    sender_jid: str = Form(...),
    sender_phone: Optional[str] = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Store an image/PDF against the pending booking for a WhatsApp session."""
    # Security Guard: Block group chat or broadcast receipt uploads
    if any(grp in sender_jid.lower() for grp in ("@g.us", "@broadcast", "@newsletter")):
        raise HTTPException(
            status_code=403,
            detail="Deposit receipts cannot be uploaded from group chats or broadcast channels.",
        )
    config = load_config(db)
    if is_ignored_contact(config.get("ignored_numbers"), sender_phone, sender_jid):
        return {"status": "ignored"}
    if not bool(config.get("receive_receipts", True)):
        raise HTTPException(
            status_code=403,
            detail="Deposit receipt uploads are currently disabled.",
        )
    try:
        proof = save_deposit_proof(db, file, session_id)
        return {
            "status": "received",
            "proof_id": proof.id,
            "message": "Thank you for sending your deposit receipt. The document has been received and forwarded to the admin for review. Please wait for confirmation.",
            "ocr": {
                "date": proof.ocr_date,
                "reference_id": proof.ocr_reference_id,
                "amount": proof.ocr_amount,
                "recipient": proof.recipient_name,
                "text": proof.ocr_text,
            },
        }
    except ValueError as exc:
        db.rollback()
        record_error(
            "WhatsApp deposit proof upload",
            exc,
            {"session_id": session_id, "sender_jid": sender_jid, "file_name": file.filename},
        )
        message = str(exc)
        if message.startswith("No recent booking"):
            detail = (
                "Thanks for the file! If this is a deposit receipt, please make a booking "
                "here first, then send the receipt."
            )
        elif message.startswith(("Only PDF", "The uploaded", "Deposit proof must")):
            detail = message  # file-type / size problems the customer can fix
        else:
            detail = "We couldn't save your receipt right now. The owner will check it manually."
        raise HTTPException(status_code=400, detail=detail)
    except Exception as exc:
        db.rollback()
        record_error("WhatsApp deposit proof upload", exc, {"session_id": session_id})
        raise HTTPException(
            status_code=500,
            detail="We couldn't save your receipt right now. The owner will check it manually.",
        )
