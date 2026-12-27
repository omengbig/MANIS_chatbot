const express = require('express');
const {
    default: makeWASocket,
    useMultiFileAuthState,
    DisconnectReason,
    fetchLatestWaWebVersion,
    downloadMediaMessage,
} = require('@whiskeysockets/baileys');
const qrcode = require('qrcode-terminal');
const pino = require('pino');
const path = require('path');
const fs = require('fs');
const { LOG_PATH, logError, installCrashHandlers } = require('./crash_log');

installCrashHandlers();

const app = express();
app.use(express.json());

const PORT = process.env.PORT || 3000;
const FASTAPI_WEBHOOK_URL = process.env.FASTAPI_WEBHOOK_URL || 'http://127.0.0.1:8000/webhook/wa-bridge';
const FASTAPI_MEDIA_URL = FASTAPI_WEBHOOK_URL.replace(/\/wa-bridge$/, '/wa-bridge/media');
const FASTAPI_CONFIG_URL = FASTAPI_WEBHOOK_URL.replace(/\/webhook\/wa-bridge$/, '/api/v1/dashboard/config');
const AUTH_DIR = path.join(__dirname, 'auth_info_baileys');
// Shared secret with FastAPI (WA_BRIDGE_API_KEY): proves webhook calls come from this bridge
// and stops anyone else on the network from sending WhatsApp messages through /send-message.
const BRIDGE_API_KEY = process.env.WA_BRIDGE_API_KEY || 'secret_bridge_token';
const BRIDGE_HEADERS = { 'X-Bridge-Key': BRIDGE_API_KEY };

// Ensure auth dir exists
if (!fs.existsSync(AUTH_DIR)) {
    fs.mkdirSync(AUTH_DIR, { recursive: true });
}

// Track bridge startup timestamp (epoch seconds)
const STARTUP_TIMESTAMP = Math.floor(Date.now() / 1000);

let sock = null;
let myJid = null;
const recentlySentMessages = new Set();
let reconnectTimer = null;
let reconnectAttempts = 0;
let whatsappBotEnabled = true;
let botStateSyncTimer = null;

// A stale WhatsApp Web version makes WhatsApp close every connection (code 405). Baileys 7 reads the
// current version from web.whatsapp.com itself and falls back to the version it ships with.
async function fetchWhatsAppWebVersion() {
    const { version, isLatest, error } = await fetchLatestWaWebVersion();
    if (!isLatest) {
        console.warn(`[Baileys] Using the bundled WhatsApp Web version: ${error?.message || 'latest not found'}`);
    }
    return version;
}

async function loadWhatsAppBotState() {
    try {
        const response = await fetch(FASTAPI_CONFIG_URL);
        if (response.ok) {
            const data = await response.json();
            whatsappBotEnabled = data.config?.whatsapp_bot_enabled !== false;
        }
    } catch (error) {
        console.warn(`[Config] Could not load WhatsApp bot state: ${error.message}`);
    }
}

function startBotStateSync() {
    if (botStateSyncTimer) return;
    botStateSyncTimer = setInterval(loadWhatsAppBotState, 3000);
}

// ─── Live Dashboard State ───────────────────────────────────────
let latestQR = null;
let connectionStatus = 'disconnected'; // disconnected | waiting_qr | connected
let connectedPhone = null;
let connectionTime = null;
let messageCount = 0;

function clearAuthFolder() {
    console.log('[Auth] Clearing stale credentials from auth_info_baileys folder...');
    try {
        if (fs.existsSync(AUTH_DIR)) {
            const files = fs.readdirSync(AUTH_DIR);
            for (const file of files) {
                fs.rmSync(path.join(AUTH_DIR, file), { recursive: true, force: true });
            }
        }
    } catch (e) {
        console.error('[Auth] Error clearing auth folder:', e.message);
    }
}

