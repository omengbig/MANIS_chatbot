# System Context

This document is the starting point for future agents working on this
repository. Read it before scanning the whole codebase. Use the linked source
files for implementation details that are not covered here.

## What this project is

`dummy-chat-bot` is a FastAPI booking backend with:

- A Gemini-powered conversational booking agent (using the `google-genai` SDK and Automatic Function Calling).
- WhatsApp support through a local Baileys Node.js bridge.
- REST endpoints for mobile, web, and admin clients.
- A browser dashboard for configuration, testing, WhatsApp status, live chat queue, bot queue, receipt OCR, and booking administration.
- Compact 6-character customer-facing booking reference IDs (e.g. `K7B2N4`).
- Bi-lingual conversational support (English and Bahasa Melayu) with first-turn language selection.
- Single-customer AI bot queue and live chat human handoff queue.
- Receipt OCR processing (PDF parsing, Tesseract OCR, and Gemini Vision fallback) and deposit verification.
- Process-local AI rate and usage limiting (`AIUsageLimiter`).
- SQLite for local development or Supabase PostgreSQL in deployment.

The main Python application is [app/main.py](/D:/Repo/chatbot/dummy-chat-bot/app/main.py).

## Architecture

```text
Mobile / Web / Admin
        |
        | REST
        v
FastAPI backend (:8000)
  |-- Booking API (6-char IDs, availability, cancellations)
  |-- Chat API -> AIAgentService
  |     |-- PII Scrubber (local session vault)
  |     |-- Bot Queue (single-slot active user limit)
  |     |-- Language Selection (English / Bahasa Melayu)
  |     |-- AI Usage Limiter (rate and daily limits)
  |     `-- Gemini AFC Tools (6 database-backed tools)
  |-- Dashboard API (Config, Simulator, Bot Queue, Live Chat, AI Requests, OCR, Proofs)
  `-- Baileys bridge webhook & media upload (receipts)
        |
        v
SQLAlchemy -> SQLite or Supabase PostgreSQL
  |-- customers (central customer registry, integer PK)
  |-- customer_profiles (nail shape, allergies, treatment notes)
  |-- services (duration, price, service_type), owner_slots (dated slots the owner opens)
  |-- designs (catalogue linked to services)
  |-- inventory_items, service_item_usages (stock tracking & consumption)
  |-- appointments (6-char IDs, linked to customer_id & design_id)
  |-- sales (revenue & payment methods per appointment)
  |-- notifications (scheduled & sent reminders / alerts)
  |-- chat_messages (normalized per-message storage, replacing JSON blob)
  |-- deposit_proofs (OCR fields, Cloudinary paths)
  |-- bot_configuration (structured columns + legacy JSON fallback)
  `-- faq_entries (structured knowledge base)

Baileys bridge (:3000)
  |-- Receives WhatsApp messages & deposit media
  |-- Filters out old, group and own messages
  |-- Resolves phone numbers vs privacy-hidden WhatsApp LIDs
  |-- Forwards media to FastAPI deposit endpoint
  |-- Relays bot state sync & outbound messaging (/send-message)
  `-- Sends FastAPI replies back to WhatsApp
```

## Important directories and files

### Application entry points

- [app/main.py](/D:/Repo/chatbot/dummy-chat-bot/app/main.py) - Creates FastAPI,
  registers routers, enables CORS, initializes the database at startup, and
  serves the dashboard.
- [app/core/config.py](/D:/Repo/chatbot/dummy-chat-bot/app/core/config.py) -
  Environment-backed settings (`.env`).
- [app/core/database.py](/D:/Repo/chatbot/dummy-chat-bot/app/core/database.py) -
  SQLAlchemy engine, session factory, and `get_db` dependency.
- [app/core/init_db.py](/D:/Repo/chatbot/dummy-chat-bot/app/core/init_db.py) -
  Creates missing ORM tables, migrates legacy schema (adds missing columns on
  `bookings` and `deposit_proofs`, seeds `bot_configuration`, and migrates
  legacy 36-character UUIDs to 6-character booking IDs).
