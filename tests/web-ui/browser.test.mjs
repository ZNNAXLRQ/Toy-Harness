import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync, statSync } from 'node:fs';
import { once } from 'node:events';
import { mkdir, mkdtemp, open, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';

const BROWSER_ENV = 'TOY_HARNESS_BROWSER';

// Common install locations, probed when TOY_HARNESS_BROWSER is not set. The
// stage acceptance runs the plain `node --test tests/web-ui` command on a
// machine that already has Chrome/Edge installed, so silently skipping the
// browser cases there would hide the very regressions they cover.
function defaultBrowserPaths(env = process.env) {
  if (process.platform === 'win32') {
    const roots = [env.ProgramFiles, env['ProgramFiles(x86)'], env.LOCALAPPDATA].filter(Boolean);
    return roots.flatMap((base) => [
      join(base, 'Google', 'Chrome', 'Application', 'chrome.exe'),
      join(base, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
      join(base, 'Chromium', 'Application', 'chrome.exe'),
    ]);
  }
  if (process.platform === 'darwin') {
    return [
      '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
      '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
      '/Applications/Chromium.app/Contents/MacOS/Chromium',
    ];
  }
  const names = ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser',
    'microsoft-edge', 'microsoft-edge-stable'];
  return (env.PATH || '').split(delimiter).filter(Boolean).flatMap((dir) => names.map((name) => join(dir, name)));
}

// Resolution never falls back to a skip: a missing browser is a hard failure
// with an actionable message, because the acceptance criteria require the
// Chromium cases themselves to run.
function resolveBrowser(env = process.env, exists = existsSync) {
  const configured = (env[BROWSER_ENV] || '').trim();
  if (configured) {
    if (exists(configured)) return configured;
    throw new Error(`${BROWSER_ENV} does not name an existing browser executable: ${configured}`);
  }
  const detected = defaultBrowserPaths(env).find((candidate) => exists(candidate));
  if (detected) return detected;
  throw new Error(`No Chromium-family browser found; set ${BROWSER_ENV} to the absolute path of ` +
    'Chrome, Edge, or Chromium');
}

let resolvedExecutable;
function browserExecutable() {
  resolvedExecutable ??= resolveBrowser();
  return resolvedExecutable;
}

const root = new URL('../../static/', import.meta.url);
const repo = fileURLToPath(new URL('../../', import.meta.url));
const mime = { html: 'text/html', css: 'text/css', js: 'application/javascript' };

// The acceptance entry may be re-run against the same checkout.  The launcher
// below always passes ``--database`` so a run never reads or writes the
// project's default database (``data/harness.db``); each case records that
// file's state and asserts it was left exactly as found, which is what proves
// one run cannot see the previous run's sessions, approvals or subagent runs.
const projectDatabase = join(repo, 'data', 'harness.db');

function databaseState(path) {
  try {
    const info = statSync(path);
    return { exists: true, size: info.size, mtimeMs: info.mtimeMs };
  } catch (error) {
    if (error.code === 'ENOENT') return { exists: false, size: 0, mtimeMs: 0 };
    throw error;
  }
}

// A browser case that just booted its own private database must see no
// sessions until it creates one; a leftover row means the case inherited the
// previous acceptance run's records.
async function sessionIds(origin) {
  const response = await fetch(`${origin}/api/sessions`);
  assert.ok(response.ok, `session list failed (${response.status})`);
  return (await response.json()).sessions.map((session) => session.id);
}


// A fresh worktree has no `.venv`, and the stage entry runs Python right after
// these tests. Prepare the locked environment once, exactly like the entry script.
function ensureProjectEnvironment() {
  const python = process.platform === 'win32'
    ? join(repo, '.venv', 'Scripts', 'python.exe') : join(repo, '.venv', 'bin', 'python');
  if (existsSync(python)) return python;
  const sync = spawnSync('uv', ['sync', '--locked'], { cwd: repo, encoding: 'utf8' });
  if (sync.error) throw new Error(`uv sync --locked could not start: ${sync.error.message}`);
  if (sync.status !== 0) {
    throw new Error(`uv sync --locked exited ${sync.status}\n${(sync.stderr || '').trim().split(/\r?\n/).slice(-10).join('\n')}`);
  }
  if (!existsSync(python)) throw new Error(`uv sync --locked did not create ${python}`);
  return python;
}

// Boot the offline Web app without assuming a repository-relative
// interpreter: use the synced .venv when present, otherwise let uv resolve
// the locked environment (the acceptance entry runs `uv sync --locked` first).
function pythonLauncher() {
  const venvPython = join(repo, '.venv',
    ...(process.platform === 'win32' ? ['Scripts', 'python.exe'] : ['bin', 'python']));
  if (existsSync(venvPython)) return { command: venvPython, args: ['-m'] };
  return { command: 'uv', args: ['run', 'python', '-m'] };
}

async function evaluateIn(run, expression) {
  const { result, exceptionDetails } = await run('Runtime.evaluate', { expression, returnByValue: true });
  assert.ok(!exceptionDetails, exceptionDetails?.exception?.description);
  return result.value;
}

async function offlineServer(t, { profiles = [], database = null, workspace = null,
  port: reservedPort = null, script = null, offline = true, envLines: customEnvLines = null,
  toolConfig = null } = {}) {
  ensureProjectEnvironment();
  let port = reservedPort;
  if (port == null) {
    const reservation = createServer().listen(0, '127.0.0.1');
    await once(reservation, 'listening');
    port = reservation.address().port;
    await new Promise((resolve) => reservation.close(resolve));
  }
  const temp = await mkdtemp(join(tmpdir(), 'toy-harness-web-'));
  // A restart case reuses both the launch root and the database of the server
  // it replaces; every other case owns a fresh workspace.
  const workspacePath = workspace ?? join(temp, 'workspace');
  const logPath = join(temp, 'server.log');
  // Every case boots its own SQLite file, so re-running the acceptance suite
  // never shows the previous run's sessions, approvals or subagent runs.  A
  // restart case passes the ``database`` path returned by an earlier call to
  // share exactly that file; nothing else ever shares state.
  const databasePath = database ?? join(temp, 'state.db');
  const projectDatabaseBefore = databaseState(projectDatabase);
  if (workspace === null) {
    await mkdir(workspacePath);
    await writeFile(join(workspacePath, 'hello.txt'), 'hello Web UI');
  }
  // Every test process gets its own managed model settings file.  The browser
  // cases therefore never read or write the checkout's real .env, and a model
  // profile created by a run is removed with this temporary directory.
  const providerEnvFile = join(temp, 'provider.env');
  const envLines = customEnvLines ? [...customEnvLines] : [`MODEL=${JSON.stringify('fake-default-model')}`];
  if (profiles.length) {
    envLines.push(`MODEL_PROFILES=${JSON.stringify(JSON.stringify(profiles))}`);
  }
  await writeFile(providerEnvFile, `${envLines.join('\n')}\n`, 'utf8');
  let toolConfigPath = null;
  if (toolConfig !== null) {
    toolConfigPath = join(temp, 'tool-config.json');
    await writeFile(toolConfigPath, JSON.stringify(toolConfig), 'utf8');
  }
  const { command, args: commandArgs } = pythonLauncher();
  const log = await open(logPath, 'w');
  const entry = script ? ['-c', script] : [...commandArgs, 'app.web'];
  const cliArgs = [
    ...entry, '--workspace', workspacePath,
    ...(offline ? ['--offline'] : []),
    '--port', String(port), '--provider-env-file', providerEnvFile,
    '--database', databasePath,
    ...(toolConfigPath ? ['--tool-config', toolConfigPath] : []),
  ];
  const childEnv = { ...process.env };
  if (!offline || customEnvLines) {
    for (const key of ['PROVIDER', 'MODEL', 'BASE_URL', 'OPENAI_API_KEY', 'DEEPSEEK_API_KEY',
      'ANTHROPIC_API_KEY', 'MODEL_PROFILES']) {
      delete childEnv[key];
    }
  }
  const server = spawn(command, cliArgs,
    { cwd: repo, env: childEnv, stdio: ['ignore', log.fd, log.fd] });
  let launchError;
  server.once('error', (error) => { launchError = error; });
  await log.close();
  const stop = async () => {
    if (server.pid && server.exitCode == null && server.signalCode == null) {
      const exited = once(server, 'exit').catch(() => undefined);
      if (process.platform === 'win32') {
        // The Windows venv redirector launches a separate Python process.
        const killer = spawn('taskkill.exe', ['/pid', String(server.pid), '/t', '/f'], { stdio: 'ignore' });
        await once(killer, 'exit').catch(() => undefined);
      }
      if (server.exitCode == null && server.signalCode == null) server.kill();
      // A server that exited while the killer was starting never emits another
      // 'exit'; the race keeps cleanup from waiting forever.
      await Promise.race([exited, sleep(10_000)]);
    }
  };
  t.after(async () => {
    await stop();
    // A browser launcher that fell back to ``database.path`` from
    // config/config.yaml would create or touch this file; the acceptance suite
    // must stay isolated from the checkout's default state.
    assert.deepEqual(databaseState(projectDatabase), projectDatabaseBefore,
      'the browser launcher must not write the project database');
    await rm(temp, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  });
  const origin = `http://127.0.0.1:${port}`;
  try {
    await until(async () => {
      if (launchError) throw launchError;
      if (server.exitCode != null) throw new Error(`Web server exited (${server.exitCode})`);
      return (await fetch(`${origin}/api/runtime`).catch(() => null))?.ok;
    }, 'offline Web startup', { timeoutMs: 60_000 });
  } catch (error) {
    throw new Error(`${error.message}\n${(await readFile(logPath, 'utf8')).trim().split(/\r?\n/).slice(-10).join('\n')}`);
  }
  // Match the server's canonical workspace even when TEMP uses a Windows path alias.
  return { origin, port, workspace: await realpath(workspacePath), database: databasePath, stop };
}

const POLL_INTERVAL_MS = 50;
// A starved renderer can miss a local evaluate for tens of seconds on a loaded
// host; a minute is long enough to ride that out while still failing a wedged
// session instead of hanging the acceptance run.
const COMMAND_TIMEOUT_MS = 60_000;
// A cold Chrome launch on a busy host (the real browser cases run next to the
// Python suite) can take far longer than the five seconds a plain 100-attempt
// budget allows, so the waits below are bounded by wall-clock time instead.
const DEVTOOLS_STARTUP_TIMEOUT_MS = 60_000;

// ``options`` is either an attempt count (the default budget used by page-level
// waits) or ``{ attempts, timeoutMs }`` for waits that must survive a slow host.
async function until(check, description, options = 100) {
  const attempts = typeof options === 'number' ? options : (options.attempts ?? Number.POSITIVE_INFINITY);
  const timeoutMs = typeof options === 'number' ? null : options.timeoutMs;
  const deadline = timeoutMs == null ? Number.POSITIVE_INFINITY : Date.now() + timeoutMs;
  for (let i = 0; i < attempts; i++) {
    const value = await check();
    if (value) return value;
    if (Date.now() >= deadline) break;
    await sleep(POLL_INTERVAL_MS);
  }
  assert.fail(`Timed out: ${description}`);
}

// Killing only the launcher PID leaves Chrome's renderer/GPU children behind on
// Windows; those orphan trees keep the next launch slow and hold the profile, so
// the whole tree is terminated like the offline server above.
async function terminateProcessTree(child) {
  if (!child.pid || child.exitCode != null || child.signalCode != null) return;
  const exited = once(child, 'exit').catch(() => undefined);
  if (process.platform === 'win32') {
    try {
      const killer = spawn('taskkill.exe', ['/pid', String(child.pid), '/t', '/f'], { stdio: 'ignore' });
      await once(killer, 'exit').catch(() => undefined);
    } catch {
      // taskkill is best-effort; the plain kill below is the fallback.
    }
  }
  if (child.exitCode == null && child.signalCode == null) child.kill();
  await Promise.race([exited, sleep(10_000)]);
}

// Node's `rm` retries a locked path with exponential backoff, so a Chromium
// profile still holding a memory-mapped spellcheck dictionary burns ~100s and
// then fails a case whose assertions already passed.  Retry on a short fixed
// cadence instead, and treat a still-locked temp tree as reclaimable by the OS
// rather than a test failure.
const PROFILE_CLEANUP_TIMEOUT_MS = 15_000;
const PROFILE_CLEANUP_RETRY_MS = 200;

async function removeProfile(dir, { timeoutMs = PROFILE_CLEANUP_TIMEOUT_MS } = {}) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    try {
      await rm(dir, { recursive: true, force: true });
      return true;
    } catch {
      if (Date.now() >= deadline) return false;
      await sleep(PROFILE_CLEANUP_RETRY_MS);
    }
  }
}

async function browser(t, executable) {
  const profile = await mkdtemp(join(tmpdir(), 'toy-harness-browser-'));
  const logPath = join(profile, 'chrome-stderr.log');
  const log = await open(logPath, 'w');
  const process = spawn(executable, ['--headless', '--disable-gpu', '--disable-background-networking',
    '--no-first-run', '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'],
  { stdio: ['ignore', 'ignore', log.fd] });
  await log.close();
  let launchError;
  process.once('error', (error) => { launchError = error; });
  let shutdown;
  // Shutdown runs in this hook before the socket is closed below, so the
  // graceful `Browser.close` still has a live DevTools session to use.  A
  // failed launch never defines it, and then the hard kill is the cleanup.
  t.after(async () => {
    if (shutdown) { await shutdown(); return; }
    await terminateProcessTree(process);
    await removeProfile(profile);
  });
  let started;
  try {
    started = await until(async () => {
      if (launchError) throw launchError;
      if (process.exitCode != null) throw new Error(`Chromium exited before DevTools was ready (${process.exitCode})`);
      const file = await readFile(join(profile, 'DevToolsActivePort'), 'utf8').catch(() => '');
      const lines = file.trim().split(/\r?\n/);
      return lines[1] && lines;
    }, 'Chromium DevTools startup', { timeoutMs: DEVTOOLS_STARTUP_TIMEOUT_MS });
  } catch (error) {
    // Chrome's own stderr explains launch failures the DevTools wait cannot see.
    const stderr = await readFile(logPath, 'utf8').catch(() => '');
    const tail = stderr.trim().split(/\r?\n/).slice(-10).join('\n');
    throw new Error(tail ? `${error.message}\n${tail}` : error.message);
  }
  const [port, browserPath] = started;
  const socket = new WebSocket(`ws://127.0.0.1:${port}${browserPath}`);
  t.after(() => socket.close());
  // A socket that never opens would hang the case; bound the handshake too.
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Chromium DevTools socket did not open')),
      COMMAND_TIMEOUT_MS);
    timer.unref?.();
    const settle = (action) => (event) => {
      clearTimeout(timer);
      action(event);
    };
    socket.addEventListener('open', settle(() => resolve()), { once: true });
    socket.addEventListener('error', settle(() => reject(new Error('Chromium DevTools socket failed'))),
      { once: true });
    socket.addEventListener('close', settle(() => reject(new Error('Chromium DevTools socket closed before opening'))),
      { once: true });
  });
  let id = 0;
  const pending = new Map();
  const exceptions = [];
  const requests = [];
  const listeners = new Map();
  // Session-scoped CDP events (for example Fetch.requestPaused) are delivered
  // through an explicit listener so a case can intercept one request without
  // changing the application under test.
  const on = (method, handler) => {
    const handlers = listeners.get(method) ?? new Set();
    handlers.add(handler);
    listeners.set(method, handlers);
    return () => handlers.delete(handler);
  };
  // A crashed renderer or a closed DevTools socket would otherwise leave every
  // outstanding command pending forever and hang the whole acceptance run, so
  // pending commands are failed loudly instead of waiting on a dead session.
  const failPending = (reason) => {
    for (const [, [, reject]] of pending) reject(reason);
    pending.clear();
  };
  socket.addEventListener('close', () => failPending(new Error('Chromium DevTools socket closed')));
  socket.addEventListener('error', () => failPending(new Error('Chromium DevTools socket failed')));
  process.once('exit', (code) => failPending(new Error(`Chromium exited during the test (${code})`)));
  socket.addEventListener('message', ({ data }) => {
    const message = JSON.parse(data);
    if (message.method === 'Runtime.exceptionThrown') exceptions.push(message.params.exceptionDetails);
    if (message.method === 'Network.requestWillBeSent') requests.push(message.params.request);
    for (const handler of listeners.get(message.method) ?? []) {
      Promise.resolve().then(() => handler(message.params)).catch(() => undefined);
    }
    if (!pending.has(message.id)) return;
    const [resolve, reject] = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
  });
  const command = (method, params = {}, sessionId) => {
    const message = { id: ++id, method, params, sessionId };
    // Include the failing expression so a stall names the page wait it hit.
    const detail = typeof params?.expression === 'string' ? ` ${params.expression.slice(0, 120)}` : '';
    const promise = new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (pending.delete(message.id)) reject(new Error(`DevTools command timed out: ${method}${detail}`));
      }, COMMAND_TIMEOUT_MS);
      timer.unref?.();
      pending.set(message.id, [(value) => { clearTimeout(timer); resolve(value); },
        (error) => { clearTimeout(timer); reject(error); }]);
      try {
        socket.send(JSON.stringify(message));
      } catch (error) {
        pending.delete(message.id);
        clearTimeout(timer);
        reject(error);
      }
    });
    // A command whose wait was already abandoned must not resurface as a late
    // unhandled rejection and fail a case that has finished.
    promise.catch(() => undefined);
    return promise;
  };
  const tab = async () => {
    const { targetId } = await command('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await command('Target.attachToTarget', { targetId, flatten: true });
    const run = (method, params) => command(method, params, sessionId);
    await run('Runtime.enable');
    await run('Network.enable');
    return run;
  };
  shutdown = async () => {
    // Chrome flushes and unmaps its profile (including spellcheck dictionaries)
    // only on a clean shutdown; the kill below covers a wedged renderer.
    await Promise.race([command('Browser.close').catch(() => undefined), sleep(5_000)]);
    await terminateProcessTree(process);
    await removeProfile(profile);
  };
  return { tab, exceptions, requests, on };
}

test('browser executable resolution honors the explicit path and fails loudly when absent', async (t) => {
  const temp = await mkdtemp(join(tmpdir(), 'toy-harness-browser-path-'));
  t.after(() => rm(temp, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 }));
  const fake = join(temp, 'chrome.exe');
  await writeFile(fake, '');
  assert.equal(resolveBrowser({ [BROWSER_ENV]: fake }), fake);
  assert.throws(() => resolveBrowser({ [BROWSER_ENV]: join(temp, 'missing.exe') }),
    /TOY_HARNESS_BROWSER does not name an existing browser executable/);
  assert.throws(() => resolveBrowser({}), /No Chromium-family browser found/);
});

test('prepares the locked project environment for the stage Python entry', () => {
  const python = ensureProjectEnvironment();
  assert.ok(existsSync(python), `${python} must exist after preparation`);
});

