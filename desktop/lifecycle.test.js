'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { parseServerUrl, stopOwnedChild } = require('./lifecycle');

test('accepts only an IPv4 loopback startup URL with a valid port', () => {
  assert.equal(parseServerUrl('http://127.0.0.1:42319\n'), 'http://127.0.0.1:42319/');
  for (const value of [
    'http://localhost:42319', 'http://127.0.0.2:42319', 'https://127.0.0.1:42319',
    'http://127.0.0.1:0', 'http://127.0.0.1:65536', 'http://127.0.0.1:42319/path',
  ]) assert.throws(() => parseServerUrl(value));
});

test('sends TERM and waits for the owned process to exit', async () => {
  const child = new EventEmitter();
  child.exitCode = null;
  child.signalCode = null;
  child.signals = [];
  child.kill = (signal) => {
    child.signals.push(signal);
    setImmediate(() => { child.exitCode = 0; child.emit('exit', 0, signal); });
  };
  const result = await stopOwnedChild(child, 50);
  assert.deepEqual(child.signals, ['SIGTERM']);
  assert.deepEqual(result, { exited: true, forced: false });
});

test('escalates to KILL when the owned process ignores TERM', async () => {
  const child = new EventEmitter();
  child.exitCode = null;
  child.signalCode = null;
  child.signals = [];
  child.kill = (signal) => {
    child.signals.push(signal);
    if (signal === 'SIGKILL') setImmediate(() => { child.signalCode = signal; child.emit('exit', null, signal); });
  };
  const result = await stopOwnedChild(child, 5);
  assert.deepEqual(child.signals, ['SIGTERM', 'SIGKILL']);
  assert.deepEqual(result, { exited: true, forced: true });
});

test('reports when forced termination still cannot be confirmed', async () => {
  const child = new EventEmitter();
  child.exitCode = null;
  child.signalCode = null;
  child.signals = [];
  child.kill = (signal) => { child.signals.push(signal); };
  const result = await stopOwnedChild(child, 1);
  assert.deepEqual(result, { exited: false, forced: true });
  assert.deepEqual(child.signals, ['SIGTERM', 'SIGKILL']);
});

// Catches: a start that fails once (a slow first launch, a lock the last run had not let go of)
// going straight to the "cannot start" dialog, and a failure that leaves no trace of why.
test('a failed start is cleaned up and tried once more before giving up', async () => {
  const { startWithRetry } = require('./lifecycle');
  const calls = [];
  const cleaned = [];
  const url = await startWithRetry(
    async () => { calls.push('start'); if (calls.length === 1) throw new Error('first try'); return 'http://127.0.0.1:9/'; },
    async (error, attempt) => { cleaned.push([error.message, attempt]); },
    { sleep: async (ms) => { calls.push(`pause ${ms}`); } },
  );
  assert.equal(url, 'http://127.0.0.1:9/');
  assert.deepEqual(calls, ['start', 'pause 2000', 'start']);
  assert.deepEqual(cleaned, [['first try', 1]]);
});

test('two failed starts give up with the last error, each one cleaned up', async () => {
  const { startWithRetry } = require('./lifecycle');
  const cleaned = [];
  let tries = 0;
  await assert.rejects(startWithRetry(
    async () => { tries += 1; throw new Error(`try ${tries}`); },
    async (error, attempt) => { cleaned.push([error.message, attempt]); },
    { sleep: async () => {} },
  ), /try 2/);
  assert.equal(tries, 2);
  assert.deepEqual(cleaned, [['try 1', 1], ['try 2', 2]]);
});

test('the record of a failed start says when, which try, why and what the server said last', () => {
  const { startupFailureRecord } = require('./lifecycle');
  const error = Object.assign(new Error('Room server exited before startup (1)'),
    { exitCode: 1, serverOutput: `${'x'.repeat(3000)}Local rooms could not start.` });
  const line = startupFailureRecord(error, 2, Date.UTC(2026, 11, 15, 20, 28, 0));
  assert.equal(line.endsWith('\n'), true);
  const record = JSON.parse(line);
  assert.equal(record.at, '2026-12-15T20:28:00.000Z');
  assert.equal(record.attempt, 2);
  assert.equal(record.reason, 'Room server exited before startup (1)');
  assert.equal(record.exit_code, 1);
  assert.equal(record.server_said.length, 2000);
  assert.equal(record.server_said.endsWith('Local rooms could not start.'), true);
  assert.deepEqual(JSON.parse(startupFailureRecord(new Error('late'), 1, 0)),
    { at: '1970-01-01T00:00:00.000Z', attempt: 1, reason: 'late', exit_code: null, server_said: '' });
});

test('a page that asks to stay open cannot keep the desktop window from closing', () => {
  // Catches: quitting while a send was unconfirmed stopped the service but left a dead window that ignored Cmd-Q.
  const { letWindowClose } = require('./lifecycle');
  const contents = new EventEmitter(); let overridden = 0;
  letWindowClose(contents);
  contents.emit('will-prevent-unload', { preventDefault() { overridden += 1; } });
  assert.equal(overridden, 1);
  const main = require('node:fs').readFileSync(require('node:path').join(__dirname, 'main.js'), 'utf8');
  assert.match(main, /new BrowserWindow\([\s\S]*letWindowClose\(window\.webContents\);[\s\S]*loadURL/);
});
