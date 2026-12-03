'use strict';

const fs = require('node:fs');

// scripts/install-macos.sh writes this file into the app's data folder just
// before it asks the running app to quit, then waits for the process to end.
const INSTALLER_QUIT_FILE = 'installer-quit';
const INSTALLER_QUIT_MAX_AGE_MS = 120000;
const STATUS_TIMEOUT_MS = 3000;

// Whether quitting should first ask the user. Only confirmed active work asks;
// a system shutdown or logout and the installer's own quit never wait on a
// dialog, and an unknown status lets the quit go ahead as it always did.
function quitConfirmationNeeded({ systemShuttingDown, installerQuit, autonomousWorkActive }) {
  if (systemShuttingDown === true || installerQuit === true) return false;
  return autonomousWorkActive === true;
}

// The installer marker is single use: it is removed whenever it is seen, valid
// or not. It names the process IDs the installer is quitting, so a stale file
// cannot silence the question for a later launch, and only a private regular
// file owned by this user counts.
function consumeInstallerQuit(filename, { pid = process.pid, uid = process.getuid?.(),
  now = Date.now(), fileSystem = fs } = {}) {
  let contents = '';
  let descriptor = null;
  try {
    descriptor = fileSystem.openSync(filename, fileSystem.constants.O_RDONLY | fileSystem.constants.O_NOFOLLOW);
    const info = fileSystem.fstatSync(descriptor);
    const age = now - info.mtimeMs;
    if (info.isFile() && info.nlink === 1 && info.size <= 256 && (uid === undefined || info.uid === uid)
        && (info.mode & 0o022) === 0 && age >= -5000 && age <= INSTALLER_QUIT_MAX_AGE_MS) {
      contents = fileSystem.readFileSync(descriptor, 'utf8');
    }
  } catch {
    contents = '';
  } finally {
    if (descriptor !== null) {
      try { fileSystem.closeSync(descriptor); } catch { /* already closed */ }
    }
    try { fileSystem.unlinkSync(filename); } catch { /* missing or not removable */ }
  }
  return contents.split(/\s+/).includes(String(pid));
}

function withTimeout(promise, timeoutMs) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error('quit_status_timeout')), timeoutMs);
      timer.unref?.();
    }),
  ]).finally(() => clearTimeout(timer));
}

// Resolves true when the app should go on quitting. `confirm` resolves true
// only when the user chose to quit; a shutdown that begins while the question
// is open still quits.
async function shouldQuit({ systemShuttingDown, installerQuit, readStatus, confirm,
  timeoutMs = STATUS_TIMEOUT_MS }) {
  if (systemShuttingDown()) return true;
  if (installerQuit()) return true;
  let autonomousWorkActive = false;
  try {
    const status = await withTimeout(Promise.resolve().then(readStatus), timeoutMs);
    autonomousWorkActive = status?.autonomous_work_active === true;
  } catch {
    autonomousWorkActive = false;
  }
  if (!quitConfirmationNeeded({ systemShuttingDown: systemShuttingDown(), installerQuit: false,
    autonomousWorkActive })) return true;
  const quit = await confirm();
  return quit === true || systemShuttingDown();
}

module.exports = { INSTALLER_QUIT_FILE, INSTALLER_QUIT_MAX_AGE_MS, STATUS_TIMEOUT_MS,
  quitConfirmationNeeded, consumeInstallerQuit, shouldQuit };