test('browser: real Web lifecycle, search navigation, current-session settings and responsive sidebar', {
  // Server boot plus a cold Chrome launch on a loaded host: both waits are
  // bounded by their own deadlines, so the case budget has to cover them.
  timeout: 240_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const executable = browserExecutable();
  const { origin, workspace: launchWorkspace } = await offlineServer(t);
  const { tab, exceptions, requests } = await browser(t, executable);
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const api = async (path) => (await fetch(`${origin}${path}`)).json();
  const json = (value) => JSON.stringify(value);
  const ready = (page) => until(() => evaluate(`document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]') !== null`), page);
  const navigate = async (path, page) => { await run('Page.navigate', { url: `${origin}${path}` }); await ready(page); };
  const settled = () => until(() => evaluate('!document.querySelector("#send").disabled'), 'run settled');
  const setConversationQuery = (value) => evaluate(`{
    const field = document.querySelector('#conversation-search');
    field.value = ${JSON.stringify(value)};
    field.dispatchEvent(new Event('input'));
  }`);
  const visibleTurns = () => evaluate(`new Set([...document.querySelectorAll('#chat-stream [data-turn-id]')]
    .map((node) => node.dataset.turnId)).size`);

  await navigate('/html/index.html?mode=web', 'chat');
  assert.equal(await evaluate('document.querySelectorAll("#session-history a").length'), 0);
  assert.equal(await evaluate('sessionStorage.getItem("toy-harness.web.sessions.v3")'), null);
  assert.match(await text('#chat-stream'), /还没有发送问题/);

  // Real Web chrome: separate rounded/raised cards, a dashed empty state and
  // status-coloured mode; the demo-mode wording must never reach the real page.
  const chrome = await evaluate(`{
    const cards = [...document.querySelectorAll('#page .card')];
    const mode = document.querySelector('.badge.mode');
    const grid = document.querySelector('#page .grid');
    ({
      mode: mode.textContent,
      modeColor: getComputedStyle(mode).backgroundColor,
      cards: cards.map((card) => {
        const rect = card.getBoundingClientRect();
        return {
          radius: parseFloat(getComputedStyle(card).borderTopLeftRadius),
          shadow: getComputedStyle(card).boxShadow,
          left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
        };
      }),
      grid: parseFloat(getComputedStyle(grid).columnGap),
      empty: getComputedStyle(document.querySelector('#chat-stream .empty')).borderStyle,
      demo: /示例模式|本地演示|演示用户|演示消息|所有演示会话|丢失演示进度/.test(document.body.innerText),
      chromeText: [document.querySelector('.masthead').innerText, document.querySelector('main > footer').innerText],
      widths: [document.documentElement.scrollWidth, innerWidth],
    });
  }`);
  assert.match(chrome.mode, /^Web 模式/);
  assert.notEqual(chrome.modeColor, 'rgb(236, 240, 243)');
  assert.equal(chrome.demo, false, 'real Web pages hide demo-mode wording');
  for (const text of chrome.chromeText) assert.doesNotMatch(text, /演示|示例模式/, 'shared Web chrome uses real-service wording');
  assert.ok(chrome.cards.length >= 2, 'chat and operations are separate cards');
  assert.ok(chrome.cards.every(({ radius, shadow }) => radius >= 12 && shadow !== 'none'), 'cards are rounded and raised');
  assert.ok(chrome.grid >= 8, `cards keep their spacing (${chrome.grid}px)`);
  const cardRects = [...chrome.cards].sort((left, right) => left.left - right.left || left.top - right.top);
  assert.ok(cardRects.slice(1).every((card, index) => card.left - cardRects[index].right >= 8 || card.top - cardRects[index].bottom >= 8));
  assert.equal(chrome.empty, 'dashed');
  assert.ok(chrome.widths[0] <= chrome.widths[1]);

  await evaluate('document.querySelector("#message").value = "first real message"; document.querySelector("#composer").requestSubmit()');
  await until(() => evaluate('document.querySelectorAll("#session-history a").length === 1'), 'first send creates session');
  await until(() => text('#chat-stream').then((value) => value.includes('first real message')), 'first message rendered');
  await settled();
  const sessionId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  const history = await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3"))');
  assert.equal(history.web.length, 1);
  assert.equal(history.web[0].id, sessionId);
  assert.equal(await evaluate('document.querySelector(\"#session-history a\").dataset.sessionSource'), 'server');
  assert.equal(history.web[0].turns[0].prompt, 'first real message');
  // DSH-style first-prompt naming: the browser derives a short title from the
  // first non-empty user message without a model request.
  assert.equal(history.web[0].title, 'first real message');
  assert.equal(history.web[0].title_source, 'auto');

  // In-session search filters the rendered turn anchors in place; it must never
  // append a second list of navigation links above the conversation.
  await evaluate('document.querySelector("#message").value = "second searchable message"; document.querySelector("#composer").requestSubmit()');
  await until(() => text('#chat-stream').then((value) => value.includes('second searchable message')), 'second message rendered');
  await settled();
  assert.equal(await visibleTurns(), 2);
  await setConversationQuery('first real message');
  assert.equal(await visibleTurns(), 1);
  assert.match(await text('#chat-stream'), /first real message/);
  assert.doesNotMatch(await text('#chat-stream'), /second searchable message/);
  assert.equal(await evaluate('document.querySelectorAll("#conversation-results a, #conversation-results .search-result").length'), 0);
  assert.match(await text('#conversation-results'), /1 个匹配轮次/);
  await setConversationQuery('');
  assert.equal(await visibleTurns(), 2);
  assert.equal(await text('#conversation-results'), '');
  // A later round never renames the session: only the first prompt names it.
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[0].title'),
    'first real message');

  // The shared sidebar keeps markup order for both paint and Tab order, and the
  // workspace search sits under the "工作区" heading, above the history list.
  assert.deepEqual(await evaluate(`[...document.querySelector('.sidebar').children].map((node) => node.className)`),
    ['brand', 'button primary new-link', 'nav-label', 'sidebar-search', 'history-nav', 'task-nav', 'sidebar-foot']);
  assert.equal(await evaluate('document.querySelector(".task-nav a:first-child").textContent.includes("操作队列")'), true);
  assert.equal(await evaluate('document.querySelector(".task-nav a:nth-child(2)").textContent.includes("审批队列")'), true);
  const boxes = await evaluate(`{
    const box = (selector) => document.querySelector(selector).getBoundingClientRect();
    const label = box('.nav-label');
    const search = box('.sidebar-search');
    const historyList = box('#session-history');
    ({ labelBottom: label.bottom, labelLeft: label.left, searchTop: search.top,
      searchLeft: search.left, historyTop: historyList.top });
  }`);
  assert.ok(boxes.searchTop >= boxes.labelBottom, 'workspace search below the title');
  assert.ok(boxes.searchTop <= boxes.historyTop, 'workspace search above the history list');
  assert.ok(Math.abs(boxes.searchLeft - boxes.labelLeft) <= 8, 'workspace search aligned with the title');


  await navigate(`/html/settings.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'settings');
  assert.doesNotMatch(await text('#current-session-summary'), /会话名称|名称来源|会话 ID/);
  assert.match(await text('#current-session-summary'), /2/);
  await evaluate('document.querySelector("#current-session-name").value = "renamed session"; document.querySelector("#current-session-form").requestSubmit()');
  await until(() => text('#current-session-status').then((value) => value.includes('已保存')), 'session renamed');
  assert.doesNotMatch(await text('#current-session-summary'), /名称来源|renamed session/);
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[0].title_source'), 'manual');
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[0].title'), 'renamed session');
  await run('Page.reload');
  await ready('settings');
  assert.equal(await evaluate('document.querySelector("#current-session-name").value'), 'renamed session');
  assert.doesNotMatch(await text('#current-session-summary'), /名称来源|renamed session/);

  // Global workspace search uses the compact operation-style result capsule:
  // name, type, status and owning session in one focusable link.
  await evaluate(`{
    const field = document.querySelector('#global-search');
    field.value = 'first real message';
    field.dispatchEvent(new Event('input'));
  }`);
  await until(() => evaluate('document.querySelectorAll("#global-search-results .search-result").length === 1'), 'workspace search result');
  assert.equal(await evaluate('document.querySelector("#global-search-results .search-result").tagName'), 'A');
  assert.deepEqual(await evaluate(`[...document.querySelectorAll('#global-search-results .search-result .result-meta span')]
    .map((node) => node.textContent)`), ['消息', '已记录', 'renamed session']);
  assert.equal(await evaluate('getComputedStyle(document.querySelector("#global-search-results .search-result")).borderRadius'), '999px');
  const resultHref = await evaluate('document.querySelector("#global-search-results .search-result").href');
  assert.match(resultHref, /session=/);
  assert.match(resultHref, /message=turn-/);
  await evaluate('document.querySelector("#global-search-results .search-result").click()');
  await ready('chat');
  assert.match(await evaluate('location.search'), new RegExp(`session=${encodeURIComponent(sessionId)}`));
  assert.match(await evaluate('location.search'), /message=turn-/);
  assert.match(await text('#chat-stream'), /first real message/);

  await evaluate('document.querySelector(".new-link").click()');
  await ready('chat');
  assert.equal(await evaluate('document.querySelectorAll("#session-history a").length'), 1);
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web.length'), 1);
  await evaluate('document.querySelector(".sidebar-foot").click()');
  await ready('settings');
  assert.match(await evaluate('location.search'), /session=__none__/);
  assert.match(await text('#current-session-summary'), /尚未创建会话/);
  assert.equal(await evaluate('document.querySelector("#current-session-name").disabled'), true);
  assert.equal(await evaluate('document.querySelector("#current-session-form button").disabled'), true);
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web.length'), 1);
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[0].title'), 'renamed session');
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate('document.querySelector("#message").value = "second real message"; document.querySelector("#composer").requestSubmit()');
  await until(() => evaluate('document.querySelectorAll("#session-history a").length === 2'), 'second send creates session');
  await until(() => text('#chat-stream').then((value) => value.includes('second real message')), 'second message rendered');
  await settled();
  await evaluate(`document.querySelector('#session-history a[data-session-id="' + ${JSON.stringify(sessionId)} + '"]').click()`);
  await until(() => evaluate(`new URL(location.href).searchParams.get('session') === ${JSON.stringify(sessionId)}`), 'selected session URL');
  await ready('chat');
  await evaluate('document.querySelector(".sidebar-foot").click()');
  await ready('settings');
  assert.match(await evaluate('location.search'), new RegExp(`session=${encodeURIComponent(sessionId)}`));
  assert.equal(await evaluate('document.querySelector("#current-session-name").value'), 'renamed session');
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[0].title'), 'second real message');
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[1].title'), 'renamed session');
  assert.doesNotMatch(await text('body'), /demo|演示/i);


  // Narrow viewport: no horizontal overflow, the settings entry stays visible,
  // and Tab follows the markup order from the create link through the search
  // field, history list, task navigation and settings entry.
  await run('Emulation.setDeviceMetricsOverride', { width: 320, height: 820, deviceScaleFactor: 1, mobile: false });
  assert.equal(await evaluate('document.documentElement.scrollWidth <= innerWidth'), true, 'fits at 320px');
  assert.equal(await evaluate('document.querySelector(".sidebar-foot").checkVisibility()'), true);
  const narrowWeb = await evaluate(`{
    ({ widths: [document.documentElement.scrollWidth, innerWidth],
       cards: [...document.querySelectorAll('#page .card')].map((card) => [card.scrollWidth, card.clientWidth]),
       offenders: [...document.querySelectorAll('#page *')].filter((node) => {
         const rect = node.getBoundingClientRect();
         return rect.width > 0 && rect.right > innerWidth + 0.5;
       }).slice(0, 5).map((node) => node.className || node.tagName) });
  }`);
  assert.ok(narrowWeb.widths[0] <= narrowWeb.widths[1], `real Web page fits at 320px: ${JSON.stringify(narrowWeb)}`);
  assert.deepEqual(narrowWeb.offenders, []);
  assert.ok(narrowWeb.cards.every(([scroll, client]) => scroll <= client), JSON.stringify(narrowWeb.cards));

  const pressKey = async (key, code, windowsVirtualKeyCode) => {
    for (const type of ['rawKeyDown', 'keyUp']) {
      await run('Input.dispatchKeyEvent', { type, key, code, windowsVirtualKeyCode });
    }
  };

  await evaluate('document.querySelector(".new-link").focus()');
  await pressKey('Tab', 'Tab', 9);
  assert.equal(await evaluate('document.activeElement.id'), 'global-search');
  await pressKey('Tab', 'Tab', 9);
  assert.equal(await evaluate('document.activeElement.closest("#session-history") !== null'), true);
  await evaluate('document.querySelector(".task-nav a:last-child").focus()');
  await pressKey('Tab', 'Tab', 9);
  assert.equal(await evaluate('document.activeElement.matches(".sidebar-foot")'), true);
  await run('Emulation.clearDeviceMetricsOverride');

  // A long history scrolls inside the list instead of pushing the fixed entries
  // out of the sidebar.
  await evaluate(`{
    const store = JSON.parse(sessionStorage.getItem('toy-harness.web.sessions.v3'));
    for (let i = 0; i < 20; i++) {
      const stamp = Date.now();
      store.web.push({ id: 'web-seed-' + i, title: 'Seed session ' + i, created_at: stamp, updated_at: stamp, turns: [] });
    }
    sessionStorage.setItem('toy-harness.web.sessions.v3', JSON.stringify(store));
  }`);
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'chat');
  assert.equal(await evaluate(`document.querySelector('#session-history').scrollHeight >
    document.querySelector('#session-history').clientHeight`), true, 'history list scrolls independently');
  assert.equal(await evaluate('document.querySelector(".sidebar-foot").checkVisibility()'), true);

  assert.deepEqual(exceptions, []);
  assert.ok(requests.some(({ url }) => url === `${origin}/api/runtime`));
});

// The offline app can take several seconds to finish its startup GETs on a
// loaded host. Keep navigation waits bounded within the 240s case budget.
function webPageReadiness({ origin, run, exceptions, on }) {
  const responses = [];
  on('Network.responseReceived', ({ response, type }) => {
    if (response.url.startsWith(`${origin}/`) && (type === 'Document' || type === 'Fetch')) {
      responses.push({ url: response.url, status: response.status });
      if (responses.length > 12) responses.shift();
    }
  });
  const ready = async (page, step = page, matchesUrl = () => true) => {
    let state = null;
    let timer;
    // Cap even an in-flight evaluate, whose normal CDP timeout is longer.
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error('Timed out waiting for Web page readiness')), 30_000);
    });
    try {
      await until(async () => {
        state = await Promise.race([evaluateIn(run, `(() => {
          const page = document.querySelector('#page');
          const error = document.querySelector('#error');
          return { url: location.href, page: page?.dataset.page ?? null, hidden: page?.hidden ?? null,
            ariaBusy: page?.getAttribute('aria-busy') ?? null,
            error: error && !error.hidden && error.checkVisibility() ? error.textContent.trim() : '' };
        })()`), timeout]);
        const url = new URL(state.url);
        const matches = url.origin === origin && state.page === page && matchesUrl(url);
        if (matches && state.error) throw new Error(state.error);
        return matches && state.hidden === false && state.ariaBusy === 'false';
      }, step, { timeoutMs: 30_000 });
    } catch (error) {
      assert.fail(`${step}: ${error.message}\nLast page state: ${JSON.stringify(state)}\n` +
        `Browser exceptions: ${JSON.stringify(exceptions)}\nRecent server responses: ${JSON.stringify(responses)}`);
    } finally {
      clearTimeout(timer);
    }
  };
  const navigate = async (path, page) => {
    const url = new URL(path, origin).href;
    await run('Page.navigate', { url });
    await ready(page, `navigate to ${path}`, (actual) => actual.href === url);
  };
  return { ready, navigate };
}

// These cases were split from the monolithic detail/history/workspace regression.
// Each case owns a fresh temporary SQLite database and Chrome profile.
async function detailBrowserCase(t) {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const { origin, workspace: launchWorkspace } = await offlineServer(t);
  const { tab, exceptions, on } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const json = (value) => JSON.stringify(value);
  const api = async (path) => (await fetch(`${origin}${path}`)).json();
  const readiness = webPageReadiness({ origin, run, exceptions, on });
  const ready = (page, step = page, sessionId) => readiness.ready(page, step, (url) =>
    sessionId === undefined || url.searchParams.get('session') === sessionId);
  const { navigate } = readiness;
  const settled = () => until(() => evaluate('!document.querySelector("#send").disabled'), 'run settled');
  const send = async (prompt) => {
    await evaluate(`document.querySelector('#message').value = ${json(prompt)};
      document.querySelector('#composer').requestSubmit()`);
    await settled();
  };
  const store = () => evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3"))');
  return { origin, launchWorkspace, tab, exceptions, run, evaluate, text, json, api, ready,
    navigate, settled, send, store };
}

test('browser: server sessions span tabs, titles persist and detail history switches', {
  timeout: 240_000,
}, async (t) => {
  const { origin, tab, exceptions, run, evaluate, text, json, ready, navigate, send, store } =
    await detailBrowserCase(t);

  // First prompt names the session; a later round never renames it.
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await send('Plan release checklist');
  await until(() => text('#session-history').then((value) => value.includes('Plan release checklist')), 'auto title in history');
  const firstId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  let data = await store();
  assert.equal(data.web[0].title, 'Plan release checklist');
  assert.equal(data.web[0].title_source, 'auto');
  await send('and add a follow-up task');
  data = await store();
  assert.equal(data.web[0].title, 'Plan release checklist');
  assert.equal(data.web[0].turns.length, 2);

  // A second session receives its own first-prompt title.
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await send('Triage flaky tests');
  await until(() => evaluate('document.querySelectorAll("#session-history a").length === 2'), 'two sessions');
  const secondId = (await evaluate('[...document.querySelectorAll("#session-history a")].map((link) => link.dataset.sessionId)'))
    .find((id) => id !== firstId);
  data = await store();
  assert.equal(data.web.find((session) => session.id === secondId).title, 'Triage flaky tests');
  assert.equal(data.web.find((session) => session.id === secondId).title_source, 'auto');

  // A second tab has its own (empty) tab storage.  The server list still shows
  // both sessions and a deep link restores the durable transcript.
  const secondRun = await tab();
  const evaluateSecond = (expression) => evaluateIn(secondRun, expression);
  const secondText = (selector) => evaluateSecond(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  await secondRun('Page.navigate', { url: `${origin}/html/index.html?mode=web&session=${encodeURIComponent(firstId)}` });
  await until(() => evaluateSecond('document.querySelector(\'#page[data-page="chat"]:not([hidden])[aria-busy="false"]\') !== null'), 'second tab chat');
  assert.equal(await evaluateSecond('sessionStorage.getItem("toy-harness.web.sessions.v3")'), null,
    'another tab starts without the first tab\'s local transcript');
  await until(() => evaluateSecond('document.querySelectorAll("#session-history a[data-session-source=\\"server\\"]").length === 2'),
    'second tab lists server sessions');
  assert.match(await secondText('#chat-stream'), /Plan release checklist/);
  assert.match(await secondText('#chat-stream'), /and add a follow-up task/);
  await evaluateSecond(`document.querySelector('#session-history a[data-session-id="${secondId}"]').click()`);
  await until(() => evaluateSecond(`new URL(location.href).searchParams.get('session') === ${json(secondId)}`), 'second tab session switch');
  await until(() => secondText('#chat-stream').then((value) => value.includes('Triage flaky tests')), 'second tab restored session');

  // Return to the first tab before testing its detail page, as a user would.
  await run('Page.bringToFront');
  // Without a session parameter the detail page keeps its empty state while the
  // left history column remains the switcher.
  await navigate('/html/sessions.html?mode=web', 'sessions');
  assert.equal(await evaluate('document.querySelector("#session-empty").checkVisibility()'), true);
  assert.equal(await evaluate('document.querySelector("#session-detail-content").checkVisibility()'), false);
  assert.equal(await evaluate('document.querySelector("#session-chat-link").checkVisibility()'), false);
  assert.equal(await evaluate('document.querySelector("#session-history").checkVisibility()'), true);
  assert.equal(await evaluate('document.querySelectorAll("#session-history a").length'), 2);
  assert.equal(await evaluate('document.querySelectorAll("#session-history a[aria-current]").length'), 0);

  // Clicking history on the detail page stays on sessions.html and swaps detail.
  await evaluate(`document.querySelector('#session-history a[data-session-id="${firstId}"]').click()`);
  await ready('sessions', 'open first session from detail history', firstId);
  assert.match(await evaluate('location.pathname'), /\/html\/sessions\.html$/);
  assert.equal(await evaluate('document.querySelector("#session-history a[aria-current=page]").dataset.sessionId'), firstId);
  assert.match(await text('#session-summary'), /Plan release checklist/);
  assert.match(await text('#session-summary'), /首条消息自动概括/);
  const chatHref = await evaluate('document.querySelector("#session-chat-link").href');
  assert.match(chatHref, /\/html\/index\.html\?/);
  assert.match(chatHref, new RegExp(`session=${encodeURIComponent(firstId)}`));
  const layout = await evaluate(`(() => {
    const head = document.querySelector('.session-detail .section-head');
    const link = document.querySelector('#session-chat-link');
    const title = document.querySelector('#sessions-title');
    const headRect = head.getBoundingClientRect();
    const linkRect = link.getBoundingClientRect();
    return {
      lastChild: head.lastElementChild === link,
      rightAligned: Math.abs(headRect.right - linkRect.right) <= 1,
      afterTitle: linkRect.left >= title.getBoundingClientRect().right,
      contextLink: document.querySelector('a[href="#context"]') !== null,
      checkpointCard: document.querySelector('#checkpoint-rollback') !== null,
    };
  })()`);
  assert.equal(layout.lastChild, true, 'chat link closes the current-session title row');
  assert.equal(layout.rightAligned, true, 'chat link sits at the right edge');
  assert.equal(layout.afterTitle, true, 'chat link follows the title');
  assert.equal(layout.contextLink, false);
  assert.equal(layout.checkpointCard, false);

  // Manual rename wins immediately, survives a reload and is never replaced by
  // the automatic first-message summary.
  await evaluate('document.querySelector("#session-name").value = "Manual release plan"; document.querySelector("#session-rename-form").requestSubmit()');
  await until(() => text('#session-rename-status').then((value) => value.includes('已保存会话名称')), 'rename saved');
  data = await store();
  assert.equal(data.web.find((session) => session.id === firstId).title, 'Manual release plan');
  assert.equal(data.web.find((session) => session.id === firstId).title_source, 'manual');
  assert.match(await text('#session-history'), /Manual release plan/);
  await run('Page.reload');
  await ready('sessions');
  assert.match(await text('#session-summary'), /Manual release plan/);
  assert.match(await text('#session-summary'), /手动重命名/);
  assert.equal(await evaluate('document.querySelector("#session-history a[aria-current=page]").dataset.sessionId'), firstId);

  // Switching to the other session from the detail history swaps the card and
  // keeps that session's own automatic title after a reload.
  await evaluate(`document.querySelector('#session-history a[data-session-id="${secondId}"]').click()`);
  await ready('sessions', 'open second session from detail history', secondId);
  assert.match(await text('#session-summary'), /Triage flaky tests/);
  assert.equal(await evaluate('document.querySelector("#session-history a[aria-current=page]").dataset.sessionId'), secondId);
  assert.doesNotMatch(await text('#session-summary'), /Manual release plan/);
  await run('Page.reload');
  await ready('sessions');
  assert.match(await text('#session-summary'), /Triage flaky tests/);
  assert.match(await text('#session-summary'), /首条消息自动概括/);

  assert.deepEqual(exceptions, []);
});

test('browser: legacy tab history derives titles without touching saved timestamps', {
  timeout: 240_000,
}, async (t) => {
  const { exceptions, run, evaluate, text, json, ready, navigate, send, store } =
    await detailBrowserCase(t);

  // A tab upgraded from a build that named every session 「新会话」 already holds
  // a transcript.  The detail page adopts the title of the earliest non-empty
  // user message, keeps a typed legacy name, never rewrites the saved
  // timestamps, and a later round never renames it from its second prompt.
  const legacyStamp = 1_700_000_000_000;
  const legacyDefaultId = 'web-legacy-default';
  const legacyManualId = 'web-legacy-manual';
  // This case owns an empty Chrome profile, so seed the same-origin tab storage
  // first: navigating to the chat page establishes the origin for sessionStorage.
  await navigate('/html/index.html?mode=web', 'chat');
  await evaluate(`(() => {
    sessionStorage.setItem('toy-harness.web.sessions.v3', JSON.stringify({ web: [
      { id: ${json(legacyDefaultId)}, title: '新会话', created_at: ${legacyStamp}, updated_at: ${legacyStamp},
        turns: [
          { id: 'turn-legacy-1', prompt: 'Review release checklist', response: 'old answer',
            status: 'completed', events: [] },
          { id: 'turn-legacy-2', prompt: 'Second prompt', response: 'another answer',
            status: 'completed', events: [] },
        ] },
      { id: ${json(legacyManualId)}, title: 'Legacy manual name', created_at: ${legacyStamp},
        updated_at: ${legacyStamp}, turns: [
          { id: 'turn-legacy-3', prompt: 'Unrelated first prompt', response: 'done',
            status: 'completed', events: [] },
        ] },
    ] }));
  })()`);
  await navigate(`/html/sessions.html?mode=web&session=${encodeURIComponent(legacyDefaultId)}`, 'sessions');
  assert.match(await text('#session-summary'), /Review release checklist/);
  assert.match(await text('#session-summary'), /首条消息自动概括/);
  assert.doesNotMatch(await text('#session-summary'), /Second prompt/);
  assert.equal(await evaluate('document.querySelector("#session-name").value'), 'Review release checklist');
  assert.match(await text('#session-history'), /Review release checklist/);
  await run('Page.reload');
  await ready('sessions');
  assert.match(await text('#session-summary'), /Review release checklist/);
  assert.match(await text('#session-summary'), /首条消息自动概括/);
  let data = await store();
  let legacy = data.web.find((session) => session.id === legacyDefaultId);
  assert.equal(legacy.created_at, legacyStamp);
  assert.equal(legacy.updated_at, legacyStamp, 'deriving a title must not count as session activity');

  // A legacy typed name still wins; the transcript must not replace it.
  await navigate(`/html/sessions.html?mode=web&session=${encodeURIComponent(legacyManualId)}`, 'sessions');
  assert.match(await text('#session-summary'), /Legacy manual name/);
  assert.match(await text('#session-summary'), /手动重命名/);
  assert.doesNotMatch(await text('#session-summary'), /Unrelated first prompt/);
  await run('Page.reload');
  await ready('sessions');
  assert.match(await text('#session-summary'), /Legacy manual name/);
  data = await store();
  legacy = data.web.find((session) => session.id === legacyManualId);
  assert.equal(legacy.title, 'Legacy manual name');
  assert.equal(legacy.updated_at, legacyStamp);

  // Sending the next message keeps the first-message title instead of adopting
  // the newer prompt, in the UI and in the history written back to storage.
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(legacyDefaultId)}`, 'chat');
  assert.match(await text('#chat-session'), /Review release checklist/);
  await send('Third message after upgrade');
  assert.match(await text('#chat-session'), /Review release checklist/);
  data = await store();
  legacy = data.web.find((session) => session.id === legacyDefaultId);
  assert.equal(legacy.title, 'Review release checklist');
  assert.equal(legacy.title_source, 'auto');
  assert.equal(legacy.turns.length, 3);

  assert.deepEqual(exceptions, []);
});

