'use strict';

const { app, BrowserWindow, dialog, Menu, ipcMain, nativeTheme, powerSaveBlocker, shell } = require('electron');
const { spawn } = require('node:child_process');
const { mkdirSync, chmodSync, readFileSync, existsSync, statSync, truncateSync, appendFileSync } = require('node:fs');
const path = require('node:path');
const { letWindowClose, parseServerUrl, stopOwnedChild, startWithRetry, startupFailureRecord } = require('./lifecycle');
const { APP_NAME, DISPLAY_NAME, menuTemplate } = require('./menu');
const { installProjectPicker } = require('./project-picker');
const { createPowerGuard, readOwnedActivity } = require('./power-guard');
const { createChatLocation } = require('./chat-location');
const { installExternalPages } = require('./external-pages');
const { strings, loadLocale, saveLocale, installLocale } = require('./locale');
const { loginShellPath, mergedPath } = require('./shell-path');
const { parseInstallation, dataDirectoryName, runtimeDirectoryFor, serverLaunch } = require('./server-launch');

let serverProcess;
let quitting = false;
let serverUrl;
let mainWindow;
let powerGuard;
let currentLocale = 'zh-CN';

function readInstallation() {
  if (!app.isPackaged) return { kind: 'source', root: path.resolve(__dirname, '..') };
  try {
    return parseInstallation(readFileSync(path.join(process.resourcesPath, 'coordinator.json'), 'utf8'));
  } catch {
    return { kind: 'invalid' };
  }
}

// Pin existing Chromium storage and the macOS single-instance lock before
// changing the product name. No records are moved or copied to a second profile.
const installation = readInstallation();
const dataPath = path.join(app.getPath('appData'), dataDirectoryName(installation));
mkdirSync(dataPath, { recursive: true, mode: 0o700 });
app.setPath('userData', dataPath);
app.setPath('sessionData', dataPath);
app.setName(APP_NAME);
app.commandLine.appendSwitch('force-renderer-accessibility');
if (!app.requestSingleInstanceLock()) app.exit(0);
app.on('second-instance', () => {
  reopenWindow();
});

function presentWindow(window) {
  if (window.isMinimized()) window.restore();
  window.show();
  // A repeated launch refreshes installation discovery without reloading the
  // renderer, losing its draft, or starting any model work.
  window.webContents.send('beanest:opened');
  // Only explicit launches call this. Background task updates never activate
  // the application or take keyboard focus from the user's other work.
  if (process.platform === 'darwin' && !app.isActive()) app.focus({ steal: true });
  window.focus();
}

app.on('activate', () => {
  reopenWindow();
});

// The window can be closed while Beanest keeps working (see window-all-closed);
// the Dock icon or another launch brings it back on the same running service.
function reopenWindow() {
  if (mainWindow && !mainWindow.isDestroyed()) presentWindow(mainWindow);
  else if (serverUrl && !quitting) void openWindow(serverUrl).catch(() => {});
}

function runtimeDirectory() {
  const dir = runtimeDirectoryFor(installation, dataPath);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  chmodSync(dir, 0o700);
  return dir;
}

function startRoomServer() {
  const runtime = runtimeDirectory();
  const loginPath = loginShellPath();
  const launch = serverLaunch(installation, {
    resourcesPath: process.resourcesPath, runtime, exists: existsSync,
    env: { ...process.env, ...(loginPath ? { PATH: mergedPath(loginPath, process.env.PATH) } : {}) },
  });
  serverProcess = spawn(launch.command, launch.args, {
    cwd: launch.cwd, env: launch.env, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true,
  });

  return new Promise((resolve, reject) => {
    let output = '';
    let said = '';
    let settled = false;
    // A large room history, or a Mac checking a just-installed app, can take longer than 15 seconds.
    const timeout = setTimeout(() => fail(new Error('Room server did not announce its URL in time')), 45000);
    const fail = (error, exitCode) => {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      reject(Object.assign(error, { serverOutput: said, exitCode }));
    };
    serverProcess.once('error', fail);
    serverProcess.once('exit', (code) => {
      if (!settled) fail(new Error(`Room server exited before startup (${code ?? 'signal'})`), code);
    });
    serverProcess.stdout.setEncoding('utf8');
    serverProcess.stdout.on('data', (chunk) => {
      if (settled) return;
      output += chunk;
      const newline = output.indexOf('\n');
      if (newline < 0) {
        if (output.length > 512) fail(new Error('Room server startup line is too long'));
        return;
      }
      try {
        serverUrl = parseServerUrl(output.slice(0, newline));
        settled = true;
        clearTimeout(timeout);
        resolve(serverUrl);
      } catch (error) {
        fail(error);
      }
    });
    // stderr is not relayed anywhere; only its end is kept, for the record of a failed start.
    serverProcess.stderr.setEncoding('utf8');
    serverProcess.stderr.on('data', (chunk) => { if (!settled) said = (said + chunk).slice(-2000); });
  });
}

