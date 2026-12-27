# MANIS WhatsApp Booking Bot

The WhatsApp booking assistant and backend for **MANIS** (Manicure Appointment Management and Inventory System), built for by.cashlyn, a home-based nail salon in Siburan, Sarawak.

Customers chat with the salon's WhatsApp number. An AI assistant (Google Gemini) answers questions, shows services and free slots, and records booking requests. The owner, Claudia, approves or rejects every request in the MANIS app or in this project's browser dashboard.

---

## 1. How it fits together

```
 Customer's WhatsApp
        │
        ▼
 ┌──────────────────────┐  POST /webhook/wa-bridge   ┌───────────────────────────┐
 │ WhatsApp bridge      │ ─────────────────────────► │ FastAPI backend           │
 │ Node.js + Baileys    │      (X-Bridge-Key)        │ Python, port 8000         │
 │ port 3000, wa_bridge/│ ◄───────────────────────── │ - AI assistant            │──► Google Gemini API
 └──────────────────────┘        reply text          │ - booking rules           │
                                                     │ - dashboard (browser)     │
                                                     │ - reminders, message queue│
                                                     └─────────────┬─────────────┘
                                                                   │ PostgreSQL
                                                                   ▼
 ┌──────────────────────┐   Supabase client     ┌──────────────────────────────┐
 │ MANIS owner app      │ ────────────────────► │ Supabase (PostgreSQL + Auth) │
 │ (Flutter, separate   │                       │ shared by MANIS and this bot │
 │  repository)         │                       └──────────────────────────────┘
 └──────────────────────┘
```

- **The bridge** (`wa_bridge/`) is linked to the salon's WhatsApp number like WhatsApp Web. It forwards each customer message to the backend and sends the reply back.
- **The backend** (`app/`) runs the AI assistant, applies the booking rules and serves the dashboard at `http://127.0.0.1:8000`.
- **MANIS** talks to Supabase directly, not to this backend. When the owner confirms a booking in MANIS, MANIS adds a row to `customer_message_requests`. The backend checks that table every 3 seconds and messages the customer.

## 2. Features

- **Bilingual chat (English and Bahasa Melayu)** with numbered menus. "9️⃣ End chat" or `/end` ends a conversation.
- **Booking requests:** the assistant collects the service, date, time, name, phone number and an allergy answer, then saves a **Pending** request. It never confirms a booking; Claudia does.
- **Own bookings:** customers can view their bookings and ask Claudia to cancel or reschedule them.
- **Slot rules:** the bot offers only the slots Claudia opens, date by date, in the `owner_slots` table. Each slot takes one booking, which starts at the slot's start time and lasts for the service's length. Bookings must be at least 3 hours ahead.
- **First come, first served:** a Pending request holds its slot until Claudia approves or rejects it, or until it expires after 24 hours. A later request for the same slot is refused, and the customer is offered the nearest other open slots. The database's unique index on `appointments.slot_id` stops two requests taking one slot, even in the same second.
- **"Booked for …" check:** when a customer writes "booked for X", the bot asks whether X is a date/time (1️⃣) or another person (2️⃣) before booking.
- **Privacy:** names, phone numbers, emails, IC numbers and allergy notes are masked before a message is sent to Gemini. Every bot reply starts with "AI Assistant:".
- **When the AI fails** (no answer within 40 seconds, quota reached, error or empty reply), the customer is told their message is recorded, and Claudia is emailed the message.
- **Usage limits, a one-at-a-time bot queue and live chat** with Claudia (`/livechat`).
- **Reminders** 24 hours before each confirmed appointment, by WhatsApp to the customer and by email to Claudia.
- **Dashboard tabs:** Bookings, Customers, Designs, Inventory, Sales, Notifications, WhatsApp, Test the bot, Live activity, Knowledge base, Bot settings.

## 3. Requirements

- Windows with PowerShell (the start script is for Windows)
- Python 3.11 or later
- Node.js 20 or later
- Access to the team's Supabase project
- A Google Gemini API key (free tier is fine)
- A phone with the salon's WhatsApp number, to link the bot
- Optional: a Gmail account with an app password, for emails to the owner
- Optional: a Cloudinary account, for receipt images sent on WhatsApp

## 4. Setup

### 4.1 Get the code

```powershell
git clone https://github.com/omengbig/MANIS_chatbot.git
cd MANIS_chatbot
```

### 4.2 Create the `.env` file

```powershell
Copy-Item .env.example .env
```