function scheduleReconnect(delayMs = null) {
    if (reconnectTimer) {
        return;
    }

    reconnectAttempts++;
    const calculatedDelay = Math.min(3000 * (2 ** Math.min(reconnectAttempts - 1, 4)), 30000);
    const delay = delayMs ?? calculatedDelay;
    console.log(`[Baileys] Reconnecting in ${Math.round(delay / 1000)} seconds (attempt ${reconnectAttempts})...`);
    reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        connectToWhatsApp();
    }, delay);
}

async function connectToWhatsApp() {
    if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
    }

    console.log('[Baileys] Initializing WhatsApp connection...');
    connectionStatus = 'connecting';

    let state;
    let saveCreds;
    let version;
    try {
        ({ state, saveCreds } = await useMultiFileAuthState(AUTH_DIR));
        version = await fetchWhatsAppWebVersion();
    } catch (error) {
        console.error('[Baileys] Failed to initialize socket:', error.message);
        scheduleReconnect();
        return;
    }

    sock = makeWASocket({
        version,
        auth: state,
        logger: pino({ level: 'silent' }),
        syncFullHistory: false,
    });

    sock.ev.on('connection.update', (update) => {
        try {
            handleConnectionUpdate(update);
        } catch (err) {
            logError('Connection update', err);
        }
    });

    sock.ev.on('creds.update', saveCreds);

    // Listen for incoming messages
    sock.ev.on('messages.upsert', async (m) => {
        for (const msg of m.messages) {
            try {
                await handleIncomingMessage(msg);
            } catch (err) {
                logError('Incoming message', err); // skip this message, keep the bridge up
            }
        }
    });
}

function handleConnectionUpdate(update) {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
        latestQR = qr;
        connectionStatus = 'waiting_qr';
        connectedPhone = null;
        connectionTime = null;
        console.log('\n======================================================');
        console.log(' SCAN THIS QR CODE WITH YOUR WHATSAPP (LINKED DEVICES)');
        console.log(' (Or open http://127.0.0.1:8000 in your browser to view)');
        console.log('======================================================\n');
        qrcode.generate(qr, { small: true });
    }

    if (connection === 'close') {
        const statusCode = lastDisconnect?.error?.output?.statusCode;
        const isLoggedOut = statusCode === DisconnectReason.loggedOut; // 401
        const restartRequired = statusCode === 515;
        const qrTimedOut = statusCode === 408;

        console.log(`Connection closed (Code: ${statusCode}). Logged out: ${isLoggedOut}`);

        if (qrTimedOut) {
            connectionStatus = 'waiting_qr';
        } else {
            connectionStatus = 'disconnected';
            latestQR = null;
            connectedPhone = null;
            connectionTime = null;
        }

        if (isLoggedOut) {
            // Code 401: WhatsApp revoked the old session.
            // Clear the dead credentials and automatically start fresh with a new QR code!
            console.log('[Auth] Session was logged out (401). Resetting credentials to generate a fresh QR code...');
            clearAuthFolder();
            reconnectAttempts = 0;
            scheduleReconnect(2000);
        } else {
            // 515 means WhatsApp requires a fresh socket; other codes are temporary
            // network/session drops. Use bounded exponential backoff to avoid a reconnect storm.
            scheduleReconnect(qrTimedOut ? 15000 : restartRequired ? 1000 : null);
        }
    } else if (connection === 'open') {
        reconnectAttempts = 0;
        myJid = sock.user?.id ? sock.user.id.split(':')[0] + '@s.whatsapp.net' : null;
        latestQR = null;
        connectionStatus = 'connected';
        connectedPhone = myJid ? myJid.replace('@s.whatsapp.net', '') : null;
        connectionTime = new Date().toISOString();

        console.log('\n=============================================================');
        console.log(' >>> WHATSAPP CONNECTED SUCCESSFULLY! <<<');
        console.log(` Connected JID: ${myJid}`);
        console.log(' RULE ACTIVE: The bot replies to personal chats, except numbers on the ignore list');
        console.log(` Startup time: ${new Date(STARTUP_TIMESTAMP * 1000).toLocaleTimeString()}`);
        console.log('=============================================================\n');
    }
}

