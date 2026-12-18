import json
import os
from pathlib import Path
from typing import Dict, Any, Optional
from app.core.config import settings
from app.core.error_store import record_error

CONFIG_FILE_PATH = Path(__file__).resolve().parent.parent.parent / "bot_config.json"
DEFAULT_SYSTEM_PROMPT_FILE = "system_prompt.txt"
ENV_FILE_PATH = Path(__file__).resolve().parent.parent.parent / ".env"

DEFAULT_CONFIG: Dict[str, Any] = {
    "model_name": "gemini-3.5-flash-lite",
    "temperature": 0.3,
    "default_timezone": settings.DEFAULT_TIMEZONE or "Asia/Singapore",
    "bot_trigger_prefix": "-bot",
    "whatsapp_bot_enabled": True,
    "receive_receipts": True,
    "night_booking_cutoff": True,  # refuse new booking requests from 9 PM until midnight
    "ignored_numbers": [],  # chats the bot never answers (family, suppliers)
    "custom_commands": [],
    "system_prompt_file": DEFAULT_SYSTEM_PROMPT_FILE,
    "system_prompt": "",
    "faq_context": (
        "by.cashlyn is a home-based nail salon in Siburan, Sarawak.\n"
        "Appointments run between 8:00 AM and 9:00 PM, at most 5 per day, 2 to 3 hours each.\n"
        "An RM15 non-refundable deposit via Touch 'n Go eWallet holds a slot for 24 hours; "
        "the owner confirms the booking after the deposit is received."
    ),
    # Shown to customers after a booking request (FR-01) and with the service menu (FR-05).
    "deposit_instructions": (
        "Please pay the RM15 non-refundable deposit via Touch 'n Go eWallet and send the "
        "receipt in this chat. Your slot is held for 24 hours; unpaid requests are cancelled "
        "automatically. The owner will confirm your booking once the deposit is received."
    ),
    "social_links": "",
}

# Keys stored as their own bot_configuration columns; everything else lives in config_data.
STRUCTURED_KEYS = {
    "model_name", "temperature", "default_timezone", "bot_trigger_prefix",
    "whatsapp_bot_enabled", "receive_receipts",
    "system_prompt", "faq_context", "custom_commands",
}