- [app/core/bot_config.py](/D:/Repo/chatbot/dummy-chat-bot/app/core/bot_config.py) -
  Dynamic bot configuration stored directly in the `bot_configuration` database table.
  Changes made via admin dashboard save directly to the database.
- [app/core/error_store.py](/D:/Repo/chatbot/dummy-chat-bot/app/core/error_store.py) -
  Stores recent operational errors in-memory for dashboard inspection.

### API routes

- [app/api/v1/booking_router.py](/D:/Repo/chatbot/dummy-chat-bot/app/api/v1/booking_router.py) -
  Services, availability, create booking, list bookings, and cancellation using
  6-character IDs.
- [app/api/v1/chat_router.py](/D:/Repo/chatbot/dummy-chat-bot/app/api/v1/chat_router.py) -
  `POST /api/v1/chat`, the direct conversational endpoint.
- [app/api/v1/bridge_router.py](/D:/Repo/chatbot/dummy-chat-bot/app/api/v1/bridge_router.py) -
  `POST /webhook/wa-bridge` for text and
  `POST /webhook/wa-bridge/media` for receipt/deposit uploads.
- [app/api/v1/dashboard_router.py](/D:/Repo/chatbot/dummy-chat-bot/app/api/v1/dashboard_router.py) -
  Configuration, AI chat simulator with OCR attachment support, WhatsApp bridge
  controls, database status, bot queue management, live chat handoffs, pending
  booking review, receipt OCR testing, and deposit proof approvals.

### Domain and service layer

- [app/models/booking.py](/D:/Repo/chatbot/dummy-chat-bot/app/models/booking.py) -
  SQLAlchemy models and enums: `Service`, `OwnerSlot`, `Booking` (with
  6-character primary key, `AIVerdict`, `DepositStatus`), `DepositProof` (with
  OCR fields), `ChatSession`, and `BotConfiguration`.
- [app/schemas/booking.py](/D:/Repo/chatbot/dummy-chat-bot/app/schemas/booking.py) -
  Pydantic request and response schemas.
- [app/services/booking_service.py](/D:/Repo/chatbot/dummy-chat-bot/app/services/booking_service.py) -
  Availability calculation, alternative slot search, 6-character ID generation/normalization,
  conflict validation, booking creation/replacement, admin approval/rejection,
  and cancellation.
- [app/services/ai_agent.py](/D:/Repo/chatbot/dummy-chat-bot/app/services/ai_agent.py) -
  PII-safe Gemini orchestration, Automatic Function Calling (AFC) tools,
  language selection gating, bot queue enforcement, rate limiting, custom slash
  commands, and automated live chat handoffs on timeout or failure.
- [app/services/session_service.py](/D:/Repo/chatbot/dummy-chat-bot/app/services/session_service.py) -
  Persists masked conversation history, customer PII vault, language preferences,
  single-slot bot queue tickets, live chat queue tickets, and model reply feedback.
- [app/services/pii_scrubber.py](/D:/Repo/chatbot/dummy-chat-bot/app/services/pii_scrubber.py) -
  Extracts sensitive values (names, phone numbers, WhatsApp LIDs, allergies) into
  a local session vault before sending masked text to Gemini.
- [app/services/deposit_service.py](/D:/Repo/chatbot/dummy-chat-bot/app/services/deposit_service.py) -
  Validates file types (PDF, JPEG, PNG, WebP) and 10 MB limit, uploads to
  Cloudinary, and links `DepositProof` to the corresponding active booking.
- [app/services/ocr_service.py](/D:/Repo/chatbot/dummy-chat-bot/app/services/ocr_service.py) -
  `ReceiptOCRService` extracts transaction date/time, reference ID, amount, and
  recipient name using PDF extraction, Tesseract OCR with image preprocessing,
  and Gemini Vision fallback.