test('browser: workspace registry, default and explicit roots decide session dirs at 320px', {
  timeout: 240_000,
}, async (t) => {
  const { launchWorkspace, exceptions, run, evaluate, text, json, api, ready, navigate, settled, send } =
    await detailBrowserCase(t);

  // This case owns a fresh database, so create and manually rename its own
  // baseline session before exercising the workspace registry and detail layout.
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await send('Plan release checklist');
  await until(() => text('#session-history').then((value) => value.includes('Plan release checklist')), 'auto title in history');
  const firstId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  await navigate(`/html/sessions.html?mode=web&session=${encodeURIComponent(firstId)}`, 'sessions');
  await evaluate('document.querySelector("#session-name").value = "Manual release plan"; document.querySelector("#session-rename-form").requestSubmit()');
  await until(() => text('#session-rename-status').then((value) => value.includes('已保存会话名称')), 'rename saved');

  // Server workspace registry: registering, renaming and choosing the default
  // all go through SQLite, and the default really decides a new session's dir.
  const alpha = join(launchWorkspace, 'alpha');
  const beta = join(launchWorkspace, 'beta');
  await mkdir(alpha, { recursive: true });
  await mkdir(beta, { recursive: true });
  await navigate(`/html/sessions.html?mode=web&session=${encodeURIComponent(firstId)}`, 'sessions');
  assert.equal(await evaluate('document.querySelector("#workspace-register-form").checkVisibility()'), true);
  assert.match(await text('#workspace-runtime'), /实际运行目录/);
  assert.doesNotMatch(await text('#workspace-runtime'), /登记路径/);
  assert.match(await text('#workspace-source-badge'), /服务端/);
  assert.equal(await evaluate('document.querySelector("#session-summary").checkVisibility()'), true);
  assert.match(await text('#workspace-precedence'), /默认工作区/);
  const registerWorkspace = async (path, name) => evaluate(`(() => {
    document.querySelector('#workspace-path').value = ${json(path)};
    document.querySelector('#workspace-name').value = ${json(name)};
    document.querySelector('#workspace-register-form').requestSubmit();
  })()`);
  await evaluate(`document.querySelector('#workspace-path').value = 'Project';
    document.querySelector('#workspace-create').click()`);
  await until(() => text('#workspace-list').then((value) => value.includes('Project')), 'new folder registered');
  assert.ok((await api('/api/workspaces')).workspaces.some(row => row.name === 'Project' && row.available));
  await registerWorkspace('alpha', 'Alpha workspace');
  await until(() => text('#workspace-list').then((value) => value.includes('Alpha workspace')), 'alpha registered');
  await registerWorkspace('beta', 'Beta workspace');
  await until(() => text('#workspace-list').then((value) => value.includes('Beta workspace')), 'beta registered');
  let workspaces = (await api('/api/workspaces')).workspaces;
  const alphaRow = workspaces.find((row) => row.path.toLowerCase() === alpha.toLowerCase());
  const betaRow = workspaces.find((row) => row.path.toLowerCase() === beta.toLowerCase());
  assert.ok(alphaRow && betaRow, 'both workspaces are in the server registry');

  await evaluate(`(() => {
    const select = document.querySelector('#workspace-select');
    select.value = ${json(alphaRow.id)};
    select.dispatchEvent(new Event('change'));
    document.querySelector('#workspace-rename').value = 'Alpha renamed';
    document.querySelector('#workspace-rename-form').requestSubmit();
  })()`);
  await until(() => text('#workspace-list').then((value) => value.includes('Alpha renamed')), 'workspace renamed');
  assert.match(await text('#workspace-list'), /Alpha renamed/);
  assert.match(await text('#session-history'), /Alpha renamed/, 'sidebar reflects the server workspace name');

  await evaluate(`(() => {
    const select = document.querySelector('#workspace-select');
    select.value = ${json(alphaRow.id)};
    select.dispatchEvent(new Event('change'));
    document.querySelector('#workspace-set-default').click();
  })()`);
  await until(async () => (await api('/api/workspaces')).workspaces
    .find((row) => row.id === alphaRow.id)?.default === true, 'server default workspace');
  await until(() => evaluate(`document.querySelector('[data-workspace-id="${alphaRow.id}"]').textContent.includes('默认')`),
    'default badge');

  // A new session preselects the server default, and the accepted first prompt
  // is created in that directory unless the composer explicitly switches.
  const submitPrompt = async (prompt) => {
    await evaluate(`document.querySelector('#message').value = ${json(prompt)};
      document.querySelector('#composer').requestSubmit()`);
    await until(() => text('#chat-stream').then((value) => value.includes(prompt)), 'prompt rendered');
    await settled();
  };
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await until(() => evaluate(`document.querySelector('#workspace-select').value === ${json(alphaRow.id)}`),
    'default workspace preselected');
  assert.equal(await evaluate('document.querySelector("#workspace-select").disabled'), false);
  const beforeDefault = new Set((await api('/api/sessions')).sessions.map((row) => row.id));
  await submitPrompt('default workspace session');
  const createdDefault = (await api('/api/sessions')).sessions
    .find((row) => !beforeDefault.has(row.id));
  assert.ok(createdDefault, 'the default-workspace prompt created a server session');
  assert.equal(createdDefault.workspace_id, alphaRow.id);
  const createdDefaultDetail = await api(`/api/sessions/${createdDefault.id}`);
  assert.equal(createdDefaultDetail.session.cwd.toLowerCase(), alpha.toLowerCase());
  assert.equal(await evaluate('document.querySelector("#workspace-select").disabled'), true,
    'a created session keeps its fixed directory');
  assert.match(await text('#session-history'), /Alpha renamed/);
  assert.match(await text('#session-history'), /default workspace/);

  // Explicitly switching the composer workspace is also real: the next session
  // is created in beta even while alpha remains the server default.
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate(`(() => {
    const select = document.querySelector('#workspace-select');
    select.value = ${json(betaRow.id)};
    select.dispatchEvent(new Event('change'));
  })()`);
  const beforeBeta = new Set((await api('/api/sessions')).sessions.map((row) => row.id));
  await submitPrompt('beta workspace session');
  const createdBeta = (await api('/api/sessions')).sessions
    .find((row) => !beforeBeta.has(row.id));
  assert.ok(createdBeta);
  assert.equal(createdBeta.workspace_id, betaRow.id);
  assert.equal((await api(`/api/sessions/${createdBeta.id}`)).session.cwd.toLowerCase(),
    beta.toLowerCase());

  // While alpha is still the default, the launch root remains explicitly
  // selectable with its real workspace id, and choosing it must not silently
  // fall back to the default subdirectory.
  const launchRoot = workspaces.find((row) => row.path.toLowerCase() === launchWorkspace.toLowerCase());
  assert.ok(launchRoot, 'the launch root is registered at startup');
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  const initialOptions = await evaluate(`[...document.querySelector('#workspace-select').options]
    .map((option) => ({ value: option.value, label: option.textContent }))`);
  const autoOption = initialOptions.find((option) => option.value === '');
  assert.match(autoOption.label, /使用服务端默认工作区/, 'empty value follows the server default');
  assert.ok(initialOptions.some((option) => option.value === launchRoot.id && /启动根目录/.test(option.label)),
    'registered launch root is an explicit option with its real id');
  await evaluate(`(() => {
    const select = document.querySelector('#workspace-select');
    select.value = ${json(launchRoot.id)};
    select.dispatchEvent(new Event('change'));
  })()`);
  const beforeExplicitRoot = new Set((await api('/api/sessions')).sessions.map((row) => row.id));
  await submitPrompt('explicit launch root session');
  const createdExplicitRoot = (await api('/api/sessions')).sessions
    .find((row) => !beforeExplicitRoot.has(row.id));
  assert.ok(createdExplicitRoot, 'the explicit launch-root prompt created a server session');
  assert.notEqual(createdExplicitRoot.workspace_id, alphaRow.id);
  assert.equal(createdExplicitRoot.workspace_id, launchRoot.id);
  assert.equal((await api(`/api/sessions/${createdExplicitRoot.id}`)).session.cwd.toLowerCase(),
    launchWorkspace.toLowerCase());

  // The empty option itself keeps omitting workspace_id, so it follows the
  // current server default while alpha is default.
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate(`(() => {
    const select = document.querySelector('#workspace-select');
    select.value = '';
    select.dispatchEvent(new Event('change'));
  })()`);
  const beforeAutoDefault = new Set((await api('/api/sessions')).sessions.map((row) => row.id));
  await submitPrompt('empty value follows server default');
  const createdAutoDefault = (await api('/api/sessions')).sessions
    .find((row) => !beforeAutoDefault.has(row.id));
  assert.ok(createdAutoDefault, 'the empty-value prompt created a server session');
  assert.equal(createdAutoDefault.workspace_id, alphaRow.id);
  assert.equal((await api(`/api/sessions/${createdAutoDefault.id}`)).session.cwd.toLowerCase(),
    alpha.toLowerCase());

  // Clearing the server default changes only new sessions; existing sessions
  // keep the directory fixed at creation.
  await navigate('/html/sessions.html?mode=web', 'sessions');
  assert.equal(await evaluate('document.querySelector("#session-empty").checkVisibility()'), true);
  assert.equal(await evaluate('document.querySelector("#workspace-register-form").checkVisibility()'), true);
  await evaluate('document.querySelector("#workspace-clear-default").click()');
  await until(async () => (await api('/api/workspaces')).workspaces
    .every((row) => row.default === false), 'default workspace cleared');
  await until(() => evaluate('document.querySelector("#workspace-clear-default").disabled'), 'clear default disabled');
  assert.equal((await api(`/api/sessions/${firstId}`)).session.cwd.toLowerCase(),
    launchWorkspace.toLowerCase(), 'an existing session keeps its directory');

  // Without a server default a new session keeps the launch root option selected
  // and omits workspace_id, so the server falls back to the real launch root.
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  assert.equal(await evaluate('document.querySelector("#workspace-select").value'), '',
    'no server default leaves the launch root option selected');
  assert.equal(await evaluate('document.querySelector("#workspace-select").disabled'), false);
  const beforeRoot = new Set((await api('/api/sessions')).sessions.map((row) => row.id));
  await submitPrompt('session after clearing workspace default');
  const createdRoot = (await api('/api/sessions')).sessions
    .find((row) => !beforeRoot.has(row.id));
  assert.ok(createdRoot, 'the launch-root prompt created a server session');
  const launchRootRow = workspaces.find((row) =>
    row.path.toLowerCase() === launchWorkspace.toLowerCase());
  assert.equal(createdRoot.workspace_id,
    launchRootRow?.id ?? null, 'the new session belongs to the launch root, not a registered default');
  assert.equal((await api(`/api/sessions/${createdRoot.id}`)).session.cwd.toLowerCase(),
    launchWorkspace.toLowerCase());

  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(firstId)}`, 'chat');
  assert.match(await text('#chat-session'), /Manual release plan/);
  const firstWorkspaceId = (await api(`/api/sessions/${firstId}`)).session.workspace_id ?? '';
  assert.equal(await evaluate('document.querySelector("#workspace-select").value'),
    firstWorkspaceId, 'an existing session shows its own fixed workspace');
  assert.equal(await evaluate('document.querySelector("#workspace-select").disabled'), true);
  const stored = await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3"))');
  assert.equal(stored.web.find((session) => session.id === firstId).title, 'Manual release plan');

  // The detail page still fits a narrow viewport with the history column, the
  // title-row chat link and the workspace card all reachable.
  await navigate(`/html/sessions.html?mode=web&session=${encodeURIComponent(firstId)}`, 'sessions');
  await run('Emulation.setDeviceMetricsOverride', { width: 320, height: 820, deviceScaleFactor: 1, mobile: false });
  const narrow = await evaluate(`({
    fits: document.documentElement.scrollWidth <= innerWidth,
    history: document.querySelector('#session-history').checkVisibility(),
    chatLink: document.querySelector('#session-chat-link').checkVisibility(),
    workspace: document.querySelector('#workspace-runtime').checkVisibility(),
    offenders: [...document.querySelectorAll('#page *')].filter((node) => {
      const rect = node.getBoundingClientRect();
      return rect.width > 0 && rect.right > innerWidth + 0.5;
    }).slice(0, 5).map((node) => node.className || node.tagName),
  })`);
  assert.equal(narrow.fits, true);
  assert.equal(narrow.history, true);
  assert.equal(narrow.chatLink, true);
  assert.equal(narrow.workspace, true);
  assert.deepEqual(narrow.offenders, []);
  await run('Emulation.clearDeviceMetricsOverride');

  assert.deepEqual(exceptions, []);
});

test('browser: real approval queue survives refresh, resumes once and records denial', {
  // Two approval round trips plus two real chat runs; a loaded host spent 166s
  // here once, so the case budget stays comfortably above that.
  timeout: 240_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const { origin, workspace } = await offlineServer(t);
  // A fresh run owns a fresh SQLite file: a leftover row here would mean the
  // case inherited the previous acceptance run's approvals.
  assert.deepEqual(await sessionIds(origin), [], 'a fresh browser run must not inherit earlier sessions');
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const ready = (page) => until(() => evaluate(`document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]') !== null`), page);
  const navigate = async (path, page) => { await run('Page.navigate', { url: `${origin}${path}` }); await ready(page); };
  const send = async (prompt) => {
    await evaluate(`document.querySelector('#message').value = ${JSON.stringify(prompt)};
      document.querySelector('#composer').requestSubmit()`);
    await until(() => evaluate('!document.querySelector("#send").disabled'), 'run settled');
  };

  await navigate('/html/tools.html?mode=web', 'tools');
  await until(() => evaluate('document.querySelector(\'input[aria-label="write_file 工具开关"]\') !== null'), 'write_file toggle');
  await evaluate('document.querySelector(\'input[aria-label="write_file 工具开关"]\').click()');
  assert.equal(await evaluate(`JSON.parse(localStorage.getItem('toy-harness.web.tools.v1')).includes('write_file')`), true);

  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await send('browser approval request');
  await until(() => text('#chat-stream').then((value) => value.includes('等待审批')), 'chat reports waiting approval');
  const sessionId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  assert.ok(sessionId);

  await navigate(`/html/approvals.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'approvals');
  await until(() => evaluate(`document.querySelectorAll('#approval-list [data-approval-id]').length === 1`), 'approval row');
  assert.match(await text('#approval-list'), /write_file/);
  assert.equal(await evaluate(`(() => {
    const card = document.querySelector('#approval-list article');
    card.scrollIntoView({ block: 'center' });
    const r = card.getBoundingClientRect();
    const hit = document.elementFromPoint(r.right - 8, r.top + r.height / 2);
    return hit === card.querySelector('a.row-target') && hit.href.includes('approvals.html');
  })()`), true, 'approval card padding opens details, never approves');
  assert.equal(await evaluate('document.querySelector("#approval-list [data-approval-id]").dataset.status'), 'pending');

  // Refresh is a new page load; the real process queue must still be there.
  await run('Page.reload');
  await ready('approvals');
  await until(() => evaluate(`document.querySelectorAll('#approval-list [data-approval-id]').length === 1`), 'approval row after refresh');
  assert.equal(await evaluate('document.querySelector("#approval-list [data-approval-id]").dataset.status'), 'pending');

  await evaluate('document.querySelector(\'#approval-list [data-decision="approved"]\').click()');
  await until(() => evaluate(`document.querySelector('#approval-list [data-status="approved"]') !== null`), 'approved row');
  await until(() => evaluate(`document.querySelectorAll('#approval-audit [data-audit-id]').length === 1`), 'approval audit');
  assert.match(await text('#approval-audit'), /已批准/);
  assert.equal(await readFile(join(workspace, 'approval-demo.txt'), 'utf8'), 'Offline approval demonstration.');

  // A second real turn must not execute after a denial; preserve a sentinel to
  // prove the write tool was never dispatched.
  await writeFile(join(workspace, 'approval-demo.txt'), 'preserved before denial');
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'chat');
  await send('browser denial request');
  await until(() => text('#chat-stream').then((value) => value.includes('等待审批')), 'second waiting approval');
  await navigate(`/html/approvals.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'approvals');
  await until(() => evaluate(`document.querySelectorAll('#approval-list [data-approval-id][data-status="pending"]').length === 1`), 'second approval row');
  await evaluate('document.querySelector(\'#approval-list [data-approval-id][data-status="pending"] [data-decision="denied"]\').click()');
  await until(() => evaluate(`document.querySelector('#approval-list [data-status="denied"]') !== null`), 'denied row');
  await until(() => evaluate(`document.querySelectorAll('#approval-audit [data-audit-id]').length === 2`), 'denial audit');
  assert.equal(await readFile(join(workspace, 'approval-demo.txt'), 'utf8'), 'preserved before denial');
  assert.match(await text('#approval-audit'), /已拒绝/);

  // The demo reuses one call id in both rounds.  A link from an older build only
  // carries that call id, so it cannot pick a round: keep both candidates
  // visible, claim nothing and focus nothing.
  const decided = await evaluate(`[...document.querySelectorAll('#approval-list [data-approval-id]')]
    .map((row) => ({ id: row.dataset.approvalId, status: row.dataset.status,
      run: row.dataset.runId, call: row.dataset.callId }))`);
  assert.equal(decided.length, 2, 'both decided approvals stay in the queue');
  assert.deepEqual([...new Set(decided.map(({ call }) => call))], ['offline-write-approval']);
  assert.deepEqual(decided.map(({ status }) => status).sort(), ['approved', 'denied']);
  assert.equal(new Set(decided.map(({ run }) => run)).size, 2, 'the reused call id belongs to two runs');
  await navigate(`/html/approvals.html?mode=web&session=${encodeURIComponent(sessionId)}` +
    '&operation=offline-write-approval#review', 'approvals');
  await until(() => evaluate(`document.querySelectorAll('#approval-list [data-approval-id]').length === 2`),
    'ambiguous old link keeps both candidates');
  assert.doesNotMatch(await text('#approval-notice'), /已定位审批/);
  assert.match(await text('#approval-notice'), /多个轮次/);
  assert.equal(await evaluate('document.querySelector("[data-focused=true]") === null'), true,
    'an ambiguous old link marks no row as located');
  assert.equal(await evaluate('document.querySelector("#approval-list [aria-current]") === null'), true);
  assert.equal(await evaluate('document.activeElement?.dataset.approvalId ?? null'), null);
  // The real approval id disambiguates the same call id and focuses exactly it.
  const chosen = decided.find(({ status }) => status === 'denied');
  await navigate(`/html/approvals.html?mode=web&session=${encodeURIComponent(sessionId)}` +
    `&operation=${encodeURIComponent(chosen.call)}&approval=${encodeURIComponent(chosen.id)}#review`, 'approvals');
  await until(() => evaluate(`document.querySelectorAll('#approval-list [data-approval-id]').length === 1`),
    'real approval id isolates one row');
  await until(() => evaluate(`document.activeElement?.dataset.approvalId === ${JSON.stringify(chosen.id)}`),
    'isolated approval focused');
  assert.equal(await text('#approval-notice').then((value) => value.includes(chosen.id)), true);
  assert.equal(await evaluate('document.querySelector("[data-focused=true]")?.dataset.approvalId'), chosen.id);
  assert.deepEqual(exceptions, []);
});

