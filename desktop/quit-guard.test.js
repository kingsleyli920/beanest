'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { quitConfirmationNeeded, consumeInstallerQuit, shouldQuit, INSTALLER_QUIT_MAX_AGE_MS } = require('./quit-guard');
const { strings } = require('./locale');

test('only confirmed active work asks; shutdown, logout and the installer never do', () => {
  // Catches: a question that blocks a shutdown or the installer, or one shown with no task running.
  assert.equal(quitConfirmationNeeded({ systemShuttingDown: false, installerQuit: false, autonomousWorkActive: true }), true);
  assert.equal(quitConfirmationNeeded({ systemShuttingDown: false, installerQuit: false, autonomousWorkActive: false }), false);
  assert.equal(quitConfirmationNeeded({ systemShuttingDown: true, installerQuit: false, autonomousWorkActive: true }), false);
  assert.equal(quitConfirmationNeeded({ systemShuttingDown: false, installerQuit: true, autonomousWorkActive: true }), false);
  // A status that is not exactly true (unknown, malformed) never asks.
  for (const value of [undefined, null, 'true', 1]) {
    assert.equal(quitConfirmationNeeded({ systemShuttingDown: false, installerQuit: false, autonomousWorkActive: value }), false);
  }
});

function harness({ status, shuttingDown = false, installer = false, answer = false, shutdownDuringQuestion = false }) {
  const calls = { status: 0, confirm: 0, installer: 0 };
  let down = shuttingDown;
  return {
    calls,
    options: {
      systemShuttingDown: () => down,
      installerQuit: () => { calls.installer += 1; return installer; },
      readStatus: async () => { calls.status += 1; return typeof status === 'function' ? status() : status; },
      confirm: async () => {
        calls.confirm += 1;
        if (shutdownDuringQuestion) down = true;
        return answer;
      },
      timeoutMs: 50,
    },
  };
}

test('active work asks, and the default answer keeps Beanest running', async () => {
  // Catches: Cmd-Q stopping a running task without asking, or "Keep Running" still quitting.
  const stay = harness({ status: { autonomous_work_active: true }, answer: false });
  assert.equal(await shouldQuit(stay.options), false);
  assert.equal(stay.calls.confirm, 1);
  const quit = harness({ status: { autonomous_work_active: true }, answer: true });
  assert.equal(await shouldQuit(quit.options), true);
  assert.equal(quit.calls.confirm, 1);
});

test('no task, a failed read or a slow read quits at once without asking', async () => {
  // Catches: a broken or hung status endpoint trapping the user in an app that will not quit.
  for (const status of [{ autonomous_work_active: false }, () => { throw new Error('connection.json missing'); },
    () => new Promise(() => {}), { other: true }]) {
    const run = harness({ status });
    const started = Date.now();
    assert.equal(await shouldQuit(run.options), true);
    assert.equal(run.calls.confirm, 0);
    assert.ok(Date.now() - started < 1000);
  }
});

test('shutdown and the installer quit without reading status or asking', async () => {
  // Catches: logout waiting on a dialog ("Beanest interrupted logout") or the installer timing out.
  const down = harness({ status: { autonomous_work_active: true }, shuttingDown: true });
  assert.equal(await shouldQuit(down.options), true);
  assert.deepEqual(down.calls, { status: 0, confirm: 0, installer: 0 });
  const installer = harness({ status: { autonomous_work_active: true }, installer: true });
  assert.equal(await shouldQuit(installer.options), true);
  assert.deepEqual(installer.calls, { status: 0, confirm: 0, installer: 1 });
});

test('a shutdown that starts while the question is open still quits', async () => {
  // Catches: the dismissed question being read as "Keep Running" during logout.
  const run = harness({ status: { autonomous_work_active: true }, answer: false, shutdownDuringQuestion: true });
  assert.equal(await shouldQuit(run.options), true);
});

function markerDirectory(t) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'beanest-quit-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  return directory;
}

test('the installer marker counts once, for the named process, and is always removed', (t) => {
  // Catches: a leftover or foreign file silently turning the question off for later quits.
  const directory = markerDirectory(t);
  const marker = path.join(directory, 'installer-quit');
  const write = (text, mode = 0o600) => { fs.writeFileSync(marker, text, { mode }); fs.chmodSync(marker, mode); };

  write('4242\n');
  assert.equal(consumeInstallerQuit(marker, { pid: 4242 }), true);
  assert.equal(fs.existsSync(marker), false);
  assert.equal(consumeInstallerQuit(marker, { pid: 4242 }), false);

  write('4242\n4243\n');
  assert.equal(consumeInstallerQuit(marker, { pid: 4243 }), true);

  write('4242\n');
  assert.equal(consumeInstallerQuit(marker, { pid: 777 }), false);
  assert.equal(fs.existsSync(marker), false);

  write('42420\n');
  assert.equal(consumeInstallerQuit(marker, { pid: 4242 }), false);

  write('4242\n');
  const old = Date.now() - INSTALLER_QUIT_MAX_AGE_MS - 1000;
  fs.utimesSync(marker, old / 1000, old / 1000);
  assert.equal(consumeInstallerQuit(marker, { pid: 4242 }), false);
  assert.equal(fs.existsSync(marker), false);

  write('4242\n', 0o666);
  assert.equal(consumeInstallerQuit(marker, { pid: 4242 }), false);

  write('4242\n');
  assert.equal(consumeInstallerQuit(marker, { pid: 4242, uid: process.getuid() + 1 }), false);
});

test('a symlinked or hard-linked marker is refused and not followed', (t) => {
  // Catches: the marker being pointed at another file that happens to hold the PID.
  const directory = markerDirectory(t);
  const marker = path.join(directory, 'installer-quit');
  const elsewhere = path.join(directory, 'elsewhere');
  fs.writeFileSync(elsewhere, '4242\n', { mode: 0o600 });
  fs.symlinkSync(elsewhere, marker);
  assert.equal(consumeInstallerQuit(marker, { pid: 4242 }), false);
  assert.equal(fs.existsSync(elsewhere), true);
  assert.equal(fs.readFileSync(elsewhere, 'utf8'), '4242\n');
  fs.linkSync(elsewhere, marker);
  assert.equal(consumeInstallerQuit(marker, { pid: 4242 }), false);
  assert.equal(fs.existsSync(elsewhere), true);
});

test('the question is written in both languages and says the task resumes', () => {
  // Catches: a missing translation showing "undefined" on a button.
  const zh = strings('zh-CN');
  const en = strings('en');
  assert.equal(zh.keepRunning, '继续运行');
  assert.equal(zh.quitAnyway, '退出');
  assert.match(zh.quitActiveDetail, /中断/);
  assert.match(zh.quitActiveDetail, /自动接着做/);
  assert.equal(en.keepRunning, 'Keep Running');
  assert.equal(en.quitAnyway, 'Quit');
  assert.match(en.quitActiveDetail, /interrupts/);
  assert.match(en.quitActiveDetail, /continues automatically/);
  for (const copy of [zh, en]) assert.equal(typeof copy.quitActiveTitle, 'string');
});
