import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, open, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';

const executable = process.env.TOY_HARNESS_BROWSER;
const root = new URL('../../static/', import.meta.url);
const mime = { html: 'text/html', css: 'text/css', js: 'application/javascript' };

async function evaluateIn(run, expression) {
  const { result, exceptionDetails } = await run('Runtime.evaluate', { expression, returnByValue: true });
  assert.ok(!exceptionDetails, exceptionDetails?.exception?.description);
  return result.value;
}

async function offlineServer(t) {
  const reservation = createServer().listen(0, '127.0.0.1');
  await once(reservation, 'listening');
  const port = reservation.address().port;
  await new Promise((resolve) => reservation.close(resolve));
  const temp = await mkdtemp(join(tmpdir(), 'toy-harness-web-'));
  const workspace = join(temp, 'workspace');
  const logPath = join(temp, 'server.log');
  await mkdir(workspace);
  await writeFile(join(workspace, 'hello.txt'), 'hello Web UI');
  const repo = fileURLToPath(new URL('../../', import.meta.url));
  const python = process.platform === 'win32' ? ['Scripts', 'python.exe'] : ['bin', 'python'];
  const venvPython = join(repo, '.venv', ...python);
  const isolatedEnvironment = process.env.UV_PROJECT_ENVIRONMENT?.trim();
  const command = isolatedEnvironment || !existsSync(venvPython) ? 'uv' : venvPython;
  const commandArgs = command === 'uv' ? ['run', '--no-sync', 'python', '-m'] : ['-m'];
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

test('browser: real Web lifecycle, current-session settings, and responsive navigation', {
  skip: !executable && 'Set TOY_HARNESS_BROWSER to run Chromium acceptance', timeout: 45_000,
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
