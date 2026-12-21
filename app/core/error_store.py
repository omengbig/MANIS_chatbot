from collections import deque
from datetime import datetime, timezone
from itertools import count
from threading import Lock
from typing import Any, Dict, List, Optional


_errors = deque(maxlen=100)
_events = deque(maxlen=400)  # live activity feed for the dashboard; in memory, cleared on restart
_event_ids = count(1)
_lock = Lock()


def record_event(kind: str, title: str, detail: str = "", level: str = "info",
                 session: Optional[str] = None, ms: Optional[int] = None,
                 source: Optional[str] = None) -> None:
    """kind: message_in, message_out, ai, api, error. level: info, warn, error."""
    with _lock:
        _events.append({
            "id": next(_event_ids),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "kind": kind, "level": level, "title": title,
            "detail": detail[:1500], "session": session, "ms": ms, "source": source,
        })


def get_events(after_id: int = 0) -> List[Dict[str, Any]]:
    with _lock:
        return [e for e in _events if e["id"] > after_id]


def explain_error(source: str, error: Exception) -> str:
    """Turn a raw exception into one plain sentence saying what broke and what to do."""
    name = type(error).__name__
    text = f"{name} {error}".lower()
    if "timeout" in name.lower() and "ai" in source.lower():
        return ("Gemini took longer than the time limit; the customer was told the bot is busy "
                "and the owner was emailed their message.")
    if "max clients" in text or "maxclients" in text or "too many clients" in text:
        return "The database connection limit is full. Close extra backend windows or old Python processes, then restart."
    if "undefinedcolumn" in text or "undefinedtable" in text or ("column" in text and "does not exist" in text):
        return "The database is missing a table or column the code expects. Your database schema is older or newer than this code."
    if any(k in text for k in ("could not connect", "connection refused", "server closed the connection",
                               "connection timed out", "name or service not known", "getaddrinfo")):
        if "3000" in text or "bridge" in source.lower():
            return "Could not reach the WhatsApp bridge on port 3000. Is `node server.js` running?"
        return "Could not reach the database. Check the internet connection and DATABASE_URL."
    if "429" in text or "resource_exhausted" in text or "quota" in text:
        return "Gemini rate limit or quota reached. Wait a minute, or check the API key's billing."
    if "503" in text or "unavailable" in text or "overloaded" in text or "500 internal" in text:
        return "Gemini is having problems on Google's side. It usually recovers within minutes."
    if "api key" in text or "permission_denied" in text or "401" in text or "403" in text:
        return "Gemini rejected the API key. Check it in Bot settings."
    if "ailimitexceeded" in text:
        return "The AI usage limit was reached, so the bot did not answer."
    if "integrityerror" in text or "violates" in text:
        return "The database refused the change because it breaks a rule (duplicate or missing linked record)."
    return f"Unexpected {name} in {source}."


def record_error(source: str, error: Exception, context: Optional[Dict[str, Any]] = None) -> None:
    """Keep recent operational errors available to the local dashboard."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "error_type": type(error).__name__,
        "detail": str(error),
        "context": context or {},
    }
    with _lock:
        _errors.appendleft(entry)
    record_event("error", explain_error(source, error), f"{source}: {type(error).__name__}: {error}",
                 level="error", session=(context or {}).get("session_id"))


def get_recent_errors() -> List[Dict[str, Any]]:
    with _lock:
        return list(_errors)