// One incoming WhatsApp message: filter it, forward it to FastAPI and send the reply.
async function handleIncomingMessage(msg) {
    if (!msg.message) return;
    // The owner's own messages (sent from the phone) must never be treated as customer input.
    if (msg.key.fromMe) return;
    if (!whatsappBotEnabled) return;

    // 1. FILTER OUT OLD HISTORICAL MESSAGES
    const msgTimestamp = Number(msg.messageTimestamp || 0);
    if (msgTimestamp < STARTUP_TIMESTAMP) return;

    const senderJid = msg.key.remoteJid;
    if (!senderJid) return;

    // 2. SECURITY GUARD: ONLY REPLY TO PERSONAL MESSAGES, STRICTLY AVOID GROUP CHATS
    // Group chats use @g.us, broadcast lists use @broadcast, newsletters use @newsletter.
    const isGroup = senderJid.endsWith('@g.us') || senderJid.includes('@g.us') || Boolean(msg.key.participant);
    const isBroadcast = senderJid.endsWith('@broadcast') || senderJid.includes('@broadcast') || senderJid.endsWith('@newsletter');
    if (isGroup || isBroadcast) {
        return;
    }

    // Must be a direct personal JID: ends with @s.whatsapp.net or @lid
    const cleanJid = senderJid.split(':')[0] + '@' + (senderJid.split('@')[1] || '');
    const isPersonal = cleanJid.endsWith('@s.whatsapp.net') || cleanJid.endsWith('@lid');
    if (!isPersonal) {
        return;
    }

    const rawText =
        msg.message.conversation ||
        msg.message.extendedTextMessage?.text ||
        msg.message.imageMessage?.caption ||
        '';

    const trimmedText = rawText.trim();
    const mediaMessage = msg.message.imageMessage || msg.message.documentMessage;
    if (!trimmedText && !mediaMessage) return;

    // 3. Every personal message reaches the bot; a leading "-bot" (the old trigger) is dropped.
    const isEndCommand = /\/(?:end|reset|clear)(?:\b|$|\W)/i.test(trimmedText);
    const promptForBot = isEndCommand ? '/end' : (trimmedText.replace(/^-bot\b\s*/i, '').trim() || 'hi');

    if (recentlySentMessages.has(trimmedText) || recentlySentMessages.has(promptForBot)) return;

    messageCount++;
    console.log(`\n[ACTIVATED] Command received from ${senderJid}: "${promptForBot}"`);

    // ── Extract real phone number vs WhatsApp Linked Identifier (LID) ──
    let realPhone = null;

    // 1. Direct phone number JID (@s.whatsapp.net)
    if (senderJid.endsWith('@s.whatsapp.net')) {
        realPhone = senderJid.replace('@s.whatsapp.net', '').split(':')[0];
    }
    // 2. The phone-number address Baileys sends alongside a LID (Baileys 7: remoteJidAlt / participantAlt;
    //    senderPn is the Baileys 6 name, kept in case an old message format still carries it).
    for (const alt of [msg.key?.remoteJidAlt, msg.key?.participantAlt, msg.key?.senderPn, msg.key?.participant]) {
        if (!realPhone && alt && alt.endsWith('@s.whatsapp.net')) {
            realPhone = alt.replace('@s.whatsapp.net', '').split(':')[0];
        }
    }
    // 3. Try Baileys internal signal repository LID mapping
    if (!realPhone && senderJid.endsWith('@lid') && sock?.signalRepository?.lidMapping?.getPNForLID) {
        try {
            const pn = await sock.signalRepository.lidMapping.getPNForLID(senderJid);
            if (pn && pn.endsWith('@s.whatsapp.net')) {
                realPhone = pn.replace('@s.whatsapp.net', '').split(':')[0];
            }
        } catch (e) {}
    }

    console.log(`[Identity] Sender JID: ${senderJid} | Resolved Phone: ${realPhone || '(WhatsApp LID / Privacy Hidden)'}`);

    try {
        if (mediaMessage) {
            const mediaBuffer = await downloadMediaMessage(
                msg,
                'buffer',
                {},
                { logger: pino({ level: 'silent' }) }
            );
            const mediaType = mediaMessage.mimetype || 'application/octet-stream';
            const fileName = mediaMessage.fileName || `deposit-proof-${Date.now()}`;
            const form = new FormData();
            form.append('session_id', `wa_${senderJid.replace('@s.whatsapp.net', '').replace('@lid', '').split(':')[0]}`);
            form.append('sender_jid', senderJid);
            if (realPhone) form.append('sender_phone', realPhone);
            form.append('file', new Blob([mediaBuffer], { type: mediaType }), fileName);

            const mediaResponse = await fetch(FASTAPI_MEDIA_URL, {
                method: 'POST',
                headers: BRIDGE_HEADERS,
                body: form,
            });
            if (!mediaResponse.ok) {
                const mediaData = await mediaResponse.json();
                await sock.sendMessage(senderJid, {
                    text: mediaData.detail || "We couldn't save your file right now. The owner will check it manually."
                });
            } else {
                const mediaData = await mediaResponse.json();
                if (mediaData.status === 'ignored') return;
                await sock.sendMessage(senderJid, {
                    text: mediaData.message ||
                        'Thank you for sending your deposit receipt. The document has been received and forwarded to the admin for review. Please wait for confirmation.'
                });
            }
            console.log(`[Media] ${mediaResponse.ok ? 'Received' : 'Rejected'} ${fileName}`);
            return;
        }

        const response = await fetch(FASTAPI_WEBHOOK_URL, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...BRIDGE_HEADERS },
            body: JSON.stringify({
                sender_phone: realPhone,
                sender_jid: senderJid,
                message: promptForBot,
            }),
        });

        if (response.ok) {
            const data = await response.json();
            const replyText = data.reply;
            if (replyText) {
                recentlySentMessages.add(replyText.trim());
                setTimeout(() => recentlySentMessages.delete(replyText.trim()), 30000);
                await sock.sendMessage(senderJid, { text: replyText });
                console.log(`[Replied] -> "${replyText.substring(0, 80)}..."\n`);
            }
        } else {
            console.error('[FastAPI Error]:', response.status, await response.text());
        }
    } catch (err) {
        logError(`Forwarding message from ${senderJid}`, err);
    }
}

