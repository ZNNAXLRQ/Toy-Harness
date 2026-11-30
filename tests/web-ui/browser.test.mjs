import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { once } from 'node:events';
import { mkdir, mkdtemp, open, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';

// The stage entry may invoke this file directly (without an acceptance script),
// so discover the browser the same way those scripts do. An explicit
// TOY_HARNESS_BROWSER must exist (misconfiguration fails instead of silently
// skipping); the resolved path is exported so the whole run uses it.
function resolveBrowser() {
  const configured = (process.env.TOY_HARNESS_BROWSER || '').trim();
  if (configured) {
    if (!existsSync(configured)) throw new Error(`TOY_HARNESS_BROWSER not found: ${configured}`);
    return configured;
  }

  const programFiles = process.env.ProgramFiles ?? '';
  const programFilesX86 = process.env['ProgramFiles(x86)'] ?? '';
  const localAppData = process.env.LOCALAPPDATA ?? '';
  const candidates = process.platform === 'win32' ? [
    join(programFiles, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    join(programFilesX86, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    join(localAppData, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    join(programFiles, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    join(programFilesX86, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    join(localAppData, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
  ] : process.platform === 'darwin' ? [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
  ] : [
    '/usr/bin/google-chrome',
    '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
    '/usr/bin/microsoft-edge',
    '/snap/bin/chromium',
  ];
  return candidates.find((candidate) => candidate && existsSync(candidate)) ?? null;
}

const executable = resolveBrowser();
if (executable) process.env.TOY_HARNESS_BROWSER = executable;
const root = new URL('../../static/', import.meta.url);
const repo = fileURLToPath(new URL('../../', import.meta.url));
const mime = { html: 'text/html', css: 'text/css', js: 'application/javascript' };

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

async function offlineServer(t) {
  ensureProjectEnvironment();
  const reservation = createServer().listen(0, '127.0.0.1');
  await once(reservation, 'listening');
  const port = reservation.address().port;
  await new Promise((resolve) => reservation.close(resolve));
  const temp = await mkdtemp(join(tmpdir(), 'toy-harness-web-'));
  const workspace = join(temp, 'workspace');
  const logPath = join(temp, 'server.log');
  await mkdir(workspace);
  await writeFile(join(workspace, 'hello.txt'), 'hello Web UI');
  const { command, args: commandArgs } = pythonLauncher();
  const log = await open(logPath, 'w');
  const server = spawn(command, [...commandArgs, 'app.web', '--workspace', workspace,
    '--offline', '--port', String(port)], { cwd: repo, stdio: ['ignore', log.fd, log.fd] });
  let launchError;
  server.once('error', (error) => { launchError = error; });
  await log.close();
  const stop = async () => {
    if (server.pid && server.exitCode == null && server.signalCode == null) {
      const exited = once(server, 'exit');
      if (process.platform === 'win32') {
        // The Windows venv redirector launches a separate Python process.
        const killer = spawn('taskkill.exe', ['/pid', String(server.pid), '/t', '/f'], { stdio: 'ignore' });
        await once(killer, 'exit');
      }
      if (server.exitCode == null && server.signalCode == null) server.kill();
      await exited;
    }
  };
  t.after(async () => { await stop(); await rm(temp, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 }); });
  const origin = `http://127.0.0.1:${port}`;
  try {
    await until(async () => {
      if (launchError) throw launchError;
      if (server.exitCode != null) throw new Error(`Web server exited (${server.exitCode})`);
      return (await fetch(`${origin}/api/runtime`).catch(() => null))?.ok;
    }, 'offline Web startup', 600);
  } catch (error) {
    throw new Error(`${error.message}\n${(await readFile(logPath, 'utf8')).trim().split(/\r?\n/).slice(-10).join('\n')}`);
  }
  return origin;
}

async function until(check, description, attempts = 100) {
  for (let i = 0; i < attempts; i++) {
    const value = await check();
    if (value) return value;
    await sleep(50);
  }
  assert.fail(`Timed out: ${description}`);
}

async function browser(t) {
  const profile = await mkdtemp(join(tmpdir(), 'toy-harness-browser-'));
  const process = spawn(executable, ['--headless', '--disable-background-networking', '--no-first-run',
    '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'], { stdio: 'ignore' });
  let launchError;
  process.once('error', (error) => { launchError = error; });
  t.after(async () => {
    if (process.pid && process.exitCode == null && process.signalCode == null) {
      const exited = once(process, 'exit');
      process.kill();
      await exited;
    }
    await rm(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  });
  const [port, browserPath] = await until(async () => {
    if (launchError) throw launchError;
    const file = await readFile(join(profile, 'DevToolsActivePort'), 'utf8').catch(() => '');
    const lines = file.trim().split(/\r?\n/);
    return lines[1] && lines;
  }, 'Chromium DevTools startup');
  const socket = new WebSocket(`ws://127.0.0.1:${port}${browserPath}`);
  t.after(() => socket.close());
  await once(socket, 'open');
  let id = 0;
  const pending = new Map();
  const exceptions = [];
  const requests = [];
  socket.addEventListener('message', ({ data }) => {
    const message = JSON.parse(data);
    if (message.method === 'Runtime.exceptionThrown') exceptions.push(message.params.exceptionDetails);
    if (message.method === 'Network.requestWillBeSent') requests.push(message.params.request);
    if (!pending.has(message.id)) return;
    const [resolve, reject] = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
  });
  const command = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    const message = { id: ++id, method, params, sessionId };
    pending.set(id, [resolve, reject]);
    socket.send(JSON.stringify(message));
  });
  const tab = async () => {
    const { targetId } = await command('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await command('Target.attachToTarget', { targetId, flatten: true });
    const run = (method, params) => command(method, params, sessionId);
    await run('Runtime.enable');
    await run('Network.enable');
    return run;
  };
  return { tab, exceptions, requests };
}

test('prepares the locked project environment for the stage Python entry', () => {
  const python = ensureProjectEnvironment();
  assert.ok(existsSync(python), `${python} must exist after preparation`);
});

test('browser: real Web lifecycle, current-session settings, and responsive navigation', {
  skip: !executable && 'Install Chrome, Edge or Chromium, or set TOY_HARNESS_BROWSER, to run Chromium acceptance',
  timeout: 45_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const origin = await offlineServer(t);
  const { tab, exceptions, requests } = await browser(t);
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const ready = (page) => until(() => evaluate(`document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]') !== null`), page);
  const navigate = async (path, page) => { await run('Page.navigate', { url: `${origin}${path}` }); await ready(page); };

  await navigate('/html/index.html?mode=web', 'chat');
  assert.equal(await evaluate('document.querySelectorAll("#session-history a").length'), 0);
  assert.equal(await evaluate('sessionStorage.getItem("toy-harness.web.sessions.v3")'), null);
  assert.match(await text('#chat-stream'), /还没有发送问题/);
  await evaluate('document.querySelector("#message").value = "first real message"; document.querySelector("#composer").requestSubmit()');
  await until(() => evaluate('document.querySelectorAll("#session-history a").length === 1'), 'first send creates session');
  await until(() => text('#chat-stream').then((value) => value.includes('first real message')), 'first message rendered');
  const sessionId = await evaluate('document.querySelector("#session-history a").dataset.sessionId');
  const history = await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3"))');
  assert.equal(history.web.length, 1);
  assert.equal(history.web[0].id, sessionId);
  assert.equal(history.web[0].turns[0].prompt, 'first real message');

  await navigate(`/html/settings.html?mode=web&session=${encodeURIComponent(sessionId)}`, 'settings');
  assert.match(await text('#current-session-summary'), new RegExp(sessionId));
  assert.match(await text('#current-session-summary'), /1/);
  await evaluate('document.querySelector("#current-session-name").value = "renamed session"; document.querySelector("#current-session-form").requestSubmit()');
  await until(() => text('#current-session-summary').then((value) => value.includes('renamed session')), 'session renamed');
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[0].title'), 'renamed session');
  await run('Page.reload');
  await ready('settings');
  assert.match(await text('#current-session-summary'), /renamed session/);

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
  await evaluate(`document.querySelector('#session-history a[data-session-id="' + ${JSON.stringify(sessionId)} + '"]').click()`);
  await until(() => evaluate(`new URL(location.href).searchParams.get('session') === ${JSON.stringify(sessionId)}`), 'selected session URL');
  await ready('chat');
  await evaluate('document.querySelector(".sidebar-foot").click()');
  await ready('settings');
  assert.match(await evaluate('location.search'), new RegExp(`session=${encodeURIComponent(sessionId)}`));
  assert.match(await text('#current-session-summary'), /renamed session/);
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[0].title'), '新会话');
  assert.equal(await evaluate('JSON.parse(sessionStorage.getItem("toy-harness.web.sessions.v3")).web[1].title'), 'renamed session');
  assert.doesNotMatch(await text('body'), /demo|演示/i);
  assert.deepEqual(exceptions, []);
  assert.ok(requests.some(({ url }) => url === `${origin}/api/runtime`));
});
