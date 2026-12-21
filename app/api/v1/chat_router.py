from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.services.ai_agent import AIAgentService, record_for_owner
from app.schemas.booking import ChatMessageRequest, ChatMessageResponse
from app.core.error_store import record_error
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["AI Conversational Assistant"])


@router.post("", response_model=ChatMessageResponse, summary="Send message to AI Assistant")
def chat_with_agent(payload: ChatMessageRequest, db: Session = Depends(get_db)):
    """
    Direct AI conversation endpoint for mobile apps and web clients:
    - Automatically resolves booking inquiries, availability, and reservations.
    - Persists chat history in Supabase.
    """
    try:
        agent = AIAgentService(db)
        reply = agent.process_message(
            session_id=payload.session_id,
            incoming_text=payload.message,
            channel=payload.channel,
        )
    except Exception as exc:
        db.rollback()
        logger.exception("AI processing failed for chat session %s", payload.session_id)
        record_error("Chat API", exc, {"session_id": payload.session_id})
        # No live chat: the customer gets the recorded reply and the owner an email.
        reply = record_for_owner(db, payload.session_id, "error", None, payload.message)
    return ChatMessageResponse(
        session_id=payload.session_id,
        reply=reply,
    )