// ─── Dashboard API Endpoints ────────────────────────────────────

// GET /qr — Returns current QR code string and status
app.get('/qr', (req, res) => {
    res.json({
        qr: latestQR,
        status: connectionStatus,
        connected_phone: connectedPhone
    });
});

// GET /status — Returns full connection information
app.get('/status', (req, res) => {
    res.json({
        status: connectionStatus,
        connected_phone: connectedPhone,
        connection_time: connectionTime,
        uptime_seconds: connectionTime
            ? Math.floor((Date.now() - new Date(connectionTime).getTime()) / 1000)
            : 0,
        messages_processed: messageCount,
        startup_timestamp: STARTUP_TIMESTAMP,
        whatsapp_bot_enabled: whatsappBotEnabled,
    });
});

// POST /restart — Forces socket reconnection
app.post('/restart', async (req, res) => {
    try {
        console.log('[API] Restart requested from dashboard...');
        connectionStatus = 'disconnected';
        latestQR = null;
        connectedPhone = null;
        connectionTime = null;
        if (sock) {
            try { sock.end(undefined); } catch (e) {}
        }
        reconnectAttempts = 0;
        scheduleReconnect(1000);
        res.json({ status: 'restarting' });
    } catch (e) {
        res.status(500).json({ error: e.message });
    }
});

// POST /logout — Clears auth credentials and forces fresh QR generation
app.post('/logout', async (req, res) => {
    try {
        console.log('[API] Logout requested from dashboard...');
        if (sock) {
            try { await sock.logout(); } catch (e) {}
        }
        clearAuthFolder();
        connectionStatus = 'disconnected';
        latestQR = null;
        connectedPhone = null;
        connectionTime = null;
        messageCount = 0;
        reconnectAttempts = 0;
        scheduleReconnect(1000);
        res.json({ status: 'logged_out', message: 'Credentials cleared, generating fresh QR code.' });
    } catch (e) {
        res.status(500).json({ error: e.message });
    }
});