test('browser: real subagent delegation streams, shows the summary and re-queries after refresh', {
  // Two real chat turns (delegating and non-delegating sessions), two page
  // reloads and the scope switches; slower hosts need well over 90s here.
  timeout: 240_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const { origin } = await offlineServer(t);
  // A fresh run owns a fresh SQLite file: a leftover row here would mean the
  // case inherited the previous acceptance run's subagent runs.
  assert.deepEqual(await sessionIds(origin), [], 'a fresh browser run must not inherit earlier sessions');
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const ready = (page) => until(() => evaluate(`document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]') !== null`), page);
  const navigate = async (path, page) => { await run('Page.navigate', { url: `${origin}${path}` }); await ready(page); };

  await navigate('/html/tools.html?mode=web', 'tools');
  await until(() => evaluate('document.querySelector(\'input[aria-label="delegate_task 工具开关"]\') !== null'), 'delegate toggle');
  assert.match(await text('#tool-list'), /可委派/);
  assert.match(await text('#tool-list'), /仅父轮/);
  assert.doesNotMatch(await text('#tool-list'), /服务端已关闭/);
  assert.match(await text('#unavailable-list'), /服务端已关闭网络访问/);
  assert.match(await text('#unavailable-list'), /服务端已关闭本机命令执行/);
  await evaluate('document.querySelector(\'input[aria-label="delegate_task 工具开关"]\').click()');
  assert.equal(await evaluate(`JSON.parse(localStorage.getItem('toy-harness.web.tools.v1')).includes('delegate_task')`), true);

  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate('document.querySelector("#message").value = "delegate a background review"; document.querySelector("#composer").requestSubmit()');
  await until(() => text('#chat-stream').then((value) => value.includes('Offline delegation finished')), 'parent summary rendered');
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'delegation settled');
  await until(() => text('#operation-stream').then((value) => value.includes('Offline subagent review complete.')),
    'subagent summary in operations');
  const sessionId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  assert.ok(sessionId);
  const detail = await (await fetch(`${origin}/api/sessions/${encodeURIComponent(sessionId)}`)).json();
  const expectedReplies = detail.messages.filter(m => m.role === 'assistant' && m.content.trim()).map(m => m.content);
  const parentReplies = () => evaluate(`[...document.querySelectorAll('#chat-stream .update .message-text')].map(n => n.textContent.trim())`);
  assert.deepEqual(await parentReplies(), expectedReplies);

  await navigate(`/html/subagents.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'subagents');
  await until(() => evaluate('document.querySelectorAll("#subagent-list [data-subagent-run-id]").length === 1'),
    'subagent run row');
  const runId = await evaluate('document.querySelector("#subagent-list [data-subagent-run-id]").dataset.subagentRunId');
  assert.ok(runId);
  assert.equal(await evaluate('document.querySelector("#subagent-list [data-subagent-run-id]").dataset.status'), 'success');
  assert.match(await text('#subagent-list'), /Review the workspace/);
  assert.match(await text('#subagent-detail'), /read_file、list_files/);
  assert.ok(await evaluate('document.querySelector("#subagent-list .queue-workspace .queue-session .queue-group .queue-heading h3").textContent.includes("delegate a background review")'));
  assert.match(await text('#subagent-list'), /12 tokens · 2 步/);
  assert.match(await text('#subagent-results'), /Offline subagent review complete\./);
  await until(() => text('#subagent-detail').then((value) => value.includes('授权工具')), 'selected subagent detail');
  assert.match(await text('#subagent-detail'), /read_file/);
  assert.match(await text('#subagent-detail'), /list_files/);
  assert.match(await text('#subagent-detail'), /审批状态/);
  assert.match(await text('#subagent-detail'), /真实用量/);

  // Refresh is a new page load; the process-local run must still be queryable
  // and must not be dispatched a second time.
  await run('Page.reload');
  await ready('subagents');
  await until(() => evaluate('document.querySelectorAll("#subagent-list [data-subagent-run-id]").length === 1'),
    'subagent row after refresh');
  assert.equal(await evaluate('document.querySelector("#subagent-list [data-subagent-run-id]").dataset.subagentRunId'), runId);
  assert.equal(await evaluate('document.querySelector("#subagent-list [data-subagent-run-id]").dataset.status'), 'success');
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'chat');
  assert.match(await text('#operation-stream .agent-report .markdown'), /Offline subagent review complete/);
  assert.deepEqual(await parentReplies(), expectedReplies);
  assert.equal(await evaluate('document.querySelectorAll("#chat-stream .message:not(.update)").length'), 1);
  // A second session that never delegates must not inherit session A's run when
  // the scope is switched to the current session: list, results and detail are
  // all rendered from the same filtered rows.
  await navigate('/html/tools.html?mode=web', 'tools');
  await until(() => evaluate('document.querySelector(\'input[aria-label="delegate_task 工具开关"]\') !== null'),
    'delegate toggle before disabling');
  await evaluate('document.querySelector(\'input[aria-label="delegate_task 工具开关"]\').click()');
  assert.equal(await evaluate(`JSON.parse(localStorage.getItem('toy-harness.web.tools.v1')).includes('delegate_task')`), false);

  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate('document.querySelector("#message").value = "plain turn"; document.querySelector("#composer").requestSubmit()');
  await until(() => text('#chat-stream').then((value) => value.includes('Offline demonstration finished')),
    'second session turn', 200);
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'second session settled');
  const otherSessionId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  assert.ok(otherSessionId && otherSessionId !== sessionId);

  await navigate(`/html/subagents.html?mode=web&session=${encodeURIComponent(otherSessionId)}`, 'subagents');
  await until(() => evaluate('document.querySelectorAll("#subagent-list [data-subagent-run-id]").length === 1'),
    'workspace-wide run visible from the other session', 200);
  assert.equal(await evaluate('document.querySelector("#subagent-scope").value'), 'all');
  assert.match(await text('#subagent-results'), /Offline subagent review complete\./);
  assert.equal((await text('#subagent-detail')).includes(sessionId), true);

  await evaluate('document.querySelector("#subagent-scope").value = "current"; ' +
    'document.querySelector("#subagent-scope").dispatchEvent(new Event("change"))');
  await until(() => text('#subagent-count').then((value) => value === '0 条'), 'current session scope is empty');
  assert.equal(await evaluate('document.querySelectorAll("#subagent-list [data-subagent-run-id]").length'), 0);
  assert.doesNotMatch(await text('#subagent-results'), /Offline subagent review complete\./);
  assert.doesNotMatch(await text('#subagent-list'), /Review the workspace/);
  assert.equal((await text('#subagent-detail')).includes(sessionId), false);
  assert.doesNotMatch(await text('#subagent-detail'), /Review the workspace/);

  await evaluate('document.querySelector("#subagent-scope").value = "all"; ' +
    'document.querySelector("#subagent-scope").dispatchEvent(new Event("change"))');
  await until(() => text('#subagent-count').then((value) => value === '1 条'), 'workspace scope restores the run');
  assert.match(await text('#subagent-results'), /Offline subagent review complete\./);
  assert.match(await text('#subagent-detail'), /授权工具/);
  assert.deepEqual(exceptions, []);
});

test('browser: SQLite checkpoint rollback preserves chat and links to persisted results', { timeout: 240_000 }, async (t) => {
  // Only the model is scripted; file writes, compensation, HTTP and SQLite are real.
  const script = `
import argparse, json, uvicorn
from pathlib import Path
from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.web.api import create_app
p = argparse.ArgumentParser()
for flag in ('workspace', 'port', 'provider-env-file', 'database'):
    p.add_argument('--' + flag)
p.add_argument('--offline', action='store_true')
a = p.parse_args()
writes = iter([[], [('note.txt', 'first')], [('note.txt', 'second')],
               [('left.txt', 'new left'), ('right.txt', 'new right')],
               [('later.txt', 'new later')]])
def provider():
    calls = [ToolCall(str(i), 'write_file', json.dumps({'file_path': path, 'content': content}))
             for i, (path, content) in enumerate(next(writes))]
    responses = [ModelResponse(tool_calls=calls, finish_reason='tool_calls', tokens=1)] if calls else []
    return FakeProvider(responses + [ModelResponse(content='checkpoint test answer', tokens=1)])
uvicorn.run(create_app(a.workspace, offline=True, fake_provider_factory=provider,
                       database_path=a.database, provider_env_file=Path(a.provider_env_file)),
            host='127.0.0.1', port=int(a.port), access_log=False)
`;
  const first = await offlineServer(t, { script });
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expr) => evaluateIn(run, expr);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)}).textContent`);
  const ready = (page) => until(() => evaluate(`Boolean(document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]'))`), page);
  const look = async (path, page, origin = first.origin) => {
    await run('Page.navigate', { url: new URL(path, origin).href });
    await ready(page);
  };
  const click = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const href = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)}).getAttribute('href')`);
  const key = async (name, vk) => {
    await run('Input.dispatchKeyEvent', { type: 'keyDown', key: name, code: name, windowsVirtualKeyCode: vk,
      ...(name === 'Enter' ? { text: '\r' } : {}) });
    await run('Input.dispatchKeyEvent', { type: 'keyUp', key: name, code: name, windowsVirtualKeyCode: vk });
  };
  const id = 'browser-rollback-session';
  const checkpoints = `/html/checkpoints.html?session=${id}`;
  const start = async (prompt, tools) => {
    const response = await fetch(`${first.origin}/api/runs`, { method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: id, prompt, tools, permission: 'workspace_write' }) });
    const body = await response.json();
    assert.ok(response.ok && body.result?.success, JSON.stringify(body));
  };
  const points = '#checkpoint-list button[data-checkpoint-id]';
  const current = () => evaluate(`document.querySelector('${points}[aria-pressed="true"]').dataset.checkpointId`);
  const create = async (description) => {
    await until(() => evaluate('!document.querySelector("#checkpoint-form button").disabled'), 'checkpoint creation available');
    await evaluate(`document.querySelector('#checkpoint-description').value = ${JSON.stringify(description)};
      document.querySelector('#checkpoint-form').requestSubmit()`);
    await until(() => text('#rollback-preview').then((value) => value.includes(description)), 'created checkpoint preview');
    return current();
  };
  const status = (name, panel = '#rollback-preview') => evaluate(`document.querySelectorAll('${panel} [data-compensation-status="${name}"]').length`);
  const canReview = () => until(() => evaluate('!document.querySelector("#rollback-review").disabled'), 'ready to review')
    .catch(async (error) => { throw new Error(`${error.message}: ${await text('#rollback-preview')}`); });
  const path = (name) => join(first.workspace, name);

  await look('/html/checkpoints.html', 'checkpoints');
  assert.match(await text('#checkpoint-empty'), /请选择/);
  await start('prepare rollback history', ['read_file']);
  await look(`/html/sessions.html?session=${id}`, 'sessions');
  assert.equal(await href('#session-checkpoint-link'), await href('.task-nav a[href*="checkpoints.html"]'));
  await click('#session-checkpoint-link');
  await ready('checkpoints');
  assert.match(await text('#checkpoint-list'), /还没有检查点/);
  assert.equal(await evaluate('document.querySelector("#rollback-review").disabled'), true);
  await create('写入之前');
  await start('first write in same session', ['write_file']);
  await start('second write in same session', ['write_file']);
  assert.equal(await readFile(path('note.txt'), 'utf8'), 'second');
  await look(checkpoints, 'checkpoints');
  assert.match(await text('#checkpoint-list'), /自动检查点/);
  assert.match(await text('#checkpoint-list'), /手动检查点/);
  const latestWrite = `${points}[data-checkpoint-kind="write"]`;
  const secondWrite = await evaluate(`document.querySelector('${latestWrite}').dataset.checkpointId`);
  await run('Emulation.setDeviceMetricsOverride', { width: 320, height: 720, deviceScaleFactor: 1, mobile: false });
  await evaluate(`document.querySelector('${latestWrite}').focus()`);
  await key('Enter', 13);
  await canReview();
  assert.equal(await current(), secondWrite);
  assert.equal(await status('ready'), 1);
  assert.match(await text('#rollback-preview'), /note[.]txt/);
  assert.equal(await evaluate('document.activeElement.id'), 'restore-title');
  const fileChange = '#rollback-preview a[href*="/file-changes/"]';
  const changeHref = await href(fileChange);
  assert.match(await (await fetch(new URL(changeHref, first.origin))).text(), /class="added"/);
  await key('Tab', 9);
  assert.equal(await evaluate('document.activeElement.textContent'), '查看写入差异');
  await key('Tab', 9);
  assert.equal(await evaluate('document.activeElement.id'), 'rollback-review');
  await key('Enter', 13);
  assert.equal(await evaluate('document.activeElement.textContent'), '取消');
  assert.equal(await evaluate(`document.documentElement.scrollWidth <= innerWidth &&
    document.querySelector('dialog').getBoundingClientRect().right <= innerWidth`), true);
  await key('Escape', 27);
  await until(() => evaluate('!document.querySelector("dialog").open && document.activeElement.id === "rollback-review"'), 'cancel restores focus');
  assert.equal(await readFile(path('note.txt'), 'utf8'), 'second');
  await key('Enter', 13);
  await key('Tab', 9);
  await key('Enter', 13);
  await until(() => status('reverted', '#rollback-result'), 'confirmed rollback');
  assert.match(await text('#rollback-result'), /回滚成功/);
  assert.equal(await href('#rollback-result a[href*="/file-changes/"]'), changeHref);
  assert.equal(await readFile(path('note.txt'), 'utf8'), 'first');
  const successHref = await evaluate('location.pathname + location.search');

  const beforePartial = await create('两项补偿之前');
  await start('two independent writes', ['write_file']);
  await writeFile(path('left.txt'), 'external edit');
  await look(checkpoints, 'checkpoints');
  await click(`${points}[data-checkpoint-id="${beforePartial}"]`);
  await canReview();
  assert.equal(await status('conflict'), 1);
  assert.equal(await status('ready'), 1);
  await click('#rollback-review');
  assert.doesNotMatch(await text('#dialog-body'), /later[.]txt/);
  await start('write while rollback confirmation is open', ['write_file']);
  assert.equal(await readFile(path('later.txt'), 'utf8'), 'new later');
  await click('#dialog-actions .primary');
  await until(() => text('#rollback-preview').then((value) => value.includes('回滚范围或状态已变更')), 'stale plan rejected and refreshed');
  assert.match(await text('#rollback-preview'), /later[.]txt/);
  assert.equal(await evaluate('!document.querySelector("#dialog").open && document.querySelector("#rollback-result").hidden'), true);
  assert.equal(await readFile(path('left.txt'), 'utf8'), 'external edit');
  assert.equal(await readFile(path('right.txt'), 'utf8'), 'new right');
  assert.equal(await readFile(path('later.txt'), 'utf8'), 'new later');

  await canReview();
  await click('#rollback-review');
  assert.match(await text('#dialog-body'), /later[.]txt/);
  await click('#dialog-actions .primary');
  await until(() => status('conflict', '#rollback-result'), 'partial rollback result');
  assert.match(await text('#rollback-result'), /回滚部分失败/);
  assert.equal(await status('reverted', '#rollback-result'), 2);
  assert.equal(await readFile(path('left.txt'), 'utf8'), 'external edit');
  await assert.rejects(readFile(path('right.txt')), { code: 'ENOENT' });
  await assert.rejects(readFile(path('later.txt')), { code: 'ENOENT' });
  const partialHref = await evaluate('location.pathname + location.search');
  const rollback = new URL(partialHref, first.origin).searchParams.get('rollback');
  const operationHref = await href('#rollback-result a[href*="tasks.html"]');
  const auditHref = await href('#rollback-result a[href*="audit.html"]');

  await first.stop();
  const next = await offlineServer(t, { database: first.database, workspace: first.workspace, port: first.port });
  await look(successHref, 'checkpoints', next.origin);
  assert.match(await text('#rollback-result'), /回滚成功/);
  assert.equal(await href('#rollback-result a[href*="/file-changes/"]'), changeHref);
  assert.equal(await evaluate(`document.querySelector('${points}[data-checkpoint-id="${secondWrite}"]')`), null);
  await look(auditHref, 'audit', next.origin);
  assert.match(await text('#audit-list'), new RegExp(rollback));
  assert.equal(await href('#audit-list a'), partialHref);
  await look(operationHref, 'tasks', next.origin);
  const row = `#operation-list [data-operation-id="${rollback}"]`;
  await until(() => evaluate(`document.activeElement.dataset.operationId === '${rollback}'`), 'focused rollback operation');
  assert.match(await text(row), /部分失败/);
  assert.equal(await href(`${row} a[href*="audit.html"]`), auditHref);
  assert.equal(await href(`${row} a[href*="checkpoints.html"]`), partialHref);
  await look(`/html/tasks.html?session=${id}&operation=${beforePartial}#operation`, 'tasks', next.origin);
  assert.match(await href(`#operation-list [data-operation-id="${beforePartial}"] a[href*="checkpoints.html"]`), new RegExp(beforePartial));
  await look(`/html/index.html?session=${id}`, 'chat', next.origin);
  assert.match(await text('#chat-stream'), /first write in same session/);
  assert.match(await text('#chat-stream'), /second write in same session/);
  assert.ok(await href(`#operation-history [data-operation-id="${rollback}"]`));
  assert.deepEqual(exceptions, []);
  await next.stop();
});

