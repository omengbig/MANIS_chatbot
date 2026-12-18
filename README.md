# Universal AI Booking Engine & Multi-Channel Chatbot Backend
*(Personal WhatsApp + Flutter Mobile App + Web API + Supabase)*

---

## 1. Project Overview & System Architecture

This project is a **centralized, headless booking and conversational AI backend** built with **FastAPI** and backed by **Supabase (PostgreSQL)**. It manages its own internal database for bookings, business schedules, and availability, exposing standard REST APIs for:
1. **Personal WhatsApp Numbers** (via a local Node.js `@whiskeysockets/baileys` QR bridge) — zero-cost, no Twilio account or Meta business verification required.
2. **Flutter Mobile Applications** (or web dashboards) for direct visual calendar booking, reservation management, and in-app AI chat.
3. **Conversational AI Engine** with **Google Gemini (`gemini-3.5-flash-lite`)** powered by **Automatic Function Calling (AFC)**.

```
                      ┌───────────────────────────────────────┐
                      │          Flutter Mobile App           │
                      │  - Visual Booking / Calendar Screen   │
                      │  - In-App AI Chat Window              │
                      │  - Admin View (Manage Bookings)       │
                      └───────────────────┬───────────────────┘
                                          │ REST API (JSON)
                                          ▼
┌─────────────────────────┐      ┌────────────────────────────────────────────────────────┐
│  Personal WhatsApp User │      │                 FastAPI Python Backend                 │
│  (Scan QR via Baileys)  │─────►│                                                        │
└─────────────────────────┘ HTTP │ 1. REST API Layer (/api/v1/bookings, /api/v1/chat)     │
                            POST │ 2. Webhook Ingestion (/webhook/wa-bridge)              │
                                 │ 3. Core Booking Engine (Slots, Conflicts, Alternatives)│
                                 │ 4. Gemini AI Agent (Automatic Tool Calling)            │
                                 └────────────────────────┬───────────────────────────────┘
                                                          │
                                                          ▼ (Pooler Port 5432)
                                               ┌──────────────────────┐
                                               │ Supabase (Postgres)  │
                                               │ - services           │
                                               │ - business_schedules │
                                               │ - bookings           │
                                               │ - chat_sessions      │
                                               └──────────────────────┘
```

---

## 2. End-to-End Data Flow

1. **User messages on WhatsApp**: A user sends `What time slots are open this Friday?` to your personal WhatsApp number.
2. **Baileys (Node.js) intercepts**: Acting as a linked WhatsApp Web device over WebSockets, Baileys catches the message.
3. **HTTP POST Forwarding**: Node.js filters out old offline messages, skips group chats, and makes an HTTP POST to FastAPI (`/webhook/wa-bridge`).
4. **FastAPI & Gemini Processing**:
   - FastAPI loads recent chat history from Supabase.
   - Forwards the prompt to **Google Gemini**.
   - Gemini detects intent and calls Python tools (`check_availability` / `create_booking`).
5. **Supabase Query & Mutation**: Python executes queries against your live Supabase PostgreSQL instance (preventing double-bookings and generating alternative slots if busy).
6. **Reply Sent Back**: Gemini formats the response, returns it to FastAPI, which hands it to Node.js, and Baileys sends the WhatsApp text back to the customer.

---

## 3. Technology Stack & Why It Was Chosen

| Technology | Role | Why It Was Chosen |
| :--- | :--- | :--- |
| **Python 3.13 + FastAPI** | Core Web Framework & Data Handler | Extremely fast async processing, automatic Swagger docs (`/docs`), robust Pydantic v2 validation. |
| **Supabase (PostgreSQL)** | Cloud Database & Persistence | ACID relational integrity (prevents double-booking), instant web dashboard table viewer, cloud-hosted. |
| **SQLAlchemy 2.0 + Psycopg 3** | Database ORM & Driver | Clean object mapping, pooling support via Supabase IPv4 pooler (`port 5432`). |
| **Google Gemini (`gemini-3.5-flash-lite`)** | Conversational AI & NLP | High speed, cost-effective, native Automatic Function Calling (AFC), and context-aware date injection. |
| **Node.js + Baileys (`@whiskeysockets/baileys`)** | WhatsApp QR Bridge | 100% free, allows using your **personal phone number**, no Twilio sandbox keywords or fees. |
| **Flutter Ready (Dart Client)** | Client Integration | Sample client implementation (`examples/flutter_booking_client.dart`) connecting to the same backend. |