app.post('/bot-state', (req, res) => {
    if (typeof req.body?.enabled !== 'boolean') {
        return res.status(400).json({ error: 'enabled must be a boolean' });
    }
    whatsappBotEnabled = req.body.enabled;
    res.json({
        status: 'success',
        whatsapp_bot_enabled: whatsappBotEnabled,
    });
});

// POST /send-message — REST API for FastAPI or other services to send outbound text
app.post('/send-message', async (req, res) => {
    if (req.get('X-Bridge-Key') !== BRIDGE_API_KEY) {
        return res.status(401).json({ error: 'Invalid bridge key' });
    }
    const { to_phone, text } = req.body;
    if (!whatsappBotEnabled) {
        return res.status(403).json({
            error: 'WhatsApp bot is temporarily disabled',
        });
    }
    if (!to_phone || !text) {
        return res.status(400).json({ error: 'Missing to_phone or text' });
    }
    if (!sock || connectionStatus !== 'connected') {
        return res.status(503).json({ error: 'WhatsApp is not connected' });
    }
    // Security Guard: Prevent sending to group chats or broadcast channels
    if (to_phone.includes('@g.us') || to_phone.includes('@broadcast') || to_phone.includes('@newsletter')) {
        return res.status(403).json({ error: 'Prohibited: Outbound messaging to group chats or broadcasts is blocked for security.' });
    }
    try {
        const jid = to_phone.includes('@') ? to_phone : `${to_phone.replace('+', '')}@s.whatsapp.net`;
        await sock.sendMessage(jid, { text });
        res.json({ status: 'sent', to: jid });
    } catch (e) {
        res.status(500).json({ error: e.message });
    }
});

// POST /send-image?to_phone=&caption= — sends a PNG or JPEG (the request body, typed by its
// Content-Type) as a normal WhatsApp picture
app.post('/send-image', (req, res, next) => {
    if (req.get('X-Bridge-Key') !== BRIDGE_API_KEY) {
        return res.status(401).json({ error: 'Invalid bridge key' });
    }
    next();
}, express.raw({ type: ['image/png', 'image/jpeg'], limit: '6mb' }), async (req, res) => {
    const { to_phone, caption } = req.query;
    if (!whatsappBotEnabled) {
        return res.status(403).json({ error: 'WhatsApp bot is temporarily disabled' });
    }
    if (typeof to_phone !== 'string' || !to_phone || !Buffer.isBuffer(req.body) || !req.body.length) {
        return res.status(400).json({ error: 'Missing to_phone or image body' });
    }
    if (to_phone.includes('@g.us') || to_phone.includes('@broadcast') || to_phone.includes('@newsletter')) {
        return res.status(403).json({ error: 'Prohibited: Outbound messaging to group chats or broadcasts is blocked for security.' });
    }
    if (!sock || connectionStatus !== 'connected') {
        return res.status(503).json({ error: 'WhatsApp is not connected' });
    }
    try {
        const jid = to_phone.includes('@') ? to_phone : `${to_phone.replace('+', '')}@s.whatsapp.net`;
        await sock.sendMessage(jid, { image: req.body, mimetype: req.is('image/jpeg') ? 'image/jpeg' : 'image/png', caption: caption ? String(caption) : undefined });
        res.json({ status: 'sent', to: jid });
    } catch (e) {
        res.status(500).json({ error: e.message });
    }
});

app.listen(PORT, () => {
    console.log(`WhatsApp QR Bridge running on http://127.0.0.1:${PORT}`);
    console.log(`Errors are also written to ${LOG_PATH}`);
    loadWhatsAppBotState();
    startBotStateSync();
    connectToWhatsApp();
}).on('error', (err) => {
    if (err.code === 'EADDRINUSE') {
        err.message = `Port ${PORT} is already in use - another bridge is running. Stop it first.`;
    }
    logError('Starting the bridge server', err);
    process.exit(1);
});
