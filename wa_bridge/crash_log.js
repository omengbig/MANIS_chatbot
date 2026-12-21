// Errors are written to a file as well as the console: the bridge runs in its own window,
// and when it crashed the reason closed with that window.
const fs = require('fs');
const path = require('path');

const LOG_PATH = process.env.BRIDGE_ERROR_LOG || path.join(__dirname, 'bridge-error.log');

function logError(where, err) {
    const detail = err && err.stack ? err.stack : String(err);
    console.error(`[Error] ${where}: ${err && err.message ? err.message : detail}`);
    try {
        fs.appendFileSync(LOG_PATH, `[${new Date().toISOString()}] ${where}\n${detail}\n\n`);
    } catch (e) {
        console.error(`[Error] Could not write ${LOG_PATH}: ${e.message}`);
    }
}

function installCrashHandlers() {
    // One failed send or decrypt must not take the whole bot offline.
    process.on('unhandledRejection', (reason) => logError('Unhandled promise rejection (bridge kept running)', reason));
    // After an uncaught error the program may be in a bad state: record it and exit; start.ps1 restarts it.
    process.on('uncaughtException', (err) => {
        logError('Uncaught exception (bridge stopped)', err);
        process.exit(1);
    });
}

module.exports = { LOG_PATH, logError, installCrashHandlers };