---

## 4. REST API Endpoints

### Web Management Dashboard & QR Login UI
* Open **`http://127.0.0.1:8000/`** in your browser to access the all-in-one management UI:
  - 📱 **WhatsApp QR Code & Session Monitor**: Live interactive QR code display, status polling, reconnect, and logout.
  - 🔑 **API Key & Model Tuning**: Change Gemini API key directly from the browser, switch models (`gemini-3.5-flash-lite`, `gemini-2.5-flash`, `gemini-2.5-pro`), adjust temperature and timezone.
  - 📚 **FAQ & Knowledge Context**: Edit business hours, pricing, policies, and system persona instructions.
  - 💬 **Test Chat Simulator**: Talk with your AI booking bot in real-time right inside your browser.
  - 📊 **Live Bookings Table**: Monitor today's reservations and customer details.

The editable system instructions are stored in [`system_prompt.txt`](system_prompt.txt).
`bot_config.json` contains non-secret settings and the `system_prompt_file` reference.
The Gemini API key is read from `GEMINI_API_KEY` in the ignored `.env` file.

AI message limits (optional `.env` lines; defaults fit the Gemini free tier, and backend
menus don't count):

```
AI_GLOBAL_PER_MINUTE=8    # all customers; over it the customer is asked to send again in a minute
AI_GLOBAL_PER_DAY=450     # all customers; over it chats go to Claudia's live chat
AI_CUSTOMER_PER_DAY=40    # per customer; over it the chat goes to Claudia's live chat
```

With billing enabled on the Gemini key, raise them (for example 60 / 5000 / 60).

`CHAT_IDLE_END_MINUTES=60` (optional): a conversation with no reply for this long is closed with a
goodbye. Ending a chat ("9️⃣ End chat", `/end`, or this timeout) keeps its messages for review.

Slots: only bookings Claudia has confirmed hold a slot and count toward the 5-a-day cap. A slot
with an unconfirmed request is still offered; a later request for it is saved as a backup and the
customer is offered the other open times. Approving the first request cancels its backups and
asks those customers to choose another slot.

### Booking Management Endpoints (For Flutter UI & Admin)
* `GET /api/v1/bookings/services` — List appointment services and durations.
* `GET /api/v1/bookings/availability?target_date=YYYY-MM-DD&service_id=1` — Returns open slots.
* `POST /api/v1/bookings` — Create a new reservation directly from mobile UI.
* `GET /api/v1/bookings` — List bookings (filterable by customer phone or date).
* `PATCH /api/v1/bookings/{id}/cancel` — Cancel an appointment.

### In-App AI Chat Endpoint (For Flutter Chat Screen)
* `POST /api/v1/chat` — Body: `{"session_id": "...", "message": "...", "channel": "FLUTTER_APP"}`

### WhatsApp Messaging Webhooks
* `POST /webhook/wa-bridge` — Receives forwarded messages from the local Baileys personal WhatsApp bridge.

---

## 5. How to Run Locally

### Prerequisites
- Python 3.11+
- Node.js v18+

### Step 1: Start FastAPI Backend
In your first terminal:
```powershell
.\.venv\Scripts\Activate.ps1
python -m uvicorn app.main:app --reload --port 8000
```
If the virtual environment does not exist, run `.\start.bat` once. It creates
`.venv`, installs `requirements.txt`, installs the WhatsApp bridge dependencies,
and starts both services.
- Open **Web Management Dashboard & QR Login**: [http://127.0.0.1:8000](http://127.0.0.1:8000) or [http://127.0.0.1:8000/dashboard](http://127.0.0.1:8000/dashboard)
- Open **Swagger API Docs**: [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)

### Step 2: Start WhatsApp QR Bridge
In a second terminal:
```powershell
cd wa_bridge
node server.js
```
- A QR code will display in the terminal.
- Open WhatsApp on your phone $\rightarrow$ **Settings** $\rightarrow$ **Linked Devices** $\rightarrow$ **Link a Device** $\rightarrow$ Scan the QR code.
- Your personal phone is now live!

### Step 3: Interactive CLI Testing (Alternative)
In a third terminal:
```powershell
.\.venv\Scripts\Activate.ps1
python test_chat.py
```

---

## 6. Deploying the Database to Supabase

The initial PostgreSQL migration is available at
`supabase/migrations/20261117131000_initial_booking_schema.sql`.

For a new Supabase project, open the Supabase SQL Editor, paste the migration
contents, and run it once. Then configure the API with that project's
PostgreSQL connection string in `DATABASE_URL`. The migration creates the
`services`, `business_schedules`, `bookings`, and `chat_sessions` tables and
seeds the initial services and weekly hours. Application startup only creates
missing tables; it does not recreate records after they are deleted.

Apply later migrations in `supabase/migrations/` as well. The deposit-proof
migration adds pending booking proof records and the booking WhatsApp JID.
All customer bookings remain `PENDING` until an owner reviews them in the
dashboard. The dashboard's **Deposit requirement** switch controls whether
the owner must verify a receipt before approval; owner approval is required in
both modes. Approval changes the booking to `CONFIRMED` and sends a WhatsApp
notification. Cancellation requires an owner-provided reason and also sends a
customer notification. Receipt files are uploaded to Cloudinary, so configure
its three credentials in `.env`.

`SUPABASE_URL` alone is not a database connection. If it is present,
`DATABASE_URL` must also be set to the Supabase PostgreSQL connection string;
otherwise the API refuses to start instead of silently writing bookings to the
local `booking.db` file.

If `db.<project-ref>.supabase.co` cannot resolve or connect from your network,
use the connection string from Supabase Dashboard > Connect > Session pooler.
It normally uses a host like `aws-0-<region>.pooler.supabase.com`, port `6543`,
and must include `sslmode=require`. Encode reserved characters in the database
password before placing it in the URL.

Do not upload `booking.db`, customer records, `.env`, or API keys to another
person's project. Each deployment should use its own Supabase credentials and
secrets.

---

## 7. How to Test on WhatsApp

To prevent the bot from replying to casual personal conversations, the bot is configured with safety rules:
1. **Startup Filter:** It ignores all old offline messages sent before `node server.js` booted.
2. **Ignore list:** It replies to every personal chat except the numbers in Dashboard > Settings > *Never auto-reply to these numbers*. Group chats are always ignored.

### Example Test Commands:
* `What time slots are open this coming Friday?`
* `Please book the 2:00 PM slot under Sarah Lee, phone +60123334455`
* `Can I book this Friday at 2:00 PM under John Tan?` *(Tests conflict detection and suggests alternatives)*
* `What bookings do I have under +60123334455?`

## Owner app (MANIS): notify customers and send receipts

MANIS adds requests to the `customer_message_requests` table in Supabase. The bot checks it every
3 seconds, messages the booking's customer and records the result, so the phone running MANIS never
has to reach the bot. Both must use the same Supabase project; the bot creates the table at startup.

Set the owner's MANIS login in `.env` and restart both services:

```
OWNER_EMAILS=owner@example.com
```

If WhatsApp is offline or the bot is switched off, requests wait for up to 24 hours.

To test without WhatsApp, book as a test customer in **Test the bot**, then confirm the booking or
send its receipt from MANIS. The message or picture appears in that test chat.

## Appointment reminders

24 hours before a confirmed appointment, the bot messages the customer on WhatsApp and emails the owner.
It checks every 5 minutes, catches up after being off, and never sends the same reminder twice. A booking
made less than 24 hours ahead gets none; a rescheduled booking gets a new one. Sent reminders are listed
in Dashboard > Notifications; problems appear in Live activity.

Add the email account to `.env` and restart. Gmail needs an app password (Google Account > Security >
2-Step Verification > App passwords), not the normal password. Without it, only WhatsApp reminders go out.

```
OWNER_EMAILS=owner@example.com
SMTP_USER=salon@gmail.com
SMTP_PASSWORD=your-app-password
```

For another provider, also set `SMTP_HOST`, `SMTP_PORT` and, if it differs from the login, `SMTP_FROM`.

## Checks

Run the checks from a folder without a `.env`, so they can't load your real settings.