Open `.env` and fill in the values. `.env` is ignored by Git: never commit it or share it.

| Variable | Required | What it is |
| :--- | :--- | :--- |
| `DATABASE_URL` | Yes | Supabase PostgreSQL connection string (see 4.3). Without it, the bot uses a local `booking.db` file. |
| `GEMINI_API_KEY` | Yes | Google Gemini API key. |
| `WA_BRIDGE_API_KEY` | Yes | Any long random text. `start.bat` gives the same value to the bridge, so only bridge messages are accepted. |
| `OWNER_EMAILS` | Yes, for MANIS | The owner's MANIS login email. Only requests from this login are sent to customers. Separate several with commas. |
| `SMTP_USER`, `SMTP_PASSWORD` | No | Email account for messages to the owner. Gmail needs an app password. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM` | No | Only for a provider other than Gmail (defaults: `smtp.gmail.com`, `587`). |
| `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` | No | Stores receipt images that customers send. |
| `DEFAULT_TIMEZONE` | No | Default `Asia/Singapore` (same time as Malaysia). |
| `AI_GLOBAL_PER_MINUTE` | No | Default `8`. AI messages per minute for all customers; over it, the customer is asked to send again in a minute. |
| `AI_GLOBAL_PER_DAY` | No | Default `450`. AI messages per day for all customers; over it, chats go to Claudia's live chat. |
| `AI_CUSTOMER_PER_DAY` | No | Default `40`. AI messages per day for one customer; over it, the chat goes to Claudia's live chat. |
| `CHAT_IDLE_END_MINUTES` | No | Default `60`. A conversation with no reply for this long is closed with a goodbye. Its messages are kept. |

The defaults fit the Gemini free tier, and menus that the bot builds itself don't count. With billing enabled on the Gemini key, you can raise the limits (for example 60 / 5000 / 60).

### 4.3 Supabase connection string

1. In Supabase, open the project and click **Connect**.
2. Copy the **Session pooler** connection string. It uses a host like `aws-0-<region>.pooler.supabase.com` and port `5432`.
3. Put your database password in it. If the password has characters such as `@`, `#` or `/`, URL-encode them (for example `@` becomes `%40`).
4. Add `?sslmode=require` at the end, and save it as `DATABASE_URL` in `.env`.

If `SUPABASE_URL` is set but `DATABASE_URL` is not, the backend refuses to start instead of writing to a local file.

### 4.4 Database

Use the team's existing Supabase project: the same one MANIS uses. Each time it starts, the backend:

- creates any missing tables and adds newer columns to `appointments`;
- creates the `owner_slots` table, `appointments.slot_id` and the one-booking-per-slot index (from `supabase/migrations/20261221140000_owner_slots.sql`);
- adds sample FAQ entries, inventory items and designs if those tables are empty.

The backend does **not** create services. Add them in MANIS (Services screen), or the bot will say no services are configured.

The table that MANIS uses to ask for customer messages, and its access rules, are created from SQL files in `supabase/migrations/`. That folder is kept out of Git, so ask the project lead for it before connecting a new Supabase project.

Open booking slots by adding `owner_slots` rows (date, start, end, optional service) in MANIS. With no slots, the bot says no times are available. Edit FAQ answers in Dashboard > **Knowledge base**.

The old `business_schedules` table is no longer read. Drop it with `supabase/migrations/20261221140100_drop_business_schedules.sql` once MANIS writes to `owner_slots`.

## 5. Run

### 5.1 Start everything

```powershell
.\start.bat
```

The first run takes a few minutes. `start.bat`:

1. creates `.venv` and installs `requirements.txt`;
2. installs the bridge's packages (`npm ci` in `wa_bridge`) if they are missing;
3. starts the backend on port **8000** and the bridge on port **3000**;
4. restarts the bridge if it crashes (up to 5 times in 10 minutes), and shows the last lines of `wa_bridge/bridge-error.log`.

Open the dashboard at **http://127.0.0.1:8000**. Press **Ctrl+C** in the `start.bat` window to stop both services.

### 5.2 Link WhatsApp (first time only)

1. Open Dashboard > **WhatsApp**. The QR code is also shown in the bridge window.
2. On the salon phone: WhatsApp > **Settings** > **Linked devices** > **Link a device**, then scan the code.

The login is saved in `wa_bridge/auth_info_baileys/`, so you don't need to scan again after a restart. This folder works like a password for the WhatsApp number: never commit or share it.

### 5.3 Start the services separately (optional)

Terminal 1, the backend:

```powershell
.\.venv\Scripts\Activate.ps1
python -m uvicorn app.main:app --reload --port 8000
```

Terminal 2, the bridge:

```powershell
cd wa_bridge
$env:WA_BRIDGE_API_KEY = "<same value as in .env>"
node server.js
```

### 5.4 "Port 8000 or 3000 is in use"

An earlier copy is still running. `start.bat` prints the exact `taskkill` command to stop it; run that command, then start again.

## 6. Test

- **Without WhatsApp:** Dashboard > **Test the bot**. Pick a test customer and chat as them. Messages the bot would send them on WhatsApp appear in that chat.
- **In a terminal:** `python test_chat.py` (with `.venv` active). It uses your real database and Gemini key.
- **On WhatsApp:** message the salon number from another phone, for example:
  - `Hi` (shows the language menu, then the main menu)
  - `What slots are free this Friday?`
  - `I'd like to book a gel extension on Saturday at 2 PM`
  - `/help`, `/livechat`, `/end`

The bot replies to every personal chat except the numbers in Dashboard > **Bot settings** > *Never auto-reply to these numbers*. It ignores group chats, and messages sent before the bridge started.

### Automated checks

The checks use a temporary database and a fake Gemini key. Run them from a folder that has no `.env`, so they can't load your real settings:

```powershell
cd $env:TEMP
& "<path to MANIS_chatbot>\.venv\Scripts\python.exe" "<path to MANIS_chatbot>\tests\check_bot_rules.py"
```

It prints `All bot rule checks passed.` when everything passes.

## 7. Using it with MANIS

1. MANIS and this backend must use the **same Supabase project**.
2. Set `OWNER_EMAILS` in `.env` to the owner's MANIS login, then restart.
3. When the owner confirms, rejects or cancels a booking, or sends a receipt, in MANIS, the bot messages the customer on WhatsApp within a few seconds, and MANIS shows whether it was sent.
4. If WhatsApp is offline or the bot is switched off, requests wait for up to 24 hours.

To test without WhatsApp, book as a test customer in **Test the bot**, then confirm the booking or send its receipt from MANIS. The message or picture appears in that test chat.

## 8. Appointment reminders

24 hours before a confirmed appointment, the bot messages the customer on WhatsApp and emails the owner. It checks every 5 minutes, catches up after being off, and never sends the same reminder twice. A booking made less than 24 hours ahead gets none; a rescheduled booking gets a new one. Sent reminders are listed in Dashboard > **Notifications**; problems appear in **Live activity**.

Email needs `OWNER_EMAILS`, `SMTP_USER` and `SMTP_PASSWORD` in `.env`. Gmail needs an app password (Google Account > Security > 2-Step Verification > App passwords), not the normal password. Without it, only WhatsApp reminders go out.

## 9. API

Full, interactive documentation is at **http://127.0.0.1:8000/docs** while the backend runs.

| Path | Used by |
| :--- | :--- |
| `POST /webhook/wa-bridge` | The bridge, for customer messages. Requires the `X-Bridge-Key` header. |
| `/api/v1/dashboard/...` | The browser dashboard |
| `/api/v1/bookings/...` | Services, availability and bookings |
| `POST /api/v1/chat` | Direct chat with the assistant: `{"session_id": "...", "message": "..."}` |

## 10. Security notes

- Never commit `.env`, `wa_bridge/auth_info_baileys/` or `booking.db`. They are in `.gitignore`.
- The dashboard and the `/api/v1` routes have **no login**. Keep port 8000 on your own computer and do not expose it to the internet (for example with ngrok).
- The Gemini key stays on the computer running the backend; it is never sent to MANIS or to customers.
- Chat messages older than 30 days are deleted automatically.

## 11. Troubleshooting

| Problem | What to check |
| :--- | :--- |
| The bot does not reply | Dashboard > **WhatsApp** shows connected; **Bot enabled** is on in **Bot settings**; the number is not in the ignore list; it is not a group chat. |
| "SUPABASE_URL is configured but DATABASE_URL is missing" | Add `DATABASE_URL` to `.env` (see 4.3). |
| The bridge keeps stopping | Read `wa_bridge/bridge-error.log`. If WhatsApp logged the device out, link it again (5.2). |
| Customers are told their message was recorded | Gemini was slow or the quota ran out. See **Live activity** for the reason. |
| MANIS says a customer was not notified | `OWNER_EMAILS` matches the MANIS login, the backend is running and WhatsApp is connected. |
