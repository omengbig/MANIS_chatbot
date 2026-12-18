from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # App
    APP_NAME: str = "Universal AI Booking Backend"
    APP_ENV: str = "development"
    DEBUG: bool = True
    API_V1_PREFIX: str = "/api/v1"

    # Database (Supabase PostgreSQL or fallback SQLite)
    DATABASE_URL: str = "sqlite:///./booking.db"
    SUPABASE_URL: Optional[str] = None
    SUPABASE_KEY: Optional[str] = None
    # Comma-separated MANIS logins whose customer message requests the bot sends. Empty = nobody's.
    OWNER_EMAILS: str = ""
    # Account that emails appointment reminders to OWNER_EMAILS. Gmail needs an app password.
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587  # 587 = STARTTLS, 465 = TLS from the start
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""  # empty = SMTP_USER
    CLOUDINARY_CLOUD_NAME: Optional[str] = None
    CLOUDINARY_API_KEY: Optional[str] = None
    CLOUDINARY_API_SECRET: Optional[str] = None

    # Timezone
    DEFAULT_TIMEZONE: str = "Asia/Singapore"

    # AI Configuration
    LLM_PROVIDER: str = "gemini"  # "openai" or "gemini"
    OPENAI_API_KEY: Optional[str] = None
    GEMINI_API_KEY: Optional[str] = None
    # AI message limits (backend menus don't count). Defaults fit the Gemini free tier
    # (~15 requests/min, ~1,000/day; one customer message can use 1-2 Gemini calls).
    # With billing on, raise them, e.g. 60 / 5000 / 60.
    AI_GLOBAL_PER_MINUTE: int = 8  # all customers together; over it -> "please send again in a minute"
    AI_GLOBAL_PER_DAY: int = 450  # all customers together; over it -> live chat with Claudia
    AI_CUSTOMER_PER_DAY: int = 40  # per customer; over it -> live chat with Claudia
    # A conversation with no activity for this long is closed with a goodbye (history is kept).
    CHAT_IDLE_END_MINUTES: int = 60

    # WhatsApp QR Bridge Configuration (Evolution API / Baileys Bridge)
    WA_BRIDGE_URL: str = "http://localhost:3000"
    WA_BRIDGE_API_KEY: Optional[str] = "secret_bridge_token"


settings = Settings()

# Allow SQLite local development even if SUPABASE_URL is set in .env
# when explicitly running with SQLite or in local dev
if settings.SUPABASE_URL and settings.DATABASE_URL == "sqlite:///./booking.db" and not settings.DEBUG:
    raise ValueError(
        "SUPABASE_URL is configured but DATABASE_URL is missing. "
        "Set DATABASE_URL to the Supabase PostgreSQL connection string, "
        "or remove SUPABASE_URL to use the local SQLite database."
    )
