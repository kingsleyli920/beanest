'use strict';

const URL_LINE = /^http:\/\/127\.0\.0\.1:([1-9][0-9]{0,4})\/?$/;

function parseServerUrl(line) {
  const match = URL_LINE.exec(line.trim());
  if (!match) throw new Error('Room server returned an invalid loopback URL');
  const port = Number(match[1]);
  if (port > 65535) throw new Error('Room server returned an invalid loopback port');
  return `http://127.0.0.1:${port}/`;
}

function waitForExit(child, timeoutMs) {
  if (child.exitCode !== null || child.signalCode !== null) return Promise.resolve();
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      child.removeListener('exit', finish);
      resolve();
    };
    const timer = setTimeout(finish, timeoutMs);
    child.once('exit', finish);
  });
}

async function stopOwnedChild(child, graceMs = 20000) {
  if (!child) return { exited: true, forced: false };
  if (child.exitCode !== null || child.signalCode !== null) {
    return { exited: true, forced: false };
  }
  child.kill('SIGTERM');
  await waitForExit(child, graceMs);
  if (child.exitCode !== null || child.signalCode !== null) {
    return { exited: true, forced: false };
  }
  child.kill('SIGKILL');
  await waitForExit(child, 1000);
  return {
    exited: child.exitCode !== null || child.signalCode !== null,
    forced: true,
  };
}

// One install's first launch showed "cannot start" while a second launch seconds later worked,
// and nothing recorded why. A failed start is recorded, cleaned up and tried once more before
// the user is told.
async function startWithRetry(start, afterFailure, { attempts = 2, pauseMs = 2000, sleep } = {}) {
  const wait = sleep || ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
  let last;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    try {
      return await start();
    } catch (error) {
      last = error;
      await afterFailure(error, attempt);
      if (attempt < attempts) await wait(pauseMs);
    }
  }
  throw last;
}

// What a failed start leaves for whoever looks into it: when, which try, why, and the end of
// what the server wrote to stderr. One JSON object per line.
function startupFailureRecord(error, attempt, now) {
  const text = (value) => (typeof value === 'string' ? value.slice(-2000) : '');
  return `${JSON.stringify({
    at: new Date(now).toISOString(), attempt, reason: text(error && error.message),
    exit_code: error && Number.isInteger(error.exitCode) ? error.exitCode : null,
    server_said: text(error && error.serverOutput),
  })}\n`;
}

// The page asks to stay open while a send is unconfirmed. A browser turns that into a question;
// Electron shows nothing and just refuses to close, so quitting stopped the service and left a
// dead window that ignored Cmd-Q. The send is on record in the service: closing loses nothing.
function letWindowClose(webContents) {
  webContents.on('will-prevent-unload', (event) => event.preventDefault());
}

module.exports = { parseServerUrl, stopOwnedChild, letWindowClose, startWithRetry, startupFailureRecord };
