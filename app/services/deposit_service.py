import hashlib
import io
import mimetypes
import time
import uuid
import httpx
from fastapi import UploadFile
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.booking import Booking, BookingStatus, Customer, DepositProof
from app.services.ocr_service import ReceiptOCRService
from app.services.session_service import SessionService


ALLOWED_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
MAX_FILE_SIZE = 10 * 1024 * 1024
CLOUDINARY_FOLDER = "depo_receipts"


def _cloudinary_signature(timestamp: int, folder: str) -> str:
    payload = f"folder={folder}&timestamp={timestamp}{settings.CLOUDINARY_API_SECRET}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _validate_receipt_type(content: bytes, content_type: str, file_name: str) -> str:
    guessed_type = mimetypes.guess_type(file_name)[0]
    if content_type not in ALLOWED_TYPES and guessed_type in ALLOWED_TYPES:
        content_type = guessed_type
    if content_type not in ALLOWED_TYPES:
        raise ValueError("Only PDF, JPEG, PNG, and WebP deposit proofs are accepted.")

    if content_type == "application/pdf":
        if not content.startswith(b"%PDF-"):
            raise ValueError("The uploaded PDF is invalid.")
        try:
            from pypdf import PdfReader

            PdfReader(io.BytesIO(content)).pages
        except Exception as exc:
            raise ValueError("The uploaded PDF is invalid.") from exc
    elif content_type in {"image/jpeg", "image/png", "image/webp"}:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(content)) as image:
                image.verify()
                expected_format = {
                    "image/jpeg": "JPEG",
                    "image/png": "PNG",
                    "image/webp": "WEBP",
                }[content_type]
                if image.format != expected_format:
                    raise ValueError(
                        f"The uploaded image format does not match {content_type}."
                    )
        except Exception as exc:
            raise ValueError("The uploaded image is invalid.") from exc
    return content_type


def save_deposit_proof(
    db: Session,
    upload: UploadFile,
    session_id: str,
) -> DepositProof:
    """Upload a PDF/image to Cloudinary and attach it to the latest booking."""
    session_svc = SessionService(db)
    session = session_svc.get_or_create_session(session_id)
    context = session.context_data or {}
    booking_id = context.get("pending_booking_id") or context.get("last_booking_id")
    booking = None
    if booking_id:
        try:
            bid_uuid = uuid.UUID(str(booking_id))
            booking = (
                db.query(Booking)
                .filter(
                    Booking.appointment_id == bid_uuid,
                    Booking.status.in_([BookingStatus.PENDING, BookingStatus.CONFIRMED]),
                )
                .first()
            )
        except ValueError:
            booking = None

    if not booking:
        vault = context.get("pii_vault", {}) if isinstance(context, dict) else {}
        customer_phone = vault.get("customer_phone")
        if customer_phone:
            booking = (
                db.query(Booking)
                .join(Customer, Booking.customer_id == Customer.customer_id)
                .filter(
                    Customer.whatsapp_phone == customer_phone,
                    Booking.status.in_([BookingStatus.PENDING, BookingStatus.CONFIRMED]),
                )
                .order_by(Booking.created_at.desc())
                .first()
            )
    if not booking:
        # WhatsApp bridge session IDs are stable identifiers derived from sender JID.
        raw_phone = session_id.removeprefix("wa_").replace("@s.whatsapp.net", "").replace("@lid", "")
        if raw_phone:
            booking = (
                db.query(Booking)
                .join(Customer, Booking.customer_id == Customer.customer_id)
                .filter(
                    Customer.whatsapp_phone == raw_phone,
                    Booking.status.in_([BookingStatus.PENDING, BookingStatus.CONFIRMED]),
                )
                .order_by(Booking.created_at.desc())
                .first()
            )
    if not booking:
        raise ValueError("No recent booking was found for this conversation.")

    session_svc.update_context(
        session_id,
        {
            "pending_booking_id": str(booking.appointment_id),
            "last_booking_id": str(booking.appointment_id),
        },
    )

    content_type = upload.content_type or mimetypes.guess_type(upload.filename or "")[0]
    content = upload.file.read(MAX_FILE_SIZE + 1)
    if len(content) > MAX_FILE_SIZE:
        raise ValueError("Deposit proof must be 10 MB or smaller.")
    content_type = _validate_receipt_type(
        content,
        content_type,
        upload.filename or "deposit-proof",
    )

    if not all(
        [
            settings.CLOUDINARY_CLOUD_NAME,
            settings.CLOUDINARY_API_KEY,
            settings.CLOUDINARY_API_SECRET,
        ]
    ):
        raise ValueError("Cloudinary is not configured.")

    timestamp = int(time.time())
    folder = CLOUDINARY_FOLDER
    upload_url = (
        f"https://api.cloudinary.com/v1_1/"
        f"{settings.CLOUDINARY_CLOUD_NAME}/auto/upload"
    )
    data = {
        "api_key": settings.CLOUDINARY_API_KEY,
        "timestamp": str(timestamp),
        "folder": folder,
        "signature": _cloudinary_signature(timestamp, folder),
    }
    files = {
        "file": (
            upload.filename or "deposit-proof",
            content,
            content_type,
        )
    }
    try:
        response = httpx.post(upload_url, data=data, files=files, timeout=30.0)
        response.raise_for_status()
        cloudinary_data = response.json()
        stored_path = cloudinary_data["secure_url"]
    except httpx.HTTPStatusError as exc:
        try:
            cloudinary_error = exc.response.json().get("error", {}).get("message")
        except Exception:
            cloudinary_error = None
        raise ValueError(
            f"Cloudinary upload failed: {cloudinary_error or exc.response.text}"
        ) from exc
    except Exception as exc:
        raise ValueError(f"Cloudinary upload failed: {exc}") from exc

    proof = DepositProof(
        booking_id=booking.appointment_id,
        file_name=upload.filename or "deposit-proof",
        stored_path=stored_path,
        content_type=content_type,
        status="PENDING",
    )
    proof_fields = ReceiptOCRService().extract(content, content_type)
    for field_name, field_value in proof_fields.items():
        setattr(proof, field_name, field_value)
    db.add(proof)
    db.commit()
    db.refresh(proof)
    return proof