function recordStartupFailure(error, attempt) {
  try {
    const file = path.join(dataPath, 'startup-failures.log');
    if (existsSync(file) && statSync(file).size > 256 * 1024) truncateSync(file, 0);
    appendFileSync(file, startupFailureRecord(error, attempt, Date.now()), { mode: 0o600 });
  } catch {
    // The record is a help for later; a start is never failed for it.
  }
}

function isOwnOrigin(candidate) {
  try {
    return new URL(candidate).origin === new URL(serverUrl).origin;
  } catch {
    return false;
  }
}

async function readAutonomousStatus() {
  // The published MCP credential is scoped to this owned service instance. It
  // stays in the main process and is never exposed through the renderer bridge.
  const connection = JSON.parse(readFileSync(path.join(runtimeDirectory(), 'connection.json'), 'utf8'));
  return readOwnedActivity(serverUrl, connection);
}

async function openWindow(url) {
  const window = new BrowserWindow({
    width: 1180,
    height: 820,
    minWidth: 760,
    minHeight: 560,
    title: strings(currentLocale).displayName,
    show: false,
    // Matches the page background so a dark system theme does not flash light.
    backgroundColor: nativeTheme.shouldUseDarkColors ? '#111311' : '#f3f3ef',
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      preload: path.join(__dirname, 'preload.js'),
      additionalArguments: [`--beanest-locale=${currentLocale}`],
    },
  });
  mainWindow = window;
  window.on('closed', () => { mainWindow = null; });
  letWindowClose(window.webContents);
  window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  window.webContents.on('will-navigate', (event, target) => {
    if (!isOwnOrigin(target)) event.preventDefault();
  });
  const chatLocation = createChatLocation(path.join(dataPath, 'last-chat.json'));
  window.webContents.on('did-navigate-in-page', (_event, target, isMainFrame) => {
    if (isMainFrame) chatLocation.remember(target, url);
  });
  await window.loadURL(chatLocation.initialUrl(url));
  // Explicit launches should present the workspace; retain the window for its
  // full lifetime rather than relying on a function-local wrapper staying alive.
  presentWindow(window);
}

function applyLocale(locale) {
  const text = strings(locale);
  currentLocale = locale;
  app.setAboutPanelOptions({ applicationName: text.displayName, applicationVersion: app.getVersion(), credits: text.credits });
  Menu.setApplicationMenu(Menu.buildFromTemplate(menuTemplate(process.platform, () => {
    const copy = strings(currentLocale);
    const options = { type: 'info', title: copy.displayName, message: copy.helpTitle,
      detail: copy.helpDetail, buttons: [copy.ok] };
    void (mainWindow && !mainWindow.isDestroyed()
      ? dialog.showMessageBox(mainWindow, options) : dialog.showMessageBox(options));
  }, locale)));
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.setTitle(text.displayName);
}

app.whenReady().then(async () => {
  try {
    const preference = path.join(dataPath, 'locale.json');
    const legacyProfile = existsSync(path.join(dataPath, 'Local Storage')) || existsSync(path.join(dataPath, 'last-chat.json'));
    applyLocale(loadLocale(preference, app.getLocale(), legacyProfile));
    installLocale(ipcMain, () => mainWindow, () => serverUrl, (locale) => {
      saveLocale(preference, locale);
      applyLocale(locale);
    });
    installProjectPicker(ipcMain, dialog, () => mainWindow, () => serverUrl, () => currentLocale);
    installExternalPages(ipcMain, shell, () => mainWindow, () => serverUrl);
    await openWindow(await startWithRetry(startRoomServer, async (error, attempt) => {
      recordStartupFailure(error, attempt);
      await stopOwnedChild(serverProcess);
    }));
    powerGuard = createPowerGuard({ powerSaveBlocker, readStatus: readAutonomousStatus });
    powerGuard.start();
  } catch {
    const cleanup = await stopOwnedChild(serverProcess);
    const detail = cleanup.forced || !cleanup.exited
      ? strings(currentLocale).cleanupUnknown
      : strings(currentLocale).startupRetry;
    await dialog.showMessageBox({ type: 'error', title: strings(currentLocale).displayName,
      message: strings(currentLocale).startupFailed, detail, buttons: [strings(currentLocale).ok] });
    quitting = true;
    app.quit();
  }
});

app.on('before-quit', (event) => {
  if (quitting) return;
  event.preventDefault();
  quitting = true;
  powerGuard?.dispose();
  void stopOwnedChild(serverProcess).then(async (cleanup) => {
    if (cleanup.forced || !cleanup.exited || serverProcess?.exitCode !== 0) {
      await dialog.showMessageBox({
        type: 'warning',
        title: strings(currentLocale).displayName,
        message: strings(currentLocale).stopUnknown,
        detail: strings(currentLocale).stopDetail,
        buttons: [strings(currentLocale).ok],
      });
    }
  }).finally(() => app.quit());
});

// Closing the window on a Mac leaves the app running, as Mac apps do: a task in
// progress carries on instead of being stopped by a click on the close button.
// Quit (Cmd-Q or the menu) still stops the service through before-quit.
app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