test('browser: Harness跨模块验收 — SQLite recovery, approval, rollback and delegation', {
  timeout: 240_000,
}, async (t) => {
  // Inspect the scripted model's real input after restarting to verify the
  // locked project instructions and explicitly selected skill.
  const emptyId = 'harness-cross-module-empty';
  const script = (restarted) => `
import argparse, json, uvicorn
from pathlib import Path
from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.web.api import create_app
from app.web.runtime import offline_provider
p = argparse.ArgumentParser()
for flag in ('workspace', 'port', 'provider-env-file', 'database'):
    p.add_argument('--' + flag)
p.add_argument('--offline', action='store_true')
a = p.parse_args()

def call(name, args):
    return ModelResponse(tool_calls=[ToolCall(name + '-acceptance', name, json.dumps(args))],
                         finish_reason='tool_calls', tokens=3)

class ResumeProvider:
    def complete(self, messages, tools):
        text = json.dumps(messages, ensure_ascii=False)
        assert 'LOCKED-PROJECT-RULE' in text and 'LOCKED-SKILL-BODY' in text
        assert 'CHANGED-PROJECT-RULE' not in text and 'CHANGED-SKILL-BODY' not in text
        return ModelResponse(content='Original turn resumed', tokens=5)

if ${restarted ? 'True' : 'False'}:
    import asyncio
    from app.state.persistence.store import SqliteStore
    # The Web API creates sessions on first run. Seed a turnless session via
    # the store without invoking a second startup recovery on this database.
    store = SqliteStore(a.database, workspace=a.workspace)
    asyncio.run(store.create_session(session_id='${emptyId}'))
    # The rejected POST builds a provider before SQLite refuses a new turn.
    # Leave the original continuation and the delegation their own providers.
    providers = iter([FakeProvider([]), ResumeProvider(), offline_provider({'delegate_task'})])
else:
    providers = iter([
        FakeProvider([call('read_file', {'file_path': 'hello.txt'}),
                      ModelResponse(content='Initial history answer', tokens=2)]),
        FakeProvider([call('write_file', {'file_path': 'note.txt', 'content': 'approved content'})]),
    ])
uvicorn.run(create_app(a.workspace, offline=True, fake_provider_factory=lambda: next(providers),
                       database_path=a.database, provider_env_file=Path(a.provider_env_file)),
            host='127.0.0.1', port=int(a.port), access_log=False)
`;
  const first = await offlineServer(t, { script: script(false) });
  const note = join(first.workspace, 'note.txt');
  const instructions = join(first.workspace, 'AGENTS.md');
  const skillDir = join(first.workspace, '.harness', 'skills', 'review');
  const skill = join(skillDir, 'SKILL.md');
  const skillText = (body) => `---\nname: review\ndescription: Review changes\n---\n${body}\n`;
  await mkdir(skillDir, { recursive: true });
  await writeFile(instructions, 'LOCKED-PROJECT-RULE');
  await writeFile(skill, skillText('LOCKED-SKILL-BODY'));
  await writeFile(note, 'before approval');
  assert.deepEqual(await sessionIds(first.origin), []);
  const id = 'harness-cross-module';
  const detailPath = `/api/sessions/${id}`;
  const json = async (path, body) => {
    const response = await fetch(new URL(path, first.origin), body === undefined ? undefined : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    assert.ok(response.ok, `${path}: HTTP ${response.status}`);
    return response.json();
  };
  const initial = await json('/api/runs', { session_id: id, prompt: 'Read the initial note', tools: ['read_file'] });
  assert.equal(initial.result.response, 'Initial history answer');
  assert.ok(initial.events.some((event) => event.kind === 'tool_end' && event.name === 'read_file'));
  const checkpoint = await json(`${detailPath}/checkpoints`, { description: 'Before the approved write' });
  const pointId = checkpoint.checkpoint.id;

  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const query = (selector) => `document.querySelector(${JSON.stringify(selector)})`;
  const text = (selector) => evaluate(`${query(selector)}?.textContent ?? ''`);
  const href = (selector) => evaluate(`${query(selector)}?.getAttribute('href')`);
  const click = (selector) => evaluate(`${query(selector)}.click()`);
  const look = async (path, page) => {
    assert.ok(path, `missing link for ${page}`);
    await run('Page.navigate', { url: new URL(path, first.origin).href });
    await until(() => evaluate(`Boolean(${query(`#page[data-page="${page}"]:not([hidden])[aria-busy="false"]`)})`), page);
  };
  const scoped = (page) => `/html/${page}.html?session=${id}`;
  const summary = (label) => evaluate(`[...document.querySelectorAll('#session-summary dt')]
    .find((node) => node.textContent === ${JSON.stringify(label)})?.nextElementSibling.textContent`);
  const contextLabels = ['AGENTS.md 版本', '稳定前缀哈希', '技能所属轮次', '本轮技能'];
  const privateContent = /(?:LOCKED|CHANGED)-(?:PROJECT-RULE|SKILL-BODY)/;
  const assertContext = async (context, skillLabel) => {
    assert.deepEqual(await Promise.all(contextLabels.map(summary)), [
      context.agents_md_version ?? '无记录', context.prefix_hash ?? '无记录',
      context.turn_id ?? '无记录', skillLabel,
    ]);
    assert.doesNotMatch(await text('#page'), privateContent);
  };
  const send = (prompt) => evaluate(`document.querySelector('#message').value = ${JSON.stringify(prompt)};
    document.querySelector('#composer').requestSubmit()`);
  const tool = (name) => `input[aria-label="${name} 工具开关"]`;
  await look(scoped('sessions'), 'sessions');
  assert.equal(await summary('本轮技能'), '未选择技能');
  await look(scoped('tools'), 'tools');
  await click(tool('write_file'));
  await look(scoped('index'), 'chat');
  // The actual composer streams the round and its pending approval over SSE.
  await send('Use @review and write the note');
  await until(() => text('#chat-stream').then((value) => value.includes('等待审批')), 'SSE waiting approval');
  await until(() => evaluate(`!${query('#send')}.disabled`), 'waiting turn settled');
  const waiting = await json(detailPath);
  const approval = waiting.approvals.find((row) => row.status === 'pending');
  assert.equal(approval?.tool_name, 'write_file');
  assert.equal(await readFile(note, 'utf8'), 'before approval');
  const locked = waiting.project_context;
  assert.deepEqual(locked, {
    agents_md_version: locked.agents_md_version,
    prefix_hash: locked.prefix_hash,
    turn_id: approval.run_id,
    selected_skills: ['review'],
  });
  assert.match(locked.agents_md_version, /^[0-9a-f]{16}$/);
  assert.match(locked.prefix_hash, /^[0-9a-f]{16}$/);
  assert.doesNotMatch(JSON.stringify(waiting), privateContent);
  await look(scoped('sessions'), 'sessions');
  await assertContext(locked, 'review');
  await first.stop();
  await writeFile(instructions, 'CHANGED-PROJECT-RULE');
  await writeFile(skill, skillText('CHANGED-SKILL-BODY'));

  const second = await offlineServer(t, { script: script(true), workspace: first.workspace,
    database: first.database, port: first.port });
  await evaluate('sessionStorage.clear()');
  await look(scoped('index'), 'chat');
  assert.match(await text('#chat-stream'), /Initial history answer/);
  assert.match(await text('#chat-stream'), /Use @review and write the note/);
  await look(scoped('context'), 'sessions');
  assert.equal(await evaluate('location.pathname'), '/html/sessions.html');
  await assertContext(locked, 'review');
  const restarted = await json(detailPath);
  assert.deepEqual(restarted.project_context, locked);
  assert.doesNotMatch(JSON.stringify(restarted), privateContent);

  const rejected = await fetch(new URL('/api/runs', second.origin), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: id, prompt: 'Read instead', tools: ['read_file'] }),
  });
  assert.equal(rejected.status, 409);
  const afterConflict = await json(detailPath);
  assert.deepEqual(afterConflict.project_context, locked);
  assert.equal(afterConflict.turns.length, restarted.turns.length);
  await evaluate('document.body.dataset.beforeConflictReload = "1"');
  await run('Page.reload');
  await until(async () => !await evaluate('document.body?.dataset.beforeConflictReload') &&
    (await summary('技能所属轮次')) === locked.turn_id, 'reloaded context');
  await assertContext(locked, 'review');
  assert.match(await summary('恢复状态'), /可继续未完成轮次/);
  assert.equal(await summary('已报告 Tokens'), '8');
  await look(await href('#session-summary a[href*="approvals.html"]'), 'approvals');
  const approvalRow = `#approval-list [data-approval-id="${approval.id}"]`;
  await until(() => evaluate(`document.activeElement.dataset.approvalId === ${JSON.stringify(approval.id)}`), 'focused approval');
  await click(`${approvalRow} [data-decision="approved"]`);
  await until(() => text('#approval-audit').then((value) => value.includes('已批准')), 'REST approval audit');
  assert.equal(await readFile(note, 'utf8'), 'approved content');
  const resumed = await json(`/api/runs/${approval.run_id}`);
  assert.equal(resumed.result.response, 'Original turn resumed');
  assert.equal(resumed.run.resumable, false);
  await look(scoped('sessions'), 'sessions');
  assert.equal(await summary('恢复状态'), '没有可恢复的轮次');
  assert.equal(await summary('已报告 Tokens'), '13');
  await assertContext(locked, 'review');

  await look(`${await href('#session-checkpoint-link')}&checkpoint=${encodeURIComponent(pointId)}`, 'checkpoints');
  await until(() => evaluate(`!${query('#rollback-review')}.disabled`), 'rollback plan ready');
  assert.match(await text('#rollback-preview'), /note[.]txt/);
  await click('#rollback-review');
  await click('#dialog-actions .primary');
  await until(() => text('#rollback-result').then((value) => value.includes('回滚成功')), 'rollback result');
  assert.equal(await readFile(note, 'utf8'), 'before approval');
  const operationHref = await href('#rollback-result a[href*="tasks.html"]');
  const auditHref = await href('#rollback-result a[href*="audit.html"]');
  const rollbackId = new URL(auditHref, first.origin).searchParams.get('rollback');
  await look(operationHref, 'tasks');
  await until(() => evaluate(`document.activeElement.dataset.operationId === ${JSON.stringify(rollbackId)}`), 'focused rollback operation');
  assert.equal(await href(`#operation-list [data-operation-id="${rollbackId}"] a[href*="audit.html"]`), auditHref);
  await look(auditHref, 'audit');
  assert.match(await text('#audit-list'), /检查点回滚/);
  assert.ok((await text('#audit-list')).includes(rollbackId));
  assert.equal(new URL(await href('#audit-list a'), first.origin).searchParams.get('checkpoint'), pointId);

  await look(scoped('approvals'), 'approvals');
  assert.equal(await evaluate(`document.querySelectorAll('${approvalRow}').length`), 0);
  await look(scoped('checkpoints'), 'checkpoints');
  assert.equal(await evaluate(`document.querySelectorAll('[data-checkpoint-id="${pointId}"]').length`), 0);
  await look(scoped('tools'), 'tools');
  await click(tool('write_file'));
  await click(tool('delegate_task'));
  await look(scoped('index'), 'chat');
  assert.match(await text('#chat-stream'), /Original turn resumed/);
  await send('Delegate a workspace review');
  await until(() => text('#operation-stream').then((value) => value.includes('Offline subagent review complete.')), 'SSE subagent summary');
  await until(() => evaluate(`!${query('#send')}.disabled`), 'delegation settled');
  await look(scoped('subagents'), 'subagents');
  assert.equal(await evaluate(`${query('#subagent-list [data-subagent-run-id]')}?.dataset.status`), 'success');
  assert.match(await text('#subagent-results'), /Offline subagent review complete/);
  const delegated = await json(detailPath);
  assert.equal(delegated.turns.length, 3, 'continuation does not create a new turn');
  assert.equal(delegated.project_context.turn_id, delegated.turns.at(-1).id);
  assert.deepEqual(delegated.project_context.selected_skills, []);
  await look(scoped('sessions'), 'sessions');
  await assertContext(delegated.project_context, '未选择技能');

  const emptyContext = { agents_md_version: null, prefix_hash: null, turn_id: null, selected_skills: null };
  assert.deepEqual((await json(`/api/sessions/${emptyId}`)).project_context, emptyContext);
  await look(`/html/sessions.html?session=${emptyId}`, 'sessions');
  await assertContext(emptyContext, '无记录');
  assert.deepEqual(exceptions, []);
  await second.stop();
});

test('browser: an explicit shared database survives a restart while a new run stays isolated', {
  // One cold Chrome launch plus three server boots; the default database is
  // never touched, so re-running the acceptance suite starts clean every time.
  timeout: 300_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  // Only this case opts into a shared database, and it owns the directory:
  // restarting a process against the same file is the point of the check.
  const shared = await mkdtemp(join(tmpdir(), 'toy-harness-restart-db-'));
  const database = join(shared, 'state.db');
  t.after(() => rm(shared, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 }));
  const first = await offlineServer(t, { database });
  assert.deepEqual(await sessionIds(first.origin), []);
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const ready = (page) => until(() => evaluate(`document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]') !== null`), page);
  const navigate = async (base, path, page) => {
    await run('Page.navigate', { url: `${base}${path}` });
    await ready(page);
  };

  await navigate(first.origin, '/html/index.html?mode=web#new-session', 'chat');
  await evaluate('document.querySelector("#message").value = "restart history prompt"; ' +
    'document.querySelector("#composer").requestSubmit()');
  await until(() => text('#chat-stream').then((value) => value.includes('Offline demonstration finished')),
    'first run answer');
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'first run settled');
  const sessionId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  assert.ok(sessionId);
  assert.deepEqual(await sessionIds(first.origin), [sessionId]);
  await first.stop();

  // Same file, same launch root and same origin, new process: the committed
  // session and its message are read back (the browser keeps its per-origin
  // history, exactly like a real service restart).
  const second = await offlineServer(t, { database, workspace: first.workspace,
    port: first.port });
  assert.deepEqual(await sessionIds(second.origin), [sessionId]);
  // The tab still has its old local transcript; clearing it proves the restored
  // conversation comes from SQLite, not from browser storage.
  await evaluate('sessionStorage.clear()');
  try {
    await navigate(second.origin, '/html/index.html?mode=web', 'chat');
  } catch (error) {
    const reason = await evaluate('document.querySelector("#error")?.textContent ?? ""')
      .catch(() => '');
    throw new Error(`${error.message} :: ${reason}`);
  }
  await until(() => evaluate('document.querySelectorAll("#session-history a[data-session-source=server]").length === 1'),
    'restarted server session is listed');
  await until(() => text('#chat-stream').then((value) => value.includes('Offline demonstration finished')),
    'restarted history is readable');
  assert.match(await text('#chat-stream'), /restart history prompt/);
  assert.equal(await evaluate('sessionStorage.getItem("toy-harness.web.sessions.v3")'), null,
    'reading server history does not write a tab transcript');
  assert.equal(await evaluate('document.querySelector("#session-history a[aria-current=page]")?.dataset.sessionId'),
    sessionId, 'the newest server session is opened without a tab-local record');

  // A run that did not share that file never sees the restarted history.
  const third = await offlineServer(t);
  assert.notEqual(third.database, database);
  assert.deepEqual(await sessionIds(third.origin), []);

  // Stop every server before the hooks remove their temporary directories.
  await second.stop();
  await third.stop();
  assert.deepEqual(exceptions, []);
});