- [app/services/ai_controls.py](/D:/Repo/chatbot/dummy-chat-bot/app/services/ai_controls.py) -
  `AIUsageLimiter` enforces `.env` limits sized for the Gemini free tier:
  `AI_GLOBAL_PER_MINUTE` (8, over it -> "send again in a minute", no live chat),
  `AI_GLOBAL_PER_DAY` (450) and `AI_CUSTOMER_PER_DAY` (40) (over either -> live chat).
  Days follow the salon clock.

### Frontend and bridge

- [app/static/dashboard.html](/D:/Repo/chatbot/dummy-chat-bot/app/static/dashboard.html) -
  Single-page control panel: bot settings, prompt editing, WhatsApp QR/connection
  management, chat simulator with receipt upload, bot queue viewer, live chat
  queue viewer, pending AI booking approvals, and deposit proof review.
- [wa_bridge/server.js](/D:/Repo/chatbot/dummy-chat-bot/wa_bridge/server.js) -
  Baileys WhatsApp connection, QR state streaming, message filtering, prefix
  enforcement, media downloading & forwarding, periodic bot state sync, and
  outbound message delivery (`/send-message`).
- [wa_bridge/auth_info_baileys/](/D:/Repo/chatbot/dummy-chat-bot/wa_bridge/auth_info_baileys/) -
  Persisted WhatsApp credentials; never expose or commit its contents.

### Startup and scripts

- [start.ps1](/D:/Repo/chatbot/dummy-chat-bot/start.ps1) - PowerShell script that
  validates/creates `.venv`, installs Python requirements, checks Node modules,
  and starts both FastAPI and the Baileys bridge in tandem.
- [start.bat](/D:/Repo/chatbot/dummy-chat-bot/start.bat) - Batch launcher wrapper
  for `start.ps1`.
- [test_chat.py](/D:/Repo/chatbot/dummy-chat-bot/test_chat.py) - Interactive CLI
  chat console for testing the AI agent locally.

### Database and migrations

- [supabase/migrations/20261117131000_initial_booking_schema.sql](/D:/Repo/chatbot/dummy-chat-bot/supabase/migrations/20261117131000_initial_booking_schema.sql) -
  Core PostgreSQL schema and seed data.
- [supabase/migrations/20261117160000_deposit_proofs.sql](/D:/Repo/chatbot/dummy-chat-bot/supabase/migrations/20261117160000_deposit_proofs.sql) -
  `customer_jid` and `deposit_proofs` table.
- [supabase/migrations/20261118150000_six_character_booking_ids.sql](/D:/Repo/chatbot/dummy-chat-bot/supabase/migrations/20261118150000_six_character_booking_ids.sql) -
  Migrates booking IDs to compact 6-character strings.
- [supabase/migrations/20261118154500_database_bot_configuration.sql](/D:/Repo/chatbot/dummy-chat-bot/supabase/migrations/20261118154500_database_bot_configuration.sql) -
  `bot_configuration` table for database-backed settings.
- [supabase/migrations/20261118170000_deposit_proof_ocr.sql](/D:/Repo/chatbot/dummy-chat-bot/supabase/migrations/20261118170000_deposit_proof_ocr.sql) -
  OCR extraction columns on `deposit_proofs`.
- [booking.db](/D:/Repo/chatbot/dummy-chat-bot/booking.db) -
  Local SQLite database. Contains test/development data; do not upload customer records.

## Main request flows

### Direct chat or mobile app chat

1. Client sends `POST /api/v1/chat` with `session_id`, `message`, and `channel`.
2. `chat_router` initializes `AIAgentService` and calls `process_message`.
3. **Language Selection Check**: If the session has no language chosen, the agent
   responds with a bi-lingual language selection menu (1. English / 2. Bahasa Melayu).
4. **Live Chat Guard**: If `live_chat_active` is true (set from the dashboard), the agent
   remains silent without invoking Gemini.
5. **Bot Queue Guard**: The agent invokes `SessionService.assign_bot_queue_ticket`.
   Only the single customer holding the active ticket enters the AI flow; any
   other customer receives a waiting message with their turn number and current number.