def load_config(db=None) -> Dict[str, Any]:
    """Load configuration from the database (structured columns + legacy JSON fallback)."""
    config = dict(DEFAULT_CONFIG)
    close_db = False
    if db is None:
        try:
            from app.core.database import SessionLocal
            db = SessionLocal()
            close_db = True
        except Exception:
            db = None

    if db is not None:
        try:
            from app.models.booking import BotConfiguration
            row = db.query(BotConfiguration).filter(BotConfiguration.id == 1).first()
            if row:
                # 1. Read from structured columns
                if row.model_name:
                    config["model_name"] = row.model_name
                if row.temperature is not None:
                    config["temperature"] = float(row.temperature)
                if row.default_timezone:
                    config["default_timezone"] = row.default_timezone
                if row.bot_trigger_prefix:
                    config["bot_trigger_prefix"] = row.bot_trigger_prefix
                if row.whatsapp_bot_enabled is not None:
                    config["whatsapp_bot_enabled"] = bool(row.whatsapp_bot_enabled)
                if row.receive_receipts is not None:
                    config["receive_receipts"] = bool(row.receive_receipts)
                if row.system_prompt:
                    config["system_prompt"] = row.system_prompt
                if row.faq_context:
                    config["faq_context"] = row.faq_context
                if row.custom_commands is not None:
                    config["custom_commands"] = row.custom_commands

                # 2. Merge legacy config_data JSON fallback for any extra keys
                if row.config_data and isinstance(row.config_data, dict):
                    for k, v in row.config_data.items():
                        if k not in STRUCTURED_KEYS or config.get(k) is None:
                            config[k] = v

                return config
        except Exception as exc:
            db.rollback()
            # The file below is used instead, so dashboard settings are ignored: never hide that.
            record_error("Load bot configuration", exc)
        finally:
            if close_db:
                db.close()

    # Initial migration/first-run fallback if database is not yet seeded
    if CONFIG_FILE_PATH.exists():
        try:
            with open(CONFIG_FILE_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if "gemini_api_key" in saved:
                saved.pop("gemini_api_key", None)
            config.update(saved)
        except Exception as e:
            print(f"[Config] Error reading {CONFIG_FILE_PATH}: {e}")

    prompt_file = config.get("system_prompt_file", DEFAULT_SYSTEM_PROMPT_FILE)
    prompt_path = Path(prompt_file)
    if not prompt_path.is_absolute():
        prompt_path = CONFIG_FILE_PATH.parent / prompt_path

    if prompt_path.exists():
        try:
            config["system_prompt"] = prompt_path.read_text(encoding="utf-8")
        except OSError as e:
            print(f"[Config] Error reading system prompt {prompt_path}: {e}")
    elif "system_prompt" not in config:
        config["system_prompt"] = DEFAULT_CONFIG["system_prompt"]

    return config


def save_config(new_data: Dict[str, Any], db=None) -> Dict[str, Any]:
    """Save configuration to both structured columns and config_data JSON in database."""
    toggle_requested = "whatsapp_bot_enabled" in new_data
    toggle_value = bool(new_data["whatsapp_bot_enabled"]) if toggle_requested else None
    if "custom_commands" in new_data:
        sanitized_commands = []
        reserved = {"/help", "/livechat", "/end", "/reset", "/clear"}
        for command in new_data["custom_commands"]:
            if not isinstance(command, dict):
                continue
            name = str(command.get("command", "")).strip().lower()
            response = str(command.get("response", "")).strip()
            description = str(command.get("description", "")).strip()
            if not name.startswith("/"):
                name = f"/{name}"
            if name in reserved or not name or not response:
                continue
            if any(existing["command"] == name for existing in sanitized_commands):
                continue
            sanitized_commands.append({
                "command": name,
                "description": description,
                "response": response,
            })
        new_data["custom_commands"] = sanitized_commands

    close_db = False
    if db is None:
        try:
            from app.core.database import SessionLocal
            db = SessionLocal()
            close_db = True
        except Exception:
            db = None

    current = load_config(db)
    current.update(new_data)
    if toggle_requested:
        current["whatsapp_bot_enabled"] = toggle_value
    gemini_api_key = new_data.get("gemini_api_key")

    if db is not None:
        try:
            from app.models.booking import BotConfiguration
            row = db.query(BotConfiguration).filter(BotConfiguration.id == 1).first()
            stored = dict(row.config_data) if row and isinstance(row.config_data, dict) else {}
            stored.update(current)
            if toggle_requested:
                stored["whatsapp_bot_enabled"] = toggle_value
            stored.pop("gemini_api_key", None)

            if not row:
                row = BotConfiguration(id=1)
                db.add(row)

            # Update structured columns
            if "model_name" in current and current["model_name"]:
                row.model_name = current["model_name"]
            if "temperature" in current and current["temperature"] is not None:
                row.temperature = float(current["temperature"])
            if "default_timezone" in current and current["default_timezone"]:
                row.default_timezone = current["default_timezone"]
            if "bot_trigger_prefix" in current and current["bot_trigger_prefix"]:
                row.bot_trigger_prefix = current["bot_trigger_prefix"]
            if toggle_requested:
                row.whatsapp_bot_enabled = toggle_value
            elif "whatsapp_bot_enabled" in current:
                row.whatsapp_bot_enabled = bool(current["whatsapp_bot_enabled"])
            if "receive_receipts" in current and current["receive_receipts"] is not None:
                row.receive_receipts = bool(current["receive_receipts"])
            if "system_prompt" in current and current["system_prompt"] is not None:
                row.system_prompt = current["system_prompt"]
            if "faq_context" in current and current["faq_context"] is not None:
                row.faq_context = current["faq_context"]
            if "custom_commands" in current and current["custom_commands"] is not None:
                row.custom_commands = current["custom_commands"]

            row.config_data = stored
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            if close_db:
                db.close()

    if "default_timezone" in current and current["default_timezone"]:
        settings.DEFAULT_TIMEZONE = current["default_timezone"]

    if gemini_api_key:
        settings.GEMINI_API_KEY = gemini_api_key

    _sync_to_env(gemini_api_key, current.get("default_timezone"))
    current.pop("gemini_api_key", None)

    return current


def _sync_to_env(gemini_api_key: str | None, default_timezone: str | None) -> None:
    """Persist dashboard-managed values in the ignored .env file."""
    if not ENV_FILE_PATH.exists() and not gemini_api_key:
        return

    try:
        lines = []
        if ENV_FILE_PATH.exists():
            with open(ENV_FILE_PATH, "r", encoding="utf-8") as f:
                lines = f.readlines()

        updated_keys = set()
        new_lines = []

        for line in lines:
            stripped = line.strip()
            if stripped.startswith("GEMINI_API_KEY=") and gemini_api_key:
                new_lines.append(f"GEMINI_API_KEY={gemini_api_key}\n")
                updated_keys.add("GEMINI_API_KEY")
            elif stripped.startswith("DEFAULT_TIMEZONE=") and default_timezone:
                new_lines.append(f"DEFAULT_TIMEZONE={default_timezone}\n")
                updated_keys.add("DEFAULT_TIMEZONE")
            else:
                new_lines.append(line)

        if gemini_api_key and "GEMINI_API_KEY" not in updated_keys:
            new_lines.append(f"GEMINI_API_KEY={gemini_api_key}\n")
        if default_timezone and "DEFAULT_TIMEZONE" not in updated_keys:
            new_lines.append(f"DEFAULT_TIMEZONE={default_timezone}\n")

        with open(ENV_FILE_PATH, "w", encoding="utf-8") as f:
            f.writelines(new_lines)

    except Exception as e:
        print(f"[Config] Note: Could not update .env directly: {e}")