test('browser: refresh restores the latest round and queue deep links target operations and approvals', {
  timeout: 300_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const { origin } = await offlineServer(t);
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const ready = (page) => until(() => evaluate(`document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]') !== null`), page);
  const navigate = async (path, page) => { await run('Page.navigate', { url: `${origin}${path}` }); await ready(page); };
  const settled = () => until(() => evaluate('!document.querySelector("#send").disabled'), 'run settled');
  const send = async (prompt) => {
    await evaluate(`document.querySelector('#message').value = ${JSON.stringify(prompt)};
      document.querySelector('#composer').requestSubmit()`);
    await settled();
  };

  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await send('first ordinary round');
  await until(() => text('#chat-stream').then((value) => value.includes('Offline demonstration finished')), 'first round answer');
  const sessionId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  assert.ok(sessionId);
  const firstTurnId = await evaluate(`JSON.parse(sessionStorage.getItem('toy-harness.web.sessions.v3'))
    .web.find((session) => session.id === ${JSON.stringify(sessionId)}).turns[0].id`);
  const firstCallIds = await evaluate(`(() => {
    const turn = JSON.parse(sessionStorage.getItem('toy-harness.web.sessions.v3'))
      .web.find((session) => session.id === ${JSON.stringify(sessionId)}).turns[0];
    return [...new Set(turn.events.map((event) => event.call_id).filter(Boolean))];
  })()`);
  assert.ok(firstTurnId && firstCallIds.length, 'the first round persisted its turn and call ids');

  // Enable the approval-gated tool only after the ordinary round.
  await navigate('/html/tools.html?mode=web', 'tools');
  await until(() => evaluate('document.querySelector(\'input[aria-label="write_file 工具开关"]\') !== null'), 'write toggle');
  await evaluate('document.querySelector(\'input[aria-label="write_file 工具开关"]\').click()');
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'chat');
  await until(() => text('#operation-stream').then((value) => value.includes('list_files')), 'first round operations restored');
  assert.match(await text('#chat-stream'), /first ordinary round/);
  assert.equal(await evaluate('document.querySelector("#chat-stream [data-turn-history]") === null'), true, 'one round has no history region yet');
  // The live round is never duplicated in the archived operation block.
  assert.equal(await evaluate('document.querySelectorAll("#operation-history [data-operation-id]").length'), 0,
    'the only round is live, not archived');
  assert.match(await text('#operation-history'), /还没有历史操作/);

  await send('second approval round');
  await until(() => text('#chat-stream').then((value) => value.includes('等待审批')), 'second waiting round');
  const chatLayout = await evaluate(`({
    current: document.querySelectorAll('#chat-stream [data-turn-region="current"][data-turn-id]').length,
    history: document.querySelectorAll('#chat-stream [data-turn-history] [data-turn-id]').length,
    turns: new Set([...document.querySelectorAll('#chat-stream [data-turn-id]')].map((node) => node.dataset.turnId)).size,
  })`);
  assert.equal(chatLayout.turns, 2);
  assert.deepEqual(await evaluate(`[...document.querySelectorAll('#chat-stream .message')].map(node => node.dataset.turnRegion)`),
    ['history', 'history', 'current', 'current']);
  assert.equal(await evaluate("document.querySelectorAll('#chat-stream .turn-label').length"), 0);
  assert.equal(chatLayout.history, 2, 'previous round has a prompt and an answer in its history region');
  assert.equal(chatLayout.current, 2, 'the waiting round keeps its prompt and status answer in the current region');

  // The right card archives the previous round under the live one: its links
  // carry the first round's session, turn and call ids only.
  const archived = await evaluate(`[...document.querySelectorAll('#operation-history [data-operation-id]')]
    .map((node) => ({ operation: node.dataset.operationId, session: node.dataset.sessionId,
      turn: node.dataset.turnId, approval: node.dataset.approvalId,
      queue: node.dataset.queue, href: node.getAttribute('href') }))`);
  assert.ok(archived.length > 0, 'the previous round is archived under the current round');
  assert.equal(archived.every(({ session, turn }) => session === sessionId && turn === firstTurnId), true,
    'archived links only carry the previous round of this session');
  assert.equal(archived.every(({ approval }) => approval === ''), true,
    'the ordinary round archives no approval ids');
  const firstOperation = archived.find(({ operation, queue }) => queue === 'operation' && firstCallIds.includes(operation));
  assert.ok(firstOperation, 'a tool call from the first round keeps its own link');
  assert.match(firstOperation.href, /tasks\.html/);
  assert.match(firstOperation.href, new RegExp(`turn=${encodeURIComponent(firstTurnId)}`));
  assert.match(firstOperation.href, new RegExp(`session=${encodeURIComponent(sessionId)}`));

  // A refresh rebuilds the latest round (including its pending approval) while
  // keeping the previous round under the independent history region.
  await run('Page.reload');
  await ready('chat');
  await until(() => text('#operation-stream').then((value) => value.includes('write_file')), 'restored pending approval operation');
  assert.match(await text('#chat-stream'), /second approval round/);
  assert.match(await text('#chat-stream'), /first ordinary round/);
  assert.equal(await evaluate('document.querySelectorAll("#chat-stream [data-turn-history] [data-turn-id]").length'), 2);
  // The live round's own link is the approval-queue entry for the real server
  // approval; the ordinary queue must not expose a second copy of this call.
  await until(() => evaluate(`document.querySelector('#operation-stream a.operation-link[href*="approvals.html"]') !== null`),
    'live pending approval link');
  const pending = await evaluate(`(() => {
    const link = document.querySelector('#operation-stream a.operation-link[href*="approvals.html"]');
    const row = link?.closest('[data-operation-id]');
    return row && { id: row.dataset.operationId, approval: row.dataset.approvalId,
      href: link.getAttribute('href') };
  })()`);
  assert.ok(pending?.approval, 'the live round carries the real approval id');
  assert.match(pending.href, /approvals\.html/);
  assert.match(pending.href, new RegExp(`approval=${encodeURIComponent(pending.approval)}`));
  assert.deepEqual(await evaluate(`[...document.querySelectorAll('#operation-history [data-operation-id]')]
    .map((node) => [node.dataset.turnId, node.dataset.operationId])`),
  archived.map(({ turn, operation }) => [turn, operation]), 'refresh rebuilds the same archived history section');
  const turnIds = await evaluate(`JSON.parse(sessionStorage.getItem('toy-harness.web.sessions.v3'))
    .web.find((session) => session.id === ${JSON.stringify(sessionId)}).turns.map((turn) => turn.id)`);
  assert.equal(turnIds.length, 2);
  // The ordinary queue keeps both rounds but never repeats a call that carries
  // a real approval id; those calls route to the approval queue instead.
  await navigate(`/html/tasks.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'tasks');
  await until(() => evaluate('document.querySelectorAll("#operation-list [data-operation-id]").length > 0'), 'operation rows');
  assert.equal(await evaluate(`[...document.querySelectorAll('#operation-list [data-operation-id]')]
    .every((row) => row.dataset.sessionId === ${JSON.stringify(sessionId)})`), true);
  assert.deepEqual(await evaluate(`[...new Set([...document.querySelectorAll('#operation-list [data-operation-id]')]
    .map((row) => row.dataset.turnId))].sort()`), turnIds.slice().sort(),
  'each row belongs to exactly one persisted turn and both turns are represented');
  assert.equal(await evaluate(`[...document.querySelectorAll('#operation-list [data-operation-id]')]
    .filter((row) => row.dataset.approvalId !== '').length`), 0,
  'approval calls are not repeated in the ordinary queue');
  assert.equal(await evaluate(`[...document.querySelectorAll('#operation-list [data-operation-id]')]
    .filter((row) => row.dataset.requiresApproval !== 'false').length`), 0,
  'every ordinary row is a plain operation');

  assert.deepEqual(await evaluate(`[...document.querySelectorAll('#operation-list .queue-heading h3')]
    .map(node => node.textContent).sort()`), ['first ordinary round', 'second approval round']);
  assert.ok(await evaluate(`[...document.querySelectorAll('#operation-list .queue-group')].every(group =>
    new Set([...group.querySelectorAll('article')].map(item => item.dataset.turnId)).size === 1)`));
  const ordinary = await evaluate(`(() => {
    const row = [...document.querySelectorAll('#operation-list [data-operation-id]')]
      .find((item) => item.dataset.requiresApproval === 'false');
    return row && { id: row.dataset.operationId, href: row.querySelector('a.operation-link')?.getAttribute('href') ?? '' };
  })()`);
  assert.ok(ordinary?.id, 'ordinary operation row');
  assert.match(ordinary.href, /tasks\.html/);
  // Keyword search is exclusive: the old substring bug kept every row.
  await evaluate('document.querySelector("#operation-search").value = "will never match"; ' +
    'document.querySelector("#operation-search").dispatchEvent(new Event("input"))');
  await until(() => evaluate('document.querySelectorAll("#operation-list [data-operation-id]").length === 0'),
    'non-matching keyword hides every row');
  // A round-unique keyword narrows the queue to that round only.  The turn id is
  // used instead of the first prompt because that prompt is now the session's
  // automatic title and the queue search also matches session titles.
  await evaluate('document.querySelector("#operation-search").value = ' + JSON.stringify(firstTurnId) + '; ' +
    'document.querySelector("#operation-search").dispatchEvent(new Event("input"))');
  await until(() => evaluate('document.querySelectorAll("#operation-list [data-operation-id]").length > 0'),
    'matching keyword restores rows');
  assert.equal(await evaluate(`[...document.querySelectorAll('#operation-list [data-operation-id]')]
    .every((row) => row.dataset.turnId === ${JSON.stringify(firstTurnId)})`), true,
  'a round-unique keyword keeps only the matching round');
  // Leave the stale keyword behind; the deep link must reset it before focusing.
  await navigate(ordinary.href.replace(/^.*\/html\//, '/html/'), 'tasks');
  await until(() => evaluate(`document.activeElement?.dataset.operationId === ${JSON.stringify(ordinary.id)}`), 'ordinary operation focused');
  assert.equal(await evaluate('document.querySelector("#operation-search").value'), '');
  assert.equal(await evaluate("document.querySelector('[data-focused=true]')?.dataset.operationId"), ordinary.id);
  assert.match(await text('#operation-notice'), new RegExp(ordinary.id));

  // A link archived by the chat page focuses exactly that round and operation,
  // not the newest round's first row.
  await navigate(firstOperation.href.replace(/^.*\/html\//, '/html/'), 'tasks');
  await until(() => evaluate(`document.activeElement?.dataset.operationId === ${JSON.stringify(firstOperation.operation)}`),
    'archived operation focused');
  assert.equal(await evaluate('document.querySelector("[data-focused=true]")?.dataset.turnId'), firstTurnId);
  assert.equal(await evaluate("new URLSearchParams(location.search).get('session')"), sessionId);
  assert.equal(await evaluate("new URLSearchParams(location.search).get('turn')"), firstTurnId);
  assert.match(await text('#operation-notice'), new RegExp(firstTurnId.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));

  // The live round's approval link lands on the exact server approval and
  // focuses it; the ordinary queue never offers this call at all.
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'chat');
  await until(() => evaluate(`document.querySelector('#operation-stream a.operation-link[href*="approvals.html"]') !== null`),
    'live approval link');
  const liveLink = await evaluate(`(() => {
    const link = document.querySelector('#operation-stream a.operation-link[href*="approvals.html"]');
    const row = link.closest('[data-operation-id]');
    return { id: row.dataset.operationId, approval: row.dataset.approvalId, href: link.getAttribute('href') };
  })()`);
  assert.equal(liveLink.id, pending.id);
  assert.equal(liveLink.approval, pending.approval);
  assert.match(liveLink.href, /approvals\.html/);
  // Click the card padding, away from the title, to exercise the full hit area.
  const point = await evaluate(`(() => {
    const row = document.querySelector('#operation-stream a.operation-link[href*="approvals.html"]').closest('article');
    row.scrollIntoView({ block: 'center' });
    const r = row.getBoundingClientRect();
    return { x: r.right - 8, y: r.top + r.height / 2 };
  })()`);
  for (const type of ['mousePressed', 'mouseReleased']) {
    await run('Input.dispatchMouseEvent', { type, ...point, button: 'left', clickCount: 1 });
  }
  await ready('approvals');
  await until(() => evaluate(`document.activeElement?.dataset.approvalId === ${JSON.stringify(pending.approval)}`), 'approval focused');
  assert.match(await evaluate('location.search'), new RegExp(`approval=${encodeURIComponent(pending.approval)}`));
  assert.equal(await evaluate('document.querySelector("#approval-filter").value'), '');
  assert.equal(await evaluate('document.querySelectorAll("#approval-list [data-approval-id]").length'), 1);
  assert.equal(await text('#approval-notice').then((value) => value.includes(pending.approval)), true);
  assert.equal(await text('#approval-list .queue-heading h3'), 'second approval round');
  // Approving continues the original run and writes the result back into the
  // same persisted turn, preserving the session and turn boundary.
  await evaluate('document.querySelector(\'#approval-list [data-decision="approved"]\').click()');
  await until(() => evaluate('document.querySelector(\'#approval-list [data-status="approved"]\') !== null'), 'approved row');
  await until(() => evaluate(`JSON.parse(sessionStorage.getItem('toy-harness.web.sessions.v3'))
    .web.find((session) => session.id === ${JSON.stringify(sessionId)}).turns.length === 2`), 'two persisted turns');
  const resumed = await evaluate(`JSON.parse(sessionStorage.getItem('toy-harness.web.sessions.v3'))
    .web.find((session) => session.id === ${JSON.stringify(sessionId)}).turns[1]`);
  assert.equal(resumed.id, turnIds[1]);
  assert.equal(resumed.status, 'completed');
  assert.match(resumed.response, /Offline demonstration finished/);
  assert.equal(resumed.run_id, await evaluate('document.querySelector("#approval-list [data-approval-id]").dataset.runId'));

  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'chat');
  assert.match(await text('#chat-stream'), /second approval round/);
  assert.match(await text('#chat-stream'), /Offline demonstration finished/);
  assert.equal(await evaluate('document.querySelectorAll("#chat-stream [data-turn-history] [data-turn-id]").length'), 2);

  // With the writer disabled again, a third round archives the approved round;
  // its archived link must focus the same approval in the approval queue instead
  // of falling back to the ordinary operation queue.
  await navigate('/html/tools.html?mode=web', 'tools');
  await until(() => evaluate('document.querySelector(\'input[aria-label="write_file 工具开关"]\') !== null'), 'write toggle before disable');
  await evaluate('document.querySelector(\'input[aria-label="write_file 工具开关"]\').click()');
  assert.equal(await evaluate(`JSON.parse(localStorage.getItem('toy-harness.web.tools.v1')).includes('write_file')`), false);
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'chat');
  await send('third ordinary round');
  await until(() => text('#operation-history').then((value) => value.includes('write_file')), 'approved round archived');
  const approvalArchive = await evaluate(`(() => {
    const link = [...document.querySelectorAll('#operation-history [data-operation-id]')]
      .find((node) => node.dataset.approvalId === ${JSON.stringify(pending.approval)});
    return link && { operation: link.dataset.operationId, turn: link.dataset.turnId,
      queue: link.dataset.queue, href: link.getAttribute('href') };
  })()`);
  assert.ok(approvalArchive, 'the decided approval keeps its real approval id in the history area');
  assert.equal(approvalArchive.turn, turnIds[1]);
  assert.equal(approvalArchive.queue, 'approval');
  assert.match(approvalArchive.href, /approvals\.html/);
  assert.match(approvalArchive.href, new RegExp(`approval=${encodeURIComponent(pending.approval)}`));
  assert.deepEqual(await evaluate(`[...new Set([...document.querySelectorAll('#operation-history [data-turn-id]')]
    .map((node) => node.dataset.turnId))].sort()`), turnIds.slice().sort(),
  'both archived rounds stay separate and the live round is not archived');
  await navigate(approvalArchive.href.replace(/^.*\/html\//, '/html/'), 'approvals');
  await until(() => evaluate(`document.activeElement?.dataset.approvalId === ${JSON.stringify(pending.approval)}`),
    'archived approval focused');
  assert.equal(await evaluate('document.querySelectorAll("#approval-list [data-approval-id]").length'), 1);
  assert.equal(await text('#approval-notice').then((value) => value.includes(pending.approval)), true);

  // The offline demo reuses the same call id in every round; each round must
  // keep its own queue row instead of the newest overwriting the older ones.
  const allTurnIds = await evaluate(`JSON.parse(sessionStorage.getItem('toy-harness.web.sessions.v3'))
    .web.find((session) => session.id === ${JSON.stringify(sessionId)}).turns.map((turn) => turn.id)`);
  assert.equal(allTurnIds.length, 3);
  await navigate(`/html/tasks.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'tasks');
  await until(() => evaluate('document.querySelectorAll("#operation-list [data-operation-id]").length > 0'), 'three-round rows');
  assert.deepEqual((await evaluate(`[...document.querySelectorAll('#operation-list [data-operation-id="offline-list"]')]
    .map((row) => row.dataset.turnId)`)).sort(), allTurnIds.slice().sort(),
  'a reused call id keeps one queue row per round');

  // A second session keeps its queue rows separate from the first session.
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await send('second session ordinary round');
  const otherSessionId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  assert.ok(otherSessionId && otherSessionId !== sessionId);
  // The other session starts its own archive: the first session's two rounds
  // must not leak into it.
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(otherSessionId)}`, 'chat');
  assert.equal(await evaluate('document.querySelectorAll("#operation-history [data-operation-id]").length'), 0,
    'the second session has no archived operations from the first session');
  assert.match(await text('#operation-history'), /还没有历史操作/);
  assert.match(await text('#operation-stream'), /Offline demonstration finished|list_files/);
  await navigate(`/html/tasks.html?mode=web&session=${encodeURIComponent(otherSessionId)}`, 'tasks');
  await until(() => evaluate('document.querySelectorAll("#operation-list [data-operation-id]").length > 0'), 'second session rows');
  assert.equal(await evaluate('document.querySelector("#session-select")'), null);
  assert.equal(await evaluate('document.querySelector("#operation-scope").value'), 'all');
  assert.ok(await evaluate(`[...document.querySelectorAll('#operation-list [data-operation-id]')]
    .some(row => row.dataset.sessionId === ${JSON.stringify(sessionId)})`));
  await evaluate('document.querySelector("#operation-scope").value = "current"; ' +
    'document.querySelector("#operation-scope").dispatchEvent(new Event("change"))');
  assert.equal(await evaluate(`[...document.querySelectorAll('#operation-list [data-operation-id]')]
    .every((row) => row.dataset.sessionId === ${JSON.stringify(otherSessionId)})`), true);
  assert.equal(await evaluate(`[...document.querySelectorAll('#operation-list [data-operation-id]')]
    .some((row) => row.dataset.sessionId === ${JSON.stringify(sessionId)})`), false);

  // A link that names a turn but an operation the turn no longer contains is
  // stale: it must not focus another row of that turn and pass as a match.
  await navigate(`/html/tasks.html?mode=web&session=${encodeURIComponent(sessionId)}` +
    `&turn=${encodeURIComponent(allTurnIds[0])}&operation=missing-call`, 'tasks');
  assert.match(await text('#operation-notice'), /找不到该历史操作/);
  assert.equal(await evaluate('document.querySelector("[data-focused=true]") === null'), true,
    'a stale operation link never focuses another row of the same turn');
  assert.equal(await evaluate('document.activeElement?.dataset.operationId ?? null'), null);

  // Stale queue links from another tab/process show an explicit notice instead
  // of failing the page or silently showing unrelated data.
  await navigate('/html/approvals.html?mode=web&session=stale-session&operation=missing-operation&approval=missing-approval', 'approvals');
  assert.match(await text('#approval-notice'), /找不到该审批记录/);
  await navigate('/html/tasks.html?mode=web&session=stale-session&operation=missing-operation', 'tasks');
  assert.match(await text('#operation-notice'), /找不到该历史操作/);
  assert.deepEqual(exceptions, []);
});

test('browser: shared rounded selects keep labels, change events, keyboard, disabled state and narrow-screen popups', {
  timeout: 240_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const { origin } = await offlineServer(t);
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const ready = (page) => until(() => evaluate(`document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]') !== null`), page);
  const navigate = async (path, page) => { await run('Page.navigate', { url: `${origin}${path}` }); await ready(page); };
  const pressKey = async (key, code, windowsVirtualKeyCode) => {
    for (const type of ['rawKeyDown', 'keyUp']) {
      await run('Input.dispatchKeyEvent', { type, key, code, windowsVirtualKeyCode });
    }
  };
  // A real text-bearing key event is what makes Chrome's native select perform
  // typeahead; rawKeyDown alone never exercises that default action.
  const typeKey = async (text, windowsVirtualKeyCode) => {
    const code = `Key${text.toUpperCase()}`;
    await run('Input.dispatchKeyEvent', { type: 'keyDown', key: text, code, windowsVirtualKeyCode, text });
    await run('Input.dispatchKeyEvent', { type: 'keyUp', key: text, code, windowsVirtualKeyCode });
  };

  const center = (selector) => evaluate(`(() => {
    const node = document.querySelector(${JSON.stringify(selector)});
    if (!node) return null;
    node.scrollIntoView?.({ block: 'center', inline: 'nearest' });
    const rect = node.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  })()`);
  const clickPoint = async ({ x, y }) => {
    await run('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y, button: 'none', buttons: 0 });
    await run('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button: 'left', buttons: 1, clickCount: 1 });
    await run('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button: 'left', buttons: 0, clickCount: 1 });
  };
  const click = async (selector) => {
    const point = await center(selector);
    assert.ok(point, `clickable ${selector}`);
    await clickPoint(point);
  };
  const expanded = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.getAttribute('aria-expanded') === 'true'`);
  const menuState = (selector) => evaluate(`(() => {
    const select = document.querySelector(${JSON.stringify(selector)});
    const menu = select && document.getElementById(select.getAttribute('aria-controls'));
    if (!menu) return null;
    const rect = menu.getBoundingClientRect();
    return { hidden: menu.hidden, radius: getComputedStyle(menu).borderRadius,
      optionRadius: menu.querySelector('[role="option"]') && getComputedStyle(menu.querySelector('[role="option"]')).borderRadius,
      name: menu.getAttribute('aria-label'), options: menu.querySelectorAll('[role="option"]').length,
      selected: [...menu.querySelectorAll('[aria-selected="true"]')].map((node) => node.textContent.trim()),
      rect: { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom },
      viewport: { width: innerWidth, height: innerHeight } };
  })()`);
  const openMenu = async (selector) => {
    await click(selector);
    await until(() => expanded(selector), `${selector} opens shared listbox`);
    return menuState(selector);
  };
  const clickOption = async (selector, label) => {
    const point = await evaluate(`(() => {
      const select = document.querySelector(${JSON.stringify(selector)});
      const menu = document.getElementById(select.getAttribute('aria-controls'));
      const node = [...menu.querySelectorAll('[role="option"]')]
        .find((item) => item.textContent.trim() === ${JSON.stringify(label)});
      if (!node) return null;
      const rect = node.getBoundingClientRect();
      return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
    })()`);
    assert.ok(point, `${selector} option ${label}`);
    await clickPoint(point);
  };

  // Settings mounts one of its selects dynamically, so this page also proves
  // the shared enhancement reaches controls created after initial parsing.
  await navigate('/html/settings.html?mode=web', 'settings');
  await until(() => evaluate('document.querySelector(\'[name="model"]\').options.length > 0'), 'model options');
  const rounded = await evaluate(`[...document.querySelectorAll('select')].map((select) => ({
    enhanced: select.dataset.selectEnhanced === 'true',
    wrapped: select.parentElement?.classList.contains('select-control'),
    radius: getComputedStyle(select).borderRadius,
    menu: select.getAttribute('aria-controls'),
    disabled: select.disabled,
  }))`);
  assert.ok(rounded.length >= 3, JSON.stringify(rounded));
  assert.ok(rounded.every((row) => row.enhanced && row.wrapped && row.radius === '10px' && row.menu),
    JSON.stringify(rounded));

  const providerMenu = await openMenu('[name="provider"]');
  assert.equal(providerMenu.hidden, false);
  assert.equal(providerMenu.radius, '16px');
  assert.equal(providerMenu.optionRadius, '8px');
  assert.equal(providerMenu.name, '提供商');
  assert.deepEqual(providerMenu.selected, ['OpenAI-compatible']);
  await clickOption('[name="provider"]', '自定义兼容网关');
  assert.equal(await evaluate('document.querySelector(\'[name="provider"]\').value'), 'custom-gateway');
  assert.equal(await expanded('[name="provider"]'), false);
  assert.equal(await evaluate('document.activeElement === document.querySelector(\'[name="provider"]\')'), true,
    'mouse commit keeps focus on the native select');

  // The provider list is built from server-reported availability, so read the
  // mounted order instead of assuming the legacy pair; keyboard navigation must
  // land on whatever really follows the gateway (wrapping at the end).
  const providerOrder = await evaluate(`[...document.querySelector('[name="provider"]').options]
    .filter((option) => !option.disabled).map((option) => option.value)`);
  const gatewayIndex = providerOrder.indexOf('custom-gateway');
  assert.ok(gatewayIndex >= 0 && providerOrder.length > 1, JSON.stringify(providerOrder));
  const nextProvider = providerOrder[(gatewayIndex + 1) % providerOrder.length];
  assert.notEqual(nextProvider, 'custom-gateway', JSON.stringify(providerOrder));

  // Closed ArrowDown opens the shared listbox; ArrowDown/Enter commits like the
  // platform select and keeps the control focused.
  await evaluate('document.querySelector(\'[name="provider"]\').focus()');
  await pressKey('ArrowDown', 'ArrowDown', 40);
  await until(() => expanded('[name="provider"]'), 'ArrowDown opens provider listbox');
  await pressKey('ArrowDown', 'ArrowDown', 40);
  await pressKey('Enter', 'Enter', 13);
  assert.equal(await evaluate('document.querySelector(\'[name="provider"]\').value'), nextProvider);
  assert.equal(await expanded('[name="provider"]'), false);
  assert.equal(await evaluate('document.activeElement === document.querySelector(\'[name="provider"]\')'), true,
    'keyboard commit keeps focus on the native select');

  // Escape closes without changing the value, and the listbox mirrors the
  // dynamically loaded model options (including the hand-typed sentinel).
  await evaluate('document.querySelector(\'[name="model"]\').focus()');
  const modelValue = await evaluate('document.querySelector(\'[name="model"]\').value');
  await pressKey('ArrowDown', 'ArrowDown', 40);
  await until(() => expanded('[name="model"]'), 'model listbox');
  await pressKey('Escape', 'Escape', 27);
  assert.equal(await expanded('[name="model"]'), false);
  assert.equal(await evaluate('document.querySelector(\'[name="model"]\').value'), modelValue);
  assert.equal(await evaluate('document.activeElement === document.querySelector(\'[name="model"]\')'), true,
    'Escape keeps focus on the native select');
  const modelOptions = await evaluate('document.querySelector(\'[name="model"]\').options.length');
  const modelMenu = await openMenu('[name="model"]');
  assert.equal(modelMenu.options, modelOptions, 'listbox mirrors dynamic options');
  await clickOption('[name="model"]', '手填模型');
  assert.equal(await evaluate('document.querySelector(\'[name="model"]\').value'), '__custom__');
  assert.equal(await evaluate('document.querySelector(\'[name="custom_model"]\').hidden'), false,
    'the select change event still drives the form');

  // No browser session history in this tab, so the session filter is
  // really disabled: neither pointer nor keyboard may open or change it.
  await navigate('/html/approvals.html?mode=web', 'approvals');
  assert.equal(await evaluate('document.querySelector("#approval-scope").disabled'), true);
  const disabledValue = await evaluate('document.querySelector("#approval-scope").value');
  await click('#approval-scope');
  assert.equal(await expanded('#approval-scope'), false);
  assert.equal(await evaluate('document.querySelector("#approval-scope").value'), disabledValue);
  await evaluate('document.querySelector("#approval-scope").focus()');
  await pressKey('ArrowDown', 'ArrowDown', 40);
  await pressKey('Enter', 'Enter', 13);
  assert.equal(await expanded('#approval-scope'), false);
  assert.equal(await evaluate('document.querySelector("#approval-scope").value'), disabledValue);

  // The shared menu owns letter typeahead: a real text key must not commit the
  // native select, so Escape can cancel, while Enter commits exactly once.
  await evaluate(`(() => {
    const select = document.createElement('select');
    select.id = 'rounded-dynamic';
    select.setAttribute('aria-label', 'Dynamic providers');
    const group = document.createElement('optgroup');
    group.label = 'Locked';
    group.disabled = true;
    group.append(new Option('Disabled child', 'disabled'));
    const gamma = new Option('Gamma', 'gamma');
    gamma.disabled = true;
    select.append(new Option('Alpha', 'alpha', true, true), group, new Option('Beta', 'beta'), gamma);
    window.__roundedChanges = 0;
    select.addEventListener('change', () => { window.__roundedChanges += 1; });
    document.body.append(select);
    return true;
  })()`);
  await until(() => evaluate('document.querySelector("#rounded-dynamic")?.dataset.selectEnhanced === "true"'),
    'dynamically mounted select is enhanced');
  const dynamicValue = () => evaluate('document.querySelector("#rounded-dynamic").value');
  const dynamicChanges = () => evaluate('window.__roundedChanges');
  await evaluate('document.querySelector("#rounded-dynamic").focus()');
  await typeKey('b', 66);
  await until(() => expanded('#rounded-dynamic'), 'letter opens the shared listbox');
  assert.equal(await evaluate('document.activeElement?.id'), 'rounded-dynamic');
  assert.equal(await dynamicValue(), 'alpha', 'typeahead highlights without committing');
  assert.equal(await dynamicChanges(), 0);
  await pressKey('Escape', 'Escape', 27);
  assert.equal(await expanded('#rounded-dynamic'), false);
  assert.equal(await dynamicValue(), 'alpha', 'Escape cancels letter typeahead');
  assert.equal(await dynamicChanges(), 0);

  // Closing the menu ends the typeahead session: an immediately reopened menu
  // must search the fresh letter on its own instead of joining it to the
  // canceled query, which would match nothing and leave the old value.
  await typeKey('b', 66);
  await until(() => expanded('#rounded-dynamic'), 'letter reopens the shared listbox');
  assert.equal(await evaluate(`(() => {
    const select = document.querySelector('#rounded-dynamic');
    const active = document.getElementById(select.getAttribute('aria-activedescendant'));
    return active?.textContent.trim() ?? null;
  })()`), 'Beta', 'a fresh letter after Escape highlights Beta');
  await pressKey('Enter', 'Enter', 13);
  assert.equal(await dynamicValue(), 'beta');
  assert.equal(await dynamicChanges(), 1, 'Enter commits typeahead exactly once');
  assert.equal(await expanded('#rounded-dynamic'), false);

  // A disabled <optgroup> marks its children unavailable for pointer and
  // keyboard alike, while a bare disabled <option> is skipped too.
  await evaluate('document.querySelector("#rounded-dynamic").value = "alpha"');
  await openMenu('#rounded-dynamic');
  const dynamicOptions = await evaluate(`(() => {
    const select = document.querySelector('#rounded-dynamic');
    const menu = document.getElementById(select.getAttribute('aria-controls'));
    return [...menu.querySelectorAll('[role="option"]')]
      .map((node) => [node.textContent.trim(), node.getAttribute('aria-disabled')]);
  })()`);
  assert.deepEqual(dynamicOptions, [
    ['Alpha', null], ['Disabled child', 'true'], ['Beta', null], ['Gamma', 'true'],
  ], JSON.stringify(dynamicOptions));
  await clickOption('#rounded-dynamic', 'Disabled child');
  assert.equal(await dynamicValue(), 'alpha', 'pointer cannot commit a disabled group child');
  assert.equal(await expanded('#rounded-dynamic'), true);
  assert.equal(await dynamicChanges(), 1);
  await pressKey('ArrowDown', 'ArrowDown', 40);
  assert.equal(await evaluate(`(() => {
    const select = document.querySelector('#rounded-dynamic');
    const active = document.getElementById(select.getAttribute('aria-activedescendant'));
    return active?.textContent.trim() ?? null;
  })()`), 'Beta', 'ArrowDown skips disabled group children and options');
  await pressKey('Enter', 'Enter', 13);
  assert.equal(await dynamicValue(), 'beta');
  assert.equal(await dynamicChanges(), 2);

  // Enabling the optgroup later makes its child selectable and still fires one
  // change event, because the menu re-renders from live option state.
  await evaluate(`(() => {
    const select = document.querySelector('#rounded-dynamic');
    select.querySelector('optgroup').disabled = false;
    return true;
  })()`);
  await openMenu('#rounded-dynamic');
  assert.equal(await evaluate(`(() => {
    const select = document.querySelector('#rounded-dynamic');
    const menu = document.getElementById(select.getAttribute('aria-controls'));
    return menu.querySelectorAll('[role="option"]')[1].getAttribute('aria-disabled');
  })()`), null, 'dynamically enabled group child is available');
  await clickOption('#rounded-dynamic', 'Disabled child');
  assert.equal(await dynamicValue(), 'disabled');
  assert.equal(await dynamicChanges(), 3, 'dynamic group selection fires exactly one change');
  assert.equal(await expanded('#rounded-dynamic'), false);

  // The approval filter (a real page filter with static options) selects by
  // pointer, updates the native value, and closes the popup.
  const approvalMenu = await openMenu('#approval-filter');
  assert.equal(approvalMenu.name, '审批状态');
  assert.equal(approvalMenu.options, 7);
  await clickOption('#approval-filter', '待决定');
  assert.equal(await evaluate('document.querySelector("#approval-filter").value'), 'pending');
  assert.equal(await expanded('#approval-filter'), false);

  // Outside click closes the popup without changing the value.
  await openMenu('#approval-filter');
  // Stay outside the popup even when the browser positions it above the field.
  await clickPoint({ x: 3, y: 3 });
  assert.equal(await expanded('#approval-filter'), false);
  assert.equal(await evaluate('document.querySelector("#approval-filter").value'), 'pending');

  // 320px: the page and an open popup both stay inside the viewport.
  await run('Emulation.setDeviceMetricsOverride', { width: 320, height: 820, deviceScaleFactor: 1, mobile: false });
  await navigate('/html/tasks.html?mode=web', 'tasks');
  const narrow = await evaluate(`({
    fits: document.documentElement.scrollWidth <= innerWidth,
    offenders: [...document.querySelectorAll('body *')].filter((node) => {
      const rect = node.getBoundingClientRect();
      return rect.width > 0 && rect.right > innerWidth + 0.5;
    }).slice(0, 5).map((node) => node.className || node.tagName),
  })`);
  assert.equal(narrow.fits, true, JSON.stringify(narrow));
  assert.deepEqual(narrow.offenders, []);
  const narrowMenu = await openMenu('#operation-status');
  assert.ok(narrowMenu.rect.left >= 0 && narrowMenu.rect.right <= narrowMenu.viewport.width + 0.5,
    JSON.stringify(narrowMenu));
  assert.ok(narrowMenu.rect.top >= 0 && narrowMenu.rect.bottom <= narrowMenu.viewport.height + 0.5,
    JSON.stringify(narrowMenu));
  assert.equal(await evaluate('document.documentElement.scrollWidth <= innerWidth'), true,
    'an open popup does not add horizontal overflow at 320px');
  await clickOption('#operation-status', '全部状态');
  assert.equal(await expanded('#operation-status'), false);

  // The queue session picker also fits long titles on narrow screens.
  await evaluate(`sessionStorage.setItem('toy-harness.web.sessions.v3', JSON.stringify({ web: [
    { id: 'web-rounded-narrow', title: 'Narrow viewport session with a long title',
      created_at: Date.now(), updated_at: Date.now(), turns: [] }] }))`);
  await run('Page.reload');
  await ready('tasks');
  const headerMenu = await openMenu('#operation-scope');
  assert.ok(headerMenu.rect.right - headerMenu.rect.left >= 183);
  assert.ok(headerMenu.rect.left >= 0 && headerMenu.rect.right <= headerMenu.viewport.width + 0.5,
    JSON.stringify(headerMenu));
  assert.ok(headerMenu.rect.top >= 0 && headerMenu.rect.bottom <= headerMenu.viewport.height + 0.5,
    JSON.stringify(headerMenu));
  await pressKey('Escape', 'Escape', 27);
  assert.equal(await expanded('#operation-scope'), false);
  await run('Emulation.clearDeviceMetricsOverride');

  assert.deepEqual(exceptions, []);
});

test('browser: composer attachments, model profiles, permissions and 320px toolbar', {
  timeout: 240_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const executable = browserExecutable();
  const { origin } = await offlineServer(t);
  const { tab, exceptions, requests, on } = await browser(t, executable);
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const { navigate } = webPageReadiness({ origin, run, exceptions, on });
  const settled = () => until(() => evaluate('!document.querySelector("#send").disabled'), 'run settled');
  const chipCount = () => evaluate('document.querySelectorAll("#attachment-list .attachment-chip").length');
  const streamBodies = () => requests.filter((request) => request.url.endsWith('/api/runs/stream') &&
    request.method === 'POST').map((request) => JSON.parse(request.postData ?? '{}'));
  const addFile = async (name, content, type = 'text/x-python') => {
    await evaluate(`(() => {
      const input = document.querySelector('#attachment-input');
      const data = new DataTransfer();
      data.items.add(new File([${JSON.stringify(content)}], ${JSON.stringify(name)}, { type: ${JSON.stringify(type)} }));
      input.files = data.files;
      input.dispatchEvent(new Event('change', { bubbles: true }));
      return input.files.length;
    })()`);
    await until(async () => (await chipCount()) > 0, `${name} chip`);
  };

  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await until(() => evaluate('document.querySelector("#model-select") && !document.querySelector("#model-select").disabled'), 'model select');

  const layout = await evaluate(`(() => {
    const composer = document.querySelector('#composer');
    const textarea = composer.querySelector('textarea');
    const toolbar = composer.querySelector('.composer-toolbar');
    return {
      below: Boolean(textarea.compareDocumentPosition(toolbar) & Node.DOCUMENT_POSITION_FOLLOWING),
      controls: [...toolbar.children].map((node) => node.id || node.tagName).filter(Boolean),
      model: Boolean(toolbar.querySelector('#model-select')),
      permission: Boolean(toolbar.querySelector('#permission-select')),
      permissions: [...document.querySelector('#permission-select').options].map((option) => option.value),
    };
  })()`);
  assert.equal(layout.below, true);
  assert.ok(layout.controls.includes('attach') && layout.controls.includes('send') &&
    layout.model && layout.permission, JSON.stringify(layout));
  assert.deepEqual(layout.permissions, ['read_only', 'workspace_write', 'full_access']);
  assert.match(await text('#permission-note'), /区外路径始终拒绝/);

  const enter = (options) => evaluate(`(() => {
    const input = document.querySelector('#message');
    const event = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, ...${JSON.stringify(options)} });
    input.dispatchEvent(event);
    return event.defaultPrevented;
  })()`);
  assert.equal(await enter({}), true);
  assert.equal(await enter({ shiftKey: true }), false);
  assert.equal(await enter({ isComposing: true }), false);
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'empty submit settles');

  await addFile('note.py', "print('from attachment')\n");
  assert.match(await text('#attachment-list'), /note\.py/);
  assert.match(await text('#attachment-list'), /待发送/);
  assert.match(await text('#attachment-list'), /\d+ B/);
  await evaluate('document.querySelector("#attachment-list .icon-button").click()');
  await until(async () => (await chipCount()) === 0, 'attachment removed');
  assert.equal(await evaluate('document.querySelector("#attachment-list").hidden'), true);

  await evaluate(`(() => {
    const input = document.querySelector('#attachment-input');
    const data = new DataTransfer();
    data.items.add(new File(['binary'], 'photo.png', { type: 'image/png' }));
    input.files = data.files;
    input.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  await until(() => text('#error').then((value) => value.includes('不支持该类型')), 'media rejection');
  assert.equal(await chipCount(), 0);

  // A picked file is read asynchronously.  Until that read lands, Enter and
  // requestSubmit must start no round: a round started now would freeze an
  // attachment snapshot without the file and then clear the chip the user just
  // saw.  The read is held open here, then released, and the same draft is
  // submitted with the original file content in the request body.
  await evaluate(`(() => {
    window.__nativeFileText = File.prototype.text;
    window.__pendingFileReads = [];
    File.prototype.text = function () {
      const file = this;
      return new Promise((resolve, reject) => {
        window.__pendingFileReads.push({
          name: file.name,
          release: () => Promise.resolve(window.__nativeFileText.call(file)).then(resolve, reject),
        });
      });
    };
    document.querySelector('#message').value = 'read race';
    const picker = document.querySelector('#attachment-input');
    const data = new DataTransfer();
    data.items.add(new File([${JSON.stringify("print('read race')\n")}], 'race.py', { type: 'text/x-python' }));
    picker.files = data.files;
    picker.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  await until(() => evaluate('window.__pendingFileReads.length === 1'), 'pending attachment read');
  assert.equal(await chipCount(), 0, 'a picked file is listed only after its text is read');
  assert.equal(await evaluate('document.querySelector("#send").disabled'), true,
    'send is disabled while the picked file is still being read');
  assert.equal(await evaluate('document.querySelector("#attach").disabled'), true,
    'adding more files is paused while the batch is read');
  assert.match(await text('#attachment-hint'), /正在读取附件/);
  assert.match(await text('#send'), /正在读取附件/);
  const beforeRace = streamBodies().length;
  assert.equal(await enter({}), true, 'Enter still routes through the composer');
  await evaluate('document.querySelector("#composer").requestSubmit()');
  await sleep(200);
  assert.equal(streamBodies().length, beforeRace, 'no round starts while a pick is read');
  assert.equal(await evaluate('document.querySelector("#message").value'), 'read race',
    'the blocked submit keeps the draft');
  assert.match(await text('#error'), /附件正在读取/);

  await evaluate('window.__pendingFileReads[0].release()');
  await until(async () => (await chipCount()) === 1, 'read attachment chip');
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'composer ready after read');
  assert.match(await text('#attachment-list'), /race\.py/);
  assert.match(await text('#attachment-list'), /待发送/);
  await evaluate('File.prototype.text = window.__nativeFileText');
  assert.equal(await evaluate('document.querySelector("#message").value'), 'read race',
    'the draft survived the blocked submit');

  await evaluate('document.querySelector("#composer").requestSubmit()');
  await until(() => text('#chat-stream').then((value) => value.includes('附件：race.py')), 'race attachment in turn');
  await until(() => text('#chat-stream').then((value) => value.includes('Offline demonstration finished')),
    'race attachment answer');
  await settled();
  assert.equal(await chipCount(), 0, 'a successful round consumes the read attachment');
  assert.equal(await evaluate('document.querySelector("#message").value'), '');
  const raceRound = streamBodies().filter((body) => body.prompt === 'read race');
  assert.equal(raceRound.length, 1, 'the held read produces exactly one explicit round');
  assert.deepEqual(raceRound[0].attachments,
    [{ name: 'race.py', media_type: 'text/x-python', content: "print('read race')\n" }]);

  await addFile('note.py', "print('from attachment')\n");

  // A valid failure terminal frame: intercept only this round's stream request
  // and fulfill it with the same SSE shape a failed Web run returns.  A failed
  // round stays visible while the draft and the explicit attachment snapshot
  // stay available for the next explicit submit.
  const failedFrame = {
    type: 'result',
    result: { run_id: 'failed-run', success: false, response: '', tokens: 1,
      tool_calls: 0, iterations: 1, error: 'run_failed' },
    events: [{ seq: 1, run_id: 'failed-run', kind: 'user_query' },
      { seq: 2, run_id: 'failed-run', kind: 'agent_end', success: false }],
    session_id: 'failed-session', run_status: 'failed', status: 'failed',
    model: { profile_id: 'default', label: '默认模型配置', model: 'fake-default-model' },
    permission: 'read_only',
    attachments: [{ name: 'note.py', media_type: 'text/x-python', size: 24 }],
  };
  const failureBody = Buffer.from(`data: ${JSON.stringify(failedFrame)}\n\n`).toString('base64');
  const stopFailing = on('Fetch.requestPaused', (params) => run('Fetch.fulfillRequest', {
    requestId: params.requestId, responseCode: 200,
    responseHeaders: [{ name: 'Content-Type', value: 'text/event-stream' }], body: failureBody,
  }));
  await run('Fetch.enable', { patterns: [{ urlPattern: '*/api/runs/stream*', requestStage: 'Request' }] });
  await evaluate(`document.querySelector('#message').value = 'keep the draft';
    document.querySelector('#composer').requestSubmit()`);
  await until(() => text('#chat-stream').then((value) => value.includes('Agent 未能完成本轮。')), 'failed turn');
  await settled();
  assert.equal(await evaluate('document.querySelector("#message").value'), 'keep the draft',
    'a failed round keeps the editable draft');
  assert.equal(await chipCount(), 1, 'a failed round keeps its attachment');
  assert.match(await text('#attachment-list'), /note\.py/);
  assert.match(await text('#attachment-list'), /待发送/);
  const failedRound = await evaluate(`(() => {
    const store = JSON.parse(sessionStorage.getItem('toy-harness.web.sessions.v3') ?? '{}');
    const turn = (store.web ?? []).flatMap((session) => session.turns ?? [])
      .find((item) => item.prompt === 'keep the draft') ?? null;
    return turn && { status: turn.status, events: turn.events?.length ?? 0, error: turn.response };
  })()`);
  assert.deepEqual(failedRound,
    { status: 'failed', events: 2, error: 'Agent 未能完成本轮。' });
  await run('Fetch.disable');
  stopFailing();

  // The same explicit attachment snapshot is submitted again after the failure,
  // and only a successful round consumes the draft and the attachment.
  await evaluate('document.querySelector(\"#composer\").requestSubmit()');
  await settled();
  await until(() => text('#chat-stream').then((value) => value.includes('附件：note.py')), 'attachment in turn');
  await until(() => text('#chat-stream').then((value) => value.includes('Offline demonstration finished')), 'attachment round answer');
  assert.equal(await chipCount(), 0);
  assert.equal(await evaluate('document.querySelector("#message").value'), '');
  const retried = requests.filter((request) => request.url.endsWith('/api/runs/stream') &&
    request.method === 'POST')
    .map((request) => JSON.parse(request.postData ?? '{}'))
    .filter((body) => body.prompt === 'keep the draft');
  assert.equal(retried.length, 2, 'the failed round and the retry are two explicit submissions');
  assert.deepEqual(retried[1].attachments,
    [{ name: 'note.py', media_type: 'text/x-python', content: "print('from attachment')\n" }]);
  assert.deepEqual(exceptions, []);
});


test('browser: model profile add/edit/select and permission choice with narrow toolbar', {
  timeout: 240_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const executable = browserExecutable();
  // The temporary managed settings file is seeded with a pre-existing user
  // profile whose label starts with the name this case creates: a run must never
  // delete (or edit) a profile it did not create itself.
  const seeded = { id: 'p-browserfake0', label: 'Browser Fake existing',
    model: 'fake-existing-model', provider: 'openai-compatible' };
  const { origin } = await offlineServer(t, { profiles: [seeded] });
  const { tab, exceptions, on } = await browser(t, executable);
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const { navigate } = webPageReadiness({ origin, run, exceptions, on });
  const settled = () => until(() => evaluate('!document.querySelector("#send").disabled'), 'run settled');
  const evaluateAsync = async (expression) => {
    const { result, exceptionDetails } = await run('Runtime.evaluate',
      { expression, returnByValue: true, awaitPromise: true });
    assert.ok(!exceptionDetails, exceptionDetails?.exception?.description);
    return result.value;
  };
  const serverProfiles = () => evaluateAsync(`(async () => (await (await fetch('/api/model-profiles')).json()).profiles)()`);

  await navigate('/html/settings.html?mode=web', 'settings');
  await until(() => evaluate('document.querySelectorAll("#profile-list .profile-item").length >= 2'), 'default and seeded profiles');
  const before = await serverProfiles();
  assert.ok(before.some((profile) => profile.id === seeded.id &&
    profile.model === 'fake-existing-model'), JSON.stringify(before));
  assert.match(await text('#profile-list'), /默认/);
  const profileFields = await evaluate(`(() => {
    const form = document.querySelector('#profile-form');
    return { provider: Boolean(form.elements.provider), baseUrl: Boolean(form.elements.base_url),
      apiKey: Boolean(form.elements.api_key) };
  })()`);
  assert.deepEqual(profileFields, { provider: true, baseUrl: false, apiKey: false });

  await evaluate('document.querySelector("#profile-add").click()');
  await evaluate(`document.querySelector('#profile-label').value = 'Browser Fake';
    document.querySelector('#profile-model').value = 'fake-browser-model';
    document.querySelector('#profile-form').requestSubmit()`);
  await until(() => evaluate('document.querySelectorAll("#profile-list .profile-item").length >= 3'), 'added profile');
  await until(() => text('#profile-list').then((value) => value.includes('fake-browser-model')), 'new model text');
  assert.match(await text('#profile-list'), /Browser Fake existing/);
  const created = (await serverProfiles()).find((profile) => !profile.default &&
    profile.label === 'Browser Fake' && profile.model === 'fake-browser-model');
  assert.ok(created?.id?.startsWith('p-'), JSON.stringify(created));
  await evaluate(`(() => {
    const row = document.querySelector('#profile-list [data-profile-id="${created.id}"]');
    row.querySelector('[data-action="edit"]').click();
  })()`);
  await until(() => evaluate('!document.querySelector("#profile-form").hidden'), 'edit form');
  assert.equal(await evaluate('document.querySelector("#profile-model").value'), 'fake-browser-model');
  await evaluate(`document.querySelector('#profile-model').value = 'fake-edited-model';
    document.querySelector('#profile-form').requestSubmit()`);
  await until(() => text('#profile-list').then((value) => value.includes('fake-edited-model')), 'edited profile');
  const afterEdit = await serverProfiles();
  assert.ok(afterEdit.some((profile) => profile.id === seeded.id &&
    profile.model === 'fake-existing-model'), 'the seeded profile is untouched');
  // PROFILE_TEST_CONTINUES
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await until(() => evaluate(`[...document.querySelectorAll("#model-select option")]
    .some((option) => option.value === ${JSON.stringify(created.id)})`), 'profile option');
  await evaluate(`(() => {
    const select = document.querySelector('#model-select');
    select.value = ${JSON.stringify(created.id)};
    select.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  assert.match(await text('#chat-model'), /Browser Fake/);
  assert.match(await text('#chat-model'), /fake-edited-model/);

  await evaluate(`(() => {
    const select = document.querySelector('#permission-select');
    select.value = 'full_access';
    select.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  const note = await text('#permission-note');
  assert.match(note, /完全权限/);
  assert.match(note, /运行命令、Python 和读取网页仍需逐次审批/);
  assert.match(note, /区外路径始终拒绝/);
  await evaluate(`document.querySelector('#message').value = 'selected model and permission';
    document.querySelector('#composer').requestSubmit()`);
  await settled();
  await until(() => text('#chat-stream').then((value) => value.includes('模型：Browser Fake')), 'turn model label');
  assert.match(await text('#chat-stream'), /权限：完全权限/);

  await run('Emulation.setDeviceMetricsOverride', { width: 320, height: 820, deviceScaleFactor: 1, mobile: false });
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate(`(() => {
    const input = document.querySelector('#attachment-input');
    const data = new DataTransfer();
    data.items.add(new File(['narrow content'], 'narrow-name-that-should-truncate.txt', { type: 'text/plain' }));
    input.files = data.files;
    input.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  await until(() => evaluate('document.querySelectorAll("#attachment-list .attachment-chip").length === 1'), 'narrow chip');
  const narrow = await evaluate(`(() => {
    const toolbar = document.querySelector('.composer-toolbar');
    const rects = [...toolbar.children].filter((node) => node.checkVisibility()).map((node) => {
      const rect = node.getBoundingClientRect();
      return { left: rect.left, right: rect.right };
    });
    const chip = document.querySelector('.attachment-chip').getBoundingClientRect();
    return {
      fits: document.documentElement.scrollWidth <= innerWidth,
      toolbarScroll: toolbar.scrollWidth <= toolbar.clientWidth,
      controlsInside: rects.every((rect) => rect.left >= -0.5 && rect.right <= innerWidth + 0.5),
      chipInside: chip.left >= -0.5 && chip.right <= innerWidth + 0.5,
      attachVisible: document.querySelector('#attach').checkVisibility(),
      sendVisible: document.querySelector('#send').checkVisibility(),
    };
  })()`);
  assert.equal(narrow.fits, true);
  assert.equal(narrow.toolbarScroll, true, JSON.stringify(narrow));
  assert.equal(narrow.controlsInside, true, JSON.stringify(narrow));
  assert.equal(narrow.chipInside, true, JSON.stringify(narrow));
  assert.equal(narrow.attachVisible, true);
  assert.equal(narrow.sendVisible, true);
  await run('Emulation.clearDeviceMetricsOverride');

  // Remove only the stable profile id this case created.  The pre-existing
  // seeded profile with a matching label prefix must still be there.
  const remaining = await evaluateAsync(`(async () => {
    const createdId = ${JSON.stringify(created.id)};
    const response = await fetch('/api/model-profiles/' + encodeURIComponent(createdId),
      { method: 'DELETE' });
    const data = await (await fetch('/api/model-profiles')).json();
    return { status: response.status, profiles: data.profiles };
  })()`);
  assert.equal(remaining.status, 200);
  assert.ok(!remaining.profiles.some((profile) => profile.id === created.id),
    'the profile created by this run is removed');
  assert.ok(remaining.profiles.some((profile) => profile.id === seeded.id &&
    profile.model === 'fake-existing-model'), 'the pre-existing user profile survives');

  assert.deepEqual(exceptions, []);
});

test('browser: workspace queue layouts and session search', {timeout: 240000}, async t => {
  const {run, navigate, evaluate, send, exceptions} = await detailBrowserCase(t);
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate(`localStorage.setItem('toy-harness.web.tools.v1', JSON.stringify(['write_file','list_files']));
    const permission = document.querySelector('#permission-select');
    permission.value = 'workspace_write';
    permission.dispatchEvent(new Event('change', {bubbles:true}));`);
  await send('第一条布局消息 测试较长的会话名称能否在较窄的屏幕下显示内容');
  const sid = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  const issues = [];
  for (const page of ['chat','tasks','approvals','sessions','checkpoints','subagents','tools','audit','settings']) {
    await navigate('/html/' + (page === 'chat' ? 'index' : page) + '.html?mode=web&session=' + sid, page);
    if (page === 'approvals') {
      assert.equal(await evaluate(`document.querySelector('#approval-list [data-auto-write] .badge')?.textContent`), '自动放行');
      assert.equal(await evaluate(`document.querySelectorAll('#approval-list [data-auto-write] button').length`), 0);
    }
    for (const width of [1440, 820, 320]) {
      await run('Emulation.setDeviceMetricsOverride', {width,height:900,deviceScaleFactor:1,mobile:false});
      await run('Runtime.evaluate', {expression:'new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))', awaitPromise:true});
      const result = await evaluate(`(() => {
        const overflow = document.documentElement.scrollWidth - innerWidth;
        const controls = [...document.querySelectorAll('#page .filters > label :is(input,select)')].map(el=>el.getBoundingClientRect()).filter(r=>r.height);
        const offenders = [...document.querySelectorAll('#page :is(input,select,button,.card,.item,.filters,.field)')].filter(el => el.getBoundingClientRect().right > innerWidth+1).map(el=>el.id||el.className);
        const top = selector => document.querySelector(selector).getBoundingClientRect().top;
        const aligned = (a,b) => Math.abs(top(a)-top(b)) <= 1;
        if (innerWidth >= 1200) {
          const pairs = [
            ['#conversation-search','#operation-search'], ['.session-detail','#workspace-card'],
            ['#workspace-path','#workspace-name'], ['#workspace-select','#workspace-rename'],
            ['#workspace-set-default','#workspace-clear-default']
          ];
          for (const [a,b] of pairs) {
            if (document.querySelector(a) && document.querySelector(b) && !aligned(a,b)) offenders.push([a,top(a),b,top(b)]);
          }
        }
        return {overflow, offenders, heights:[...new Set(controls.map(r=>Math.round(r.height)))]};
      })()`);
      if (result.overflow > 1 || result.offenders.length || result.heights.length > 1) issues.push({page,width,...result});
      if (page === 'tasks') {
        await evaluate('document.querySelector("#operation-scope").click()');
        const info = await evaluate(`(() => {
          const input=document.querySelector('.select-menu:not([hidden]) input[type=search]');
          const menu=input.closest('.select-menu');
          const first=menu.querySelector('[role=option]');
          const single=first.offsetHeight < 44;
          input.value='不存在的会话名字'; input.dispatchEvent(new Event('input'));
          const empty=!menu.querySelector('.select-no-results').hidden;
          input.value='布局消息'; input.dispatchEvent(new Event('input'));
          const count=menu.querySelectorAll('[role=option]:not([hidden])').length;
          const fits=menu.getBoundingClientRect().right<=innerWidth+1;
          input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
          return {single,empty,count,fits,changed:document.querySelector('#operation-scope').value==='current'};
        })()`);
        assert.deepEqual(info,{single:true,empty:true,count:1,fits:true,changed:true});
      }
    }
  }
  assert.deepEqual(issues, []);
  assert.deepEqual(exceptions, []);
});

test('browser: live HTTP provider adapter executes tool, persists usage and preserves draft on 401', {
  timeout: 180_000,
}, async (t) => {
  const apiKey = 'sk-local-e2e-mock-secret-987654';
  const received = [];
  let rejectAuth = false;
  const mockLlm = createServer((req, res) => {
    const chunks = [];
    req.on('data', (chunk) => chunks.push(chunk));
    req.on('end', () => {
      if (rejectAuth || req.headers.authorization !== `Bearer ${apiKey}`) {
        res.writeHead(401, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: { message: 'Invalid API key', type: 'authentication_error' } }));
        return;
      }
      const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
      received.push(body);
      const hasToolResult = (body.messages ?? []).some((msg) => msg.role === 'tool');
      res.writeHead(200, { 'Content-Type': 'application/json' });
      if (!hasToolResult) {
        res.end(JSON.stringify({
          id: 'chatcmpl-local-1',
          object: 'chat.completion',
          created: Math.floor(Date.now() / 1000),
          model: body.model,
          choices: [{
            index: 0,
            finish_reason: 'tool_calls',
            message: {
              role: 'assistant',
              content: null,
              tool_calls: [{
                id: 'call_http_read',
                type: 'function',
                function: { name: 'read_file', arguments: JSON.stringify({ file_path: 'hello.txt' }) },
              }],
            },
          }],
          usage: { prompt_tokens: 18, completion_tokens: 7, total_tokens: 25 },
        }));
        return;
      }
      const toolMsg = body.messages.find((msg) => msg.role === 'tool');
      assert.match(String(toolMsg?.content ?? ''), /hello Web UI/);
      res.end(JSON.stringify({
        id: 'chatcmpl-local-2',
        object: 'chat.completion',
        created: Math.floor(Date.now() / 1000),
        model: body.model,
        choices: [{
          index: 0,
          finish_reason: 'stop',
          message: { role: 'assistant', content: 'HTTP adapter read hello Web UI' },
        }],
        usage: { prompt_tokens: 30, completion_tokens: 9, total_tokens: 39 },
      }));
    });
  });
  mockLlm.listen(0, '127.0.0.1');
  await once(mockLlm, 'listening');
  t.after(() => new Promise((resolve) => mockLlm.close(resolve)));
  const llmPort = mockLlm.address().port;

  const { origin } = await offlineServer(t, {
    offline: false,
    envLines: [
      'PROVIDER=deepseek',
      'MODEL=deepseek-flash',
      `BASE_URL=http://127.0.0.1:${llmPort}/v1`,
      `OPENAI_API_KEY=${apiKey}`,
    ],
  });
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const navigate = async (path, page) => {
    await run('Page.navigate', { url: new URL(path, origin).href });
    await until(() => evaluate(`Boolean(document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]'))`), page);
  };

  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate(`document.querySelector('#message').value = 'Read hello.txt through real HTTP';
    document.querySelector('#composer').requestSubmit()`);
  await until(() => text('#chat-stream').then((v) => v.includes('HTTP adapter read hello Web UI')), 'real HTTP response');
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'composer ready after HTTP run');
  assert.equal(received.length, 2, 'real OpenAI SDK made two HTTP round-trips');
  assert.equal(received[0].model, 'deepseek-flash');

  const sid = await evaluate('document.querySelector("#session-history a")?.dataset.sessionId');
  assert.ok(sid, 'server session created');
  const calls = await (await fetch(`${origin}/api/sessions/${sid}/model-calls`)).json();
  assert.equal(calls.model_calls.length, 2);
  assert.equal(calls.model_calls[0].provider, 'deepseek');
  assert.equal(calls.model_calls[0].total_tokens + calls.model_calls[1].total_tokens, 64);

  // Trigger an upstream 401 failure and verify the browser shows an error and keeps the draft.
  rejectAuth = true;
  await evaluate(`document.querySelector('#message').value = 'draft preserved on upstream 401';
    document.querySelector('#composer').requestSubmit()`);
  await until(() => evaluate('!document.querySelector("#error").hidden && !document.querySelector("#send").disabled'),
    '401 error settled');
  assert.equal(await evaluate('document.querySelector("#message").value'), 'draft preserved on upstream 401');
  assert.doesNotMatch(await text('#page'), new RegExp(apiKey));
  assert.deepEqual(exceptions, []);
});

test('browser: delegated subagent write_file pauses for approval, writes once and finishes', {
  timeout: 180_000,
}, async (t) => {
  const script = `
import argparse, json, uvicorn
from pathlib import Path
from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.web.api import create_app

p = argparse.ArgumentParser()
for flag in ('workspace', 'port', 'provider-env-file', 'database'):
    p.add_argument('--' + flag)
p.add_argument('--offline', action='store_true')
a = p.parse_args()

def parent_factory():
    return FakeProvider([
        ModelResponse(tool_calls=[ToolCall('del-write', 'delegate_task', json.dumps({
            'prompt': 'Write subagent-output.txt',
            'tools': ['write_file'],
        }))], finish_reason='tool_calls', tokens=5),
        ModelResponse(content='Parent delegated write task.', finish_reason='stop', tokens=6),
    ])

def child_factory():
    return FakeProvider([
        ModelResponse(tool_calls=[ToolCall('child-write', 'write_file', json.dumps({
            'file_path': 'subagent-output.txt',
            'content': 'written by delegated subagent',
        }))], finish_reason='tool_calls', tokens=7),
        ModelResponse(content='Subagent wrote subagent-output.txt.', finish_reason='stop', tokens=8),
    ])

uvicorn.run(create_app(a.workspace, offline=True, fake_provider_factory=parent_factory,
                       fake_subagent_factory=child_factory, database_path=a.database,
                       provider_env_file=Path(a.provider_env_file)),
            host='127.0.0.1', port=int(a.port), access_log=False)
`;
  const { origin, workspace } = await offlineServer(t, { script });
  const targetFile = join(workspace, 'subagent-output.txt');
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const navigate = async (path, page) => {
    await run('Page.navigate', { url: new URL(path, origin).href });
    await until(() => evaluate(`Boolean(document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]'))`), page);
  };

  await navigate('/html/tools.html?mode=web', 'tools');
  await evaluate(`document.querySelector('input[aria-label="write_file 工具开关"]').click()`);
  await evaluate(`document.querySelector('input[aria-label="delegate_task 工具开关"]').click()`);
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate(`document.querySelector('#message').value = 'Delegate writing subagent-output.txt';
    document.querySelector('#composer').requestSubmit()`);
  await until(() => text('#chat-stream').then((v) => v.includes('Parent delegated write task.')), 'parent completed');
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'composer ready');

  // Subagent is waiting for approval; file must not exist on disk yet.
  let pending;
  await until(async () => {
    const data = await (await fetch(`${origin}/api/approvals?pending=1`)).json();
    pending = data.approvals.find((row) => row.tool_name === 'write_file');
    return Boolean(pending);
  }, 'subagent pending write approval');
  assert.equal(existsSync(targetFile), false, 'subagent write must not run before approval');

  await navigate(`/html/approvals.html?mode=web&session=${encodeURIComponent(pending.session_id)}`, 'approvals');
  const rowSelector = `#approval-list [data-approval-id="${pending.id}"]`;
  await until(() => evaluate(`Boolean(document.querySelector('${rowSelector} [data-decision="approved"]'))`),
    'subagent approval row visible');
  await evaluate(`document.querySelector('${rowSelector} [data-decision="approved"]').click()`);

  // Approval wakes the background subagent gate; wait for the file and terminal status.
  await until(() => existsSync(targetFile), 'subagent wrote file after approval');
  assert.equal(await readFile(targetFile, 'utf8'), 'written by delegated subagent');
  await until(async () => {
    const data = await (await fetch(`${origin}/api/subagents`)).json();
    return data.subagents.some((row) => row.status === 'success');
  }, 'subagent finished after approval');

  await navigate(`/html/subagents.html?mode=web&session=${encodeURIComponent(pending.session_id)}`, 'subagents');
  assert.equal(await evaluate('document.querySelector("#subagent-list [data-subagent-run-id]")?.dataset.status'), 'success');
  assert.match(await text('#subagent-results'), /Subagent wrote subagent-output\.txt/);

  await navigate(`/html/audit.html?mode=web&session=${encodeURIComponent(pending.session_id)}`, 'audit');
  assert.match(await text('#audit-list'), /审批决定/);
  assert.deepEqual(exceptions, []);
});

test('browser: --tool-config enables run_python and http_get behind per-call approval', {
  timeout: 180_000,
}, async (t) => {
  const httpHits = [];
  const localHttp = createServer((req, res) => {
    httpHits.push(req.url);
    res.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('local-http-ok-42');
  });
  localHttp.listen(0, '127.0.0.1');
  await once(localHttp, 'listening');
  t.after(() => new Promise((resolve) => localHttp.close(resolve)));
  const httpPort = localHttp.address().port;

  const script = `
import argparse, json, sys, uvicorn
from pathlib import Path
from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.web.api import create_app

p = argparse.ArgumentParser()
for flag in ('workspace', 'port', 'provider-env-file', 'database', 'tool-config'):
    p.add_argument('--' + flag)
p.add_argument('--offline', action='store_true')
a = p.parse_args()

cfg_path = Path(a.tool_config)
cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
cfg['shell_allowed_commands'] = [sys.executable]
cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

class ToolCheckProvider:
    def __init__(self):
        self.step = 0
    def complete(self, messages, tools):
        self.step += 1
        if self.step == 1:
            return ModelResponse(tool_calls=[ToolCall('py-1', 'run_python', json.dumps({
                'file_path': 'calc.py',
            }))], finish_reason='tool_calls', tokens=5)
        if self.step == 2:
            assert 'py-tool-result-99' in json.dumps(messages, ensure_ascii=False)
            return ModelResponse(tool_calls=[ToolCall('http-1', 'http_get', json.dumps({
                'url': 'http://127.0.0.1:${httpPort}/ping',
            }))], finish_reason='tool_calls', tokens=6)
        assert 'local-http-ok-42' in json.dumps(messages, ensure_ascii=False)
        return ModelResponse(content='Verified python=99 and http=42', finish_reason='stop', tokens=7)

uvicorn.run(create_app(a.workspace, offline=True, fake_provider_factory=ToolCheckProvider,
                       database_path=a.database, provider_env_file=Path(a.provider_env_file),
                       tool_config=cfg_path),
            host='127.0.0.1', port=int(a.port), access_log=False)
`;
  const { origin, workspace } = await offlineServer(t, {
    script,
    toolConfig: {
      shell_enabled: true,
      shell_allowed_commands: ['python'],
      shell_timeout: 10,
      http_enabled: true,
      http_allowed_hosts: [`127.0.0.1:${httpPort}`],
      http_allowed_schemes: ['http'],
      http_timeout: 5,
    },
  });
  await writeFile(join(workspace, 'calc.py'), 'print("py-tool-result-99")\n', 'utf8');

  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const navigate = async (path, page) => {
    await run('Page.navigate', { url: new URL(path, origin).href });
    await until(() => evaluate(`Boolean(document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]'))`), page);
  };

  await navigate('/html/tools.html?mode=web', 'tools');
  await evaluate(`document.querySelector('input[aria-label="run_python 工具开关"]').click()`);
  await evaluate(`document.querySelector('input[aria-label="http_get 工具开关"]').click()`);

  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await evaluate(`document.querySelector('#message').value = 'Run calc.py and fetch ping';
    document.querySelector('#composer').requestSubmit()`);
  await until(() => text('#chat-stream').then((v) => v.includes('等待审批')), 'waiting for run_python approval');
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'turn paused on run_python');
  assert.deepEqual(httpHits, [], 'http_get must not run before approval');

  const sid = await evaluate('document.querySelector("#session-history a")?.dataset.sessionId');
  await navigate(`/html/approvals.html?mode=web&session=${encodeURIComponent(sid)}`, 'approvals');
  // 1) Approve run_python -> resumes and pauses on http_get.
  await until(() => evaluate('Boolean(document.querySelector("#approval-list [data-decision=\\"approved\\"]"))'),
    'run_python approval button');
  const pyApprovalId = await evaluate('document.querySelector("#approval-list [data-approval-id]")?.dataset.approvalId');
  await evaluate(`document.querySelector('#approval-list [data-approval-id="${pyApprovalId}"] [data-decision="approved"]').click()`);

  // 2) Wait for the second pending approval (http_get) and approve it too.
  await until(async () => {
    const id = await evaluate('document.querySelector("#approval-list [data-approval-id]")?.dataset.approvalId');
    return Boolean(id && id !== pyApprovalId);
  }, 'http_get approval appeared after run_python resumed');
  const httpApprovalId = await evaluate('document.querySelector("#approval-list [data-approval-id]")?.dataset.approvalId');
  await evaluate(`document.querySelector('#approval-list [data-approval-id="${httpApprovalId}"] [data-decision="approved"]').click()`);
  await until(() => httpHits.length === 1, 'local mock HTTP server received one approved GET');
  assert.deepEqual(httpHits, ['/ping']);
  // Wait for approvals.html to finish resumeRun + commitOutcome + refresh() before navigating away.
  await until(() => evaluate(
    `document.querySelectorAll('#approval-list [data-status="pending"]').length === 0`
    + ` && Boolean(document.querySelector('#approval-list [data-approval-id="${httpApprovalId}"][data-status="approved"]'))`
  ), 'approvals UI committed resumed outcome');

  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(sid)}`, 'chat');
  await until(() => text('#chat-stream').then((v) => v.includes('Verified python=99 and http=42')),
    'final reply after both approved tools');
  assert.deepEqual(exceptions, []);
});

test('browser: settings stores independent keys per provider and auto-switches model/URL on provider change', {
  timeout: 180_000,
}, async (t) => {
  const { origin } = await offlineServer(t);
  const { tab, exceptions } = await browser(t, browserExecutable());
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const navigate = async (path, page) => {
    await run('Page.navigate', { url: new URL(path, origin).href });
    await until(() => evaluate(`Boolean(document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]'))`), page);
  };

  await navigate('/html/settings.html?mode=web', 'settings');
  await until(() => evaluate('Boolean(document.querySelector(\'#provider-editor [name="provider"]\'))'), 'provider form mounted');

  // 1) Switch to DeepSeek -> model auto-switches to deepseek-flash; save with ds-secret.
  await evaluate(`(() => {
    const f = document.querySelector('#provider-editor form');
    f.elements.provider.value = 'deepseek';
    f.elements.provider.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  assert.equal(await evaluate('document.querySelector(\'#provider-editor [name="model"]\').value'), 'deepseek-flash');
  assert.match(await evaluate('document.querySelector("#provider-editor .key-status").textContent'), /未配置/);
  await evaluate(`(() => {
    const f = document.querySelector('#provider-editor form');
    f.elements.base_url.value = 'https://ds-e2e.invalid/v1';
    f.elements.api_key.value = 'sk-ds-browser-secret-111';
    f.requestSubmit();
  })()`);
  await until(() => evaluate('document.querySelector("#provider-editor .save-status").textContent.includes("已保存")'),
    'saved deepseek connection');

  // 2) Switch to OpenAI -> model auto-switches to OpenAI default (gpt-4o-mini), URL clears, key unconfigured;
  //    set custom model gpt-5.4-mini + oa-secret and save.
  await evaluate(`(() => {
    const f = document.querySelector('#provider-editor form');
    f.elements.provider.value = 'openai';
    f.elements.provider.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  assert.equal(await evaluate('document.querySelector(\'#provider-editor [name="model"]\').value'), 'gpt-4o-mini');
  assert.equal(await evaluate('document.querySelector(\'#provider-editor [name="base_url"]\').value'), '');
  assert.match(await evaluate('document.querySelector("#provider-editor .key-status").textContent'), /未配置/);
  await evaluate(`(() => {
    const f = document.querySelector('#provider-editor form');
    f.elements.model.value = '__custom__';
    f.elements.model.dispatchEvent(new Event('change', { bubbles: true }));
    f.elements.custom_model.value = 'gpt-5.4-mini';
    f.elements.base_url.value = 'https://oa-e2e.invalid/v1';
    f.elements.api_key.value = 'sk-oa-browser-secret-222';
    f.requestSubmit();
  })()`);
  await until(() => evaluate('document.querySelector(\'#provider-editor [name="model"]\').value === "gpt-5.4-mini"'),
    'saved openai connection');

  // 3) Switch back to DeepSeek -> auto-restores DeepSeek's saved URL, model and saved-key status;
  //    saving with blank api_key succeeds using DeepSeek's preserved key!
  await evaluate(`(() => {
    const f = document.querySelector('#provider-editor form');
    f.elements.provider.value = 'deepseek';
    f.elements.provider.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  assert.equal(await evaluate('document.querySelector(\'#provider-editor [name="model"]\').value'), 'deepseek-flash');
  assert.equal(await evaluate('document.querySelector(\'#provider-editor [name="base_url"]\').value'), 'https://ds-e2e.invalid/v1');
  assert.match(await evaluate('document.querySelector("#provider-editor .key-status").textContent'), /已保存密钥/);
  await evaluate(`document.querySelector('#provider-editor form').requestSubmit()`);
  await until(() => evaluate('document.querySelector(\'#provider-editor [name="provider"]\').value === "deepseek" && document.querySelector("#provider-editor .save-status").textContent.includes("已保存")'),
    'switched back to deepseek with blank key');

  // Verify secrets never appear in DOM or /api/provider-settings.
  const apiText = await (await fetch(`${origin}/api/provider-settings`)).text();
  assert.doesNotMatch(apiText, /sk-ds-browser-secret-111|sk-oa-browser-secret-222/);
  assert.deepEqual(exceptions, []);
});