6. **Rate Limiting**: `AIUsageLimiter` checks global and per-customer request counts.
7. **Built-in & Slash Commands**:
   - `/help`: Lists system and custom slash commands.
   - `/livechat`: Releases the bot queue and transitions the session to human handoff.
   - `/end`, `/reset`, `/clear`: Ends the conversation (history kept) and releases the bot queue.
   - Custom commands defined in `bot_configuration` inject prompt instructions.
8. **PII Scrubbing**: `PIIScrubberService` extracts sensitive values into the local
   vault (`ChatSession.context_data["pii_vault"]`) and masks the text before Gemini sees it.
9. **Gemini AFC Execution**: Gemini receives masked history, system instructions,
   and 6 booking tools:
   - `get_business_info`
   - `check_availability`
   - `find_alternative_slots`
   - `create_booking` (hydrates real name/phone from vault, always creates `PENDING`)
   - `list_my_bookings` / `lookup_my_bookings` (only bookings from the sender's WhatsApp number/JID, BR-08; no name, phone or notes are returned to Gemini)
   - `cancel_booking` (two-step: non-refundable deposit warning, then `confirmed=true`; <24h notice creates an owner `change_request` notification instead)
   - `reschedule_booking` (re-checks BR-01..BR-03; <24h notice needs owner approval)
   - `escalate_to_owner` (out-of-scope questions, complaints, payment disputes -> recorded reply + owner email)
   `create_booking` also takes Gemini's advisory `ai_verdict`/`ai_reason` (FR-10); invalid output falls back to the backend rule result.
10. **Error and Timeout Fallback**: If Gemini times out (`AI_TIMEOUT_SECONDS`), Google
    rejects the call for quota (429), any other Gemini error occurs, or the reply is empty,
    the customer gets `RECORDED_MESSAGE` (the message is recorded and sent to Claudia), or on a
    timeout `SLOW_MESSAGE` (the bot is busy; the message is recorded for Claudia's review), and no
    live chat is queued. `owner_email.email_ai_failure` emails the owner the customer's message
    and the reason. A booking or cancel/reschedule request already saved that turn keeps its
    fixed message instead. Other Gemini errors also record `AI_CHECK_SKIPPED` on that booking.
    The same recorded reply + email (`record_for_owner`) is used when Gemini escalates (or writes
    "Claudia will reply shortly" itself), when the daily AI limit is reached, when the customer
    sends `/livechat`, and when message processing crashes. The bot never opens a live-chat queue.
11. **Hydration & Output**: Response text is saved masked in history, then hydrated
    with vault values before returning to the caller.

### WhatsApp conversation via Baileys bridge

1. Incoming message arrives at [wa_bridge/server.js](/D:/Repo/chatbot/dummy-chat-bot/wa_bridge/server.js).
2. Filter ignores messages with timestamps earlier than the bridge startup timestamp.
3. Every personal message is forwarded; no trigger word is needed. The backend ignores
   senders listed in the `ignored_numbers` setting.
4. Bridge resolves sender phone:
   - Direct `@s.whatsapp.net` phone number.
   - Alternative payload fields (`remoteJidAlt`, `senderPn`, `participant`).
   - Baileys internal signal repository LID mapping (`getPNForLID`) for privacy-masked `@lid` accounts.
5. Bridge posts to `/webhook/wa-bridge` on FastAPI.
6. FastAPI maps the sender to a `wa_<identifier>` session and calls `AIAgentService`.
7. Outgoing text is sent back through `sock.sendMessage`.
8. Images and documents (deposit proofs) are downloaded by the bridge and posted
   as multipart form data to `/webhook/wa-bridge/media`.

### Booking creation and owner approval lifecycle

1. **AI Creation**:
   - Customer provides date, time, name, and phone.
   - Gemini executes `create_booking`.
   - The booking is assigned a unique 6-character ID (`Booking.id`).
   - The booking is saved with status `PENDING` and an advisory `ai_verdict = APPROVE`.
   - If the session already had a `last_booking_id` matching the customer, date,
     and service, it is replaced to prevent accidental duplicates during rescheduling.
2. **Owner Review in Dashboard**:
   - Pending bookings appear in the dashboard under "Customer booking approvals"
     (`GET /api/v1/dashboard/ai-requests`).
   - **Approve deposit proof** (`POST /deposit-proofs/{id}/approve`) records the RM15 deposit
     and confirms the booking (BR-04). `ai-requests/{id}/approve` refuses to confirm while
     the deposit is outstanding (when deposits are required).
   - **Reject**: Owner calls `POST /api/v1/dashboard/ai-requests/{booking_id}/reject`
     with a cancellation reason. Status updates to `CANCELLED`. Customer is notified via WhatsApp.
   - **Override**: Owner can override an AI verdict without confirming.

### Deposit proof and receipt OCR flow

When `receive_receipts` is enabled (a receipt is optional; the owner's approval alone confirms a booking):

1. Customer uploads a PDF or image receipt via WhatsApp or dashboard simulator.
2. Bridge forwards the file to `POST /webhook/wa-bridge/media`.
3. `deposit_service.save_deposit_proof`:
   - Validates file type (PDF, JPEG, PNG, WebP) and 10 MB size limit.
   - Finds the active `PENDING` booking associated with the session.
   - Uploads the file to Cloudinary under the `depo_receipts` folder.
   - Runs `ReceiptOCRService.extract` on the file content.
   - Saves `DepositProof` record with `ocr_date`, `ocr_reference_id`, `ocr_amount`,
     `recipient_name`, and `ocr_text`.
4. Admin reviews the proof in the dashboard (`GET /api/v1/dashboard/deposit-proofs`).
   OCR extracted fields and original receipt can be inspected side-by-side.
5. Admin approves (`POST /deposit-proofs/{id}/approve`) or rejects
   (`POST /deposit-proofs/{id}/reject`), updating `deposit_status` and notifying
   the customer via WhatsApp.

### Passing a message to the owner (no live chat)

1. Triggers: `/livechat`, Gemini's `escalate_to_owner` (or a "Claudia will reply shortly" reply),
   the daily AI limit, Gemini timeout/quota/error/empty reply, or a crash while processing.
2. `ai_agent.record_for_owner` saves `RECORDED_MESSAGE` (or `SLOW_MESSAGE` on a timeout) to the
   chat history, returns it to the customer, and `owner_email.email_ai_failure` emails the owner
   the customer's message ("Needs your reply" for escalations and `/livechat`).
3. The customer can keep chatting with the bot; Claudia replies on WhatsApp herself.
4. The dashboard can still set `live_chat_active`; while it is set the bot stays silent.

## Database models (12-Table Schema)

### `customers`
Normalised customer record:
- `id`: integer primary key (auto-increment).
- `whatsapp_phone`: unique indexed phone number.
- `name`: customer full name.
- `created_at`: registration timestamp.

### `customer_profiles`
1-to-1 extended customer preferences:
- `id`: integer primary key.
- `customer_id`: unique foreign key to `customers.id`.
- `preferred_nail_shape`: e.g. Almond, Square, Coffin, Oval.
- `allergy_alert`: sensitive monomer, acrylic, or latex warnings.
- `treatment_notes`: salon preferences and client history notes.

### `services`
Bookable appointment types:
- `id`: integer primary key.
- `name`: service name (e.g. Consultation, Haircut, Nail Art).
- `description`: service description.
- `duration_minutes`: duration used for slot scheduling.
- `price`: service price in RM / dollars.
- `service_type`: service category identifier.
- `is_active`: whether the service is open for booking.

### `designs`
Nail style and design portfolio:
- `id`: integer primary key.
- `service_id`: foreign key to `services.id`.
- `title`: design title (e.g. Cat Eye Velvet, Ombre Chrome).
- `image_url`: link to sample image.

### `inventory_items` & `service_item_usages`
Supply inventory tracking and per-service consumption:
- `inventory_items`: `id`, `name`, `unit`, `quantity`, `reorder_level`.
- `service_item_usages`: `service_id` (FK), `item_id` (FK), `quantity_used`.

### `owner_slots`
The only times the bot may offer, set by the owner in MANIS (replaces `business_schedules`):
- `id` (uuid), `slot_date`, `start_time`, `end_time` (`end_time > start_time`).
- `service_id`: optional FK to `services`; NULL means any service.
- `is_active`: hide a slot without deleting it.
- Unique `(slot_date, start_time, service_id)` (NULLs not distinct).
- `appointments.slot_id` points at the slot a booking took; a partial unique index on it
  (status Pending / Confirmed / Cancellation Requested / Reschedule Requested) means one live
  booking per slot.

### `appointments` (aliased as `Booking`)
Appointment records (formerly `bookings` table):
- `id`: compact 6-character uppercase alphanumeric string (e.g. `H9T2M4`).
- `service_id`: foreign key to `services.id`.
- `customer_id`: foreign key to `customers.id`.
- `design_id`: optional foreign key to `designs.id`.
- Denormalised customer fields (`customer_name`, `customer_phone`, `customer_jid`, `customer_email`).
- `booking_date`: date of appointment (indexed).
- `start_time`, `end_time`: slot boundaries (split columns preserved).
- `status`: `PENDING`, `CONFIRMED`, or `CANCELLED`.
- `channel`: `WHATSAPP`, `FLUTTER_APP`, `ADMIN`, or `WEB`.
- `ai_verdict`: `APPROVE`, `REJECT`, or `AI_CHECK_SKIPPED`.
- `ai_reason`: explanation text for AI review.
- `deposit_status`: `UNPAID`, `RECEIVED`, or `REJECTED`.
- `pending_expires_at`, `reviewed_at`, `reviewed_by`, `cancel_reason`.

### `deposit_proofs`
Receipt documents attached to appointments:
- `id`: UUID primary key.
- `booking_id`: foreign key to `appointments.id` (6-char ID, cascade delete).
- `file_name`, `stored_path`, `content_type`, `status`.
- `ocr_date`, `ocr_reference_id`, `ocr_amount`, `recipient_name`, `ocr_text`.

### `sales`
Financial transactions attached to completed appointments:
- `id`: integer primary key.
- `appointment_id`: foreign key to `appointments.id`.
- `service_type`: category of service rendered.
- `amount_rm`: payment total.
- `payment_method`: e.g. DuitNow, TNG, Cash, Card.
- `paid_at`: payment completion timestamp.

### `notifications`
Customer reminder and alert log:
- `id`: integer primary key.
- `customer_id`: foreign key to `customers.id`.
- `appointment_id`: optional foreign key to `appointments.id`.
- `type`: `reminder` or `low_stock`.
- `channel`: `whatsapp` or `push`.
- `scheduled_at`, `sent_at`, `content`.

### `chat_messages` (aliased as `ChatSession`)
Normalized per-message history (fully replacing the previous single JSON blob per session):
- `id`: integer primary key.
- `customer_id`: optional foreign key to `customers.id`.
- `session_id`: conversation identifier (e.g. `wa_60123456789`).
- `channel`: `WHATSAPP`, `FLUTTER_APP`, etc.
- `sender`: `customer`, `bot`, or `system`.
- `content`: message text.
- `feedback`: `ok` or `wrong` (with `feedback_by`, `feedback_reason`).
- `context_data`: JSON payload for session-level state and PII vault on system rows.
- `created_at`: timestamp.

### `bot_configuration`
Dynamic settings with structured columns + legacy JSON fallback:
- Columns: `model_name`, `temperature`, `default_timezone`, `whatsapp_bot_enabled`, `receive_receipts`, `system_prompt`, `faq_context`.
- `config_data`: JSON for settings without their own column (e.g. `ignored_numbers`, `custom_commands`).

### `faq_entries`
Structured knowledge base entries:
- `faq_id`: uuid primary key.
- `question`, `answer`, `updated_at`.

## Configuration

Configuration is managed hierarchically:
1. Environment variables from `.env` via [app/core/config.py](/D:/Repo/chatbot/dummy-chat-bot/app/core/config.py).
2. Dynamic bot configuration from the database `bot_configuration` table.
3. Fallback to [bot_config.json](/D:/Repo/chatbot/dummy-chat-bot/bot_config.json) when database record is unavailable.

Key settings:

- `DATABASE_URL` - SQLite (`sqlite:///./booking.db`) for local dev, Supabase PostgreSQL in deployment.
- `GEMINI_API_KEY` - required for Gemini conversational AI.
- `DEFAULT_TIMEZONE` - defaults to `Asia/Singapore`.
- `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` - required for deposit proof uploads.
- `WA_BRIDGE_URL` - defaults to `http://127.0.0.1:3000`.
- `FASTAPI_WEBHOOK_URL` - defaults to `http://127.0.0.1:8000/webhook/wa-bridge`.
- `whatsapp_bot_enabled` - dynamic toggle to pause/resume WhatsApp bot replies.
- `ignored_numbers` - WhatsApp numbers the bot never replies to.
- `receive_receipts` - allow receipt upload in chat.
- `custom_commands` - custom slash commands (e.g. `/services`, `/hours`, `/pricing`).

> [!WARNING]
> Do not commit `.env`, API keys, customer data in `booking.db`, or WhatsApp credentials in `wa_bridge/auth_info_baileys/`.

## Running locally

### Recommended: All-in-one launcher

Run the startup script from PowerShell:

```powershell
.\start.ps1
```

Or from Command Prompt:

```cmd
start.bat
```

The script automatically sets up `.venv`, installs/updates pip and requirements,
verifies `wa_bridge/node_modules`, and launches both FastAPI and the WhatsApp bridge.

### Manual launch

1. Activate virtual environment and start FastAPI:
   ```powershell
   .\.venv\Scripts\activate
   uvicorn app.main:app --reload --port 8000
   ```

2. In a second terminal, start the WhatsApp bridge:
   ```powershell
   cd wa_bridge
   npm install
   node server.js
   ```

### Key URLs and endpoints

- `http://127.0.0.1:8000/` - Admin dashboard.
- `http://127.0.0.1:8000/docs` - FastAPI interactive OpenAPI documentation.
- `http://127.0.0.1:8000/health` - Backend health check.
- `http://127.0.0.1:3000/status` - WhatsApp bridge connection status.
- `http://127.0.0.1:3000/qr` - Current WhatsApp QR code endpoint.

The standalone interactive CLI chat simulator:

```powershell
.\.venv\Scripts\python.exe test_chat.py
```

## Validation expectations

To validate changes:

1. **Python compilation**:
   ```powershell
   .\.venv\Scripts\python.exe -m compileall -q app
   ```

2. **Git diff check**:
   ```powershell
   git --no-pager diff --check
   ```

3. **Database safety**:
   Use an isolated temporary SQLite database or mocks for new automated tests.
   Never run destructive operations against the live [booking.db](/D:/Repo/chatbot/dummy-chat-bot/booking.db).

Follow [workflow.md](/D:/Repo/chatbot/dummy-chat-bot/workflow.md) for the
request-to-change process.

## Change conventions and gotchas

- **Salon rules (BookingService)**: the bot offers only active `owner_slots` rows (`_open_slots`):
  for the service (or any service), long enough for `duration_max`, not started, and not overlapped
  by a held booking. No daily cap and no opening hours: the owner's slots decide. No past dates,
  3h lead time (in `ai_agent`), Postgres advisory lock per day on writes.
  First come, first served: Pending holds its slot like Confirmed (`HOLDING_STATUSES` =
  `ACTIVE_STATUSES`), so a later request gets `slot_taken` + the nearest owner slots
  (`find_alternative_slots` / `_alternatives`, which only look at dates that have slots via
  `slot_dates`). `create_booking` sets `slot_id`; the unique index turns a same-instant race into
  the same "unavailable" error. Every attempt is logged to the activity feed (`record_event`
  kind `booking`, outcome `won` / `taken`). There is no standby/backup.
- **"booked for X"**: `_process_message` catches `BOOKED_FOR_RE` before the AI call and asks
  1️⃣ date/time or 2️⃣ someone else (no AI call; `booked_for_phrase` in the session context). The
  next "1"/"2" is rewritten via `BOOKED_FOR_ANSWER` and goes to the AI; any other reply clears it.
  Unpaid Pending requests expire after 24h (`app/core/maintenance.py`, every 5 min, which also
  frees idle bot-queue holders after 5 min and deletes chat messages older than 30 days).
- **Bridge key**: the bridge and FastAPI share `WA_BRIDGE_API_KEY` (`X-Bridge-Key` header) for
  `/webhook/wa-bridge*` and the bridge's `/send-message`. Send WhatsApp text via
  `session_service.send_whatsapp_text`. The bridge ignores `fromMe` (owner) messages.
- **Rule checks**: `.venv\Scripts\python.exe tests\check_bot_rules.py` (temp SQLite + fake Gemini).
- **6-character booking IDs**: `Booking.id` is a 6-character string from alphabet
  `ABCDEFGHJKMNPQRSTUVWXYZ23456789`. Do not assume integer or 36-character UUID IDs.
  Always normalize user-provided booking IDs with `BookingService.normalize_booking_id`.
- **Pending-by-default bookings**: AI-created bookings are always `PENDING`. Confirmation
  requires owner approval via the dashboard. Never send a message stating that a
  booking is confirmed unless the status is actually `CONFIRMED`.
- **Bot Queue**: The AI bot enforces single-occupancy (`SessionService.assign_bot_queue_ticket`).
  Always release the bot queue (`SessionService.release_bot_queue`) when ending a session,
  clearing a session, or transitioning to live chat. When a slot is released or an admin
  advances the queue, the next customer in line is automatically promoted, notified
  that their turn has arrived, and greeted via WhatsApp outbound message (`/send-message`).
- **End Command**: Any message mentioning `/end` anywhere (e.g. `Nevermind /end`, `okay thank you /end`, `/end`)
  (or "9" after a menu offering 9️⃣) ends the conversation: `SessionService.pause_session` releases
  the bot queue and resets the in-memory state but keeps the chat history; the goodbye
  (`CHAT_ENDED_MESSAGE`, with the "monitored by Claudia" notice) is saved, and Gemini's history
  starts after it. The maintenance job ends conversations idle for `CHAT_IDLE_END_MINUTES`
  (default 60) the same way with `CHAT_IDLE_ENDED_MESSAGE` (`end_idle_conversations`).
- **Bi-lingual Support**: First-turn messages route through language selection.
  Ensure messages respect `_active_language` (`EN` vs `MS`).
- **PII Boundary**: Customer phone, name, LIDs, and allergy notes must never be
  sent to Gemini in raw form. Always scrub before model calls and re-hydrate only
  on reply delivery.
- **WhatsApp Bridge Rules**:
  - Only processes and replies to direct personal messages (strictly rejects and ignores all group chats `@g.us`, broadcast lists `@broadcast`, and newsletters `@newsletter` for privacy and security).
  - Replies to every personal chat except `ignored_numbers`.
  - Whitelisted direct commands: `/end`, `/reset`, `/livechat`, `/help`, numbered choices,
    and language selections.
  - Resolves real phone number from JID or signal repository LID mapping.
  - Syncs `whatsapp_bot_enabled` setting with FastAPI periodically.
- **SQLAlchemy Rollback**: Always roll back `db.rollback()` in exception handlers
  before returning fallback responses, keeping the session reusable for subsequent requests.

## Quick change checklist

```text
[ ] Identify the route, service, model, schema, or bridge entry point.
[ ] Check impact on 6-char booking IDs, bot queue, live chat, or language handling.
[ ] Preserve the PII scrubbing and hydration boundary.
[ ] Make the smallest scoped change.
[ ] Add or run a focused verification check.
[ ] Run Python compilation: .\.venv\Scripts\python.exe -m compileall -q app.
[ ] Run git diff --check.
[ ] List changed files and verification results.
```
