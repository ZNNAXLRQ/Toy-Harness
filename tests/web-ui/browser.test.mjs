import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, open, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';

const BROWSER_ENV = 'TOY_HARNESS_BROWSER';

// Common install locations, probed when TOY_HARNESS_BROWSER is not set.  The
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
  const command = existsSync(venvPython) ? venvPython : 'uv';
  const commandArgs = existsSync(venvPython) ? ['-m'] : ['run', 'python', '-m'];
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

test('browser: offline Web runs, current-turn events, live directory and isolated demo state', {
  timeout: 45_000,
}, async (t) => {
  const executable = browserExecutable();
  const origin = await offlineServer(t);
  const { tab, exceptions, requests } = await browser(t, executable);
  const run = await tab();
  const evaluate = (expression) => evaluateIn(run, expression);
  const navigate = (path) => run('Page.navigate', { url: `${origin}${path}` });
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const waitText = (selector, value) => until(async () => (await text(selector)).includes(value), value);
  const ready = (page) => until(() => evaluate(`document.querySelector('#page[data-page=${page}]:not([hidden])[aria-busy="false"]') !== null`), page);
  const send = (prompt) => evaluate(`{
    document.querySelector('#message').value = ${JSON.stringify(prompt)};
    document.querySelector('#composer').requestSubmit();
    document.querySelector('#send').disabled;
  }`);
  const settle = () => until(() => evaluate('!document.querySelector("#send").disabled'), 'run settled');

  // Seed the demo on this exact origin and tab before using Web mode.
  await navigate('/html/index.html');
  await ready('chat');
  const demoChat = await text('#chat-stream');
  const storage = () => evaluate('JSON.stringify({...sessionStorage})');
  const demoStore = await storage();
  await navigate('/');
  await waitText('.badge.mode', 'Web 模式 · 离线');
  await ready('chat');
  assert.equal(await evaluate('location.search'), '?mode=web');
  assert.equal(await evaluate(`!!document.querySelector('#write')`), false);
  assert.equal(await evaluate(`!!document.querySelector('#session-history a')`), true);
  assert.match(await text('.event-panel .meta'), /增量/);
  await waitText('#chat-stream', '还没有发送问题');
  assert.notEqual(await text('#chat-stream'), demoChat);

  assert.equal(await send('List my workspace'), true);
  await waitText('#chat-stream', 'Offline demonstration finished. This is a scripted response.');
  assert.equal(await evaluate('document.querySelectorAll("#operation-stream > [data-operation-id]").length'), 1);
  assert.match(await text('#operation-stream'), /list_files/);
  assert.match(await text('#operation-stream'), /成功：是/);
  await evaluate('document.querySelector("#operation-stream details").open = true');
  assert.match(await text('#operation-stream'), /tool_end/);
  const firstOperations = await text('#operation-stream');
  assert.equal(await send('Second independent question'), true);
  await until(async () => (await text('#operation-stream')) !== firstOperations &&
    (await evaluate('document.querySelectorAll("#operation-stream > [data-operation-id]").length')) === 1, 'new run operations');
  const posts = requests.filter(({ method }) => method === 'POST');
  assert.deepEqual(posts.map(({ url, postData }) => [url, JSON.parse(postData)]), [
    [`${origin}/api/runs/stream`, { prompt: 'List my workspace' }],
    [`${origin}/api/runs/stream`, { prompt: 'Second independent question' }],
  ]);
  assert.match(await text('#chat-stream'), /List my workspace/);

  // A failed next run must not restore the completed run's operation cards.
  await run('Network.setBlockedURLs', { urls: [`${origin}/api/runs`] });
  assert.equal(await send('Disconnected next question'), true);
  await until(() => evaluate('document.querySelectorAll("#operation-stream > [data-operation-id]").length === 0'), 'clear operations while disconnected');
  await waitText('#error', '无法连接同源 Web 服务');
  assert.equal(await evaluate('document.querySelectorAll("#operation-stream > [data-operation-id]").length'), 0);
  assert.equal(await evaluate('!document.querySelector("#send").disabled && !document.querySelector("#message").readOnly'), true);
  await run('Network.setBlockedURLs', { urls: [] });

  await run('Page.reload');
  await waitText('#chat-stream', 'List my workspace');

  // Conversation search filters the existing turn anchors in place; it must
  // never append a second list of navigation links above the messages.
  await send('Searchable first turn');
  await settle();
  await send('Searchable second turn');
  await settle();
  await send('Unrelated final turn');
  await settle();
  const setConversationQuery = (value) => evaluate(`{
    const field = document.querySelector('#conversation-search');
    field.value = ${JSON.stringify(value)};
    field.dispatchEvent(new Event('input'));
  }`);
  const visibleTurns = () => evaluate(`[...new Set([...document.querySelectorAll('#chat-stream [data-turn-id]')]
    .map(node => node.dataset.turnId))].length`);
  const allTurns = await visibleTurns();
  assert.ok(allTurns >= 5);
  await setConversationQuery('searchable');
  assert.equal(await visibleTurns(), 2);
  assert.match(await text('#chat-stream'), /Searchable first turn/);
  assert.match(await text('#chat-stream'), /Searchable second turn/);
  assert.doesNotMatch(await text('#chat-stream'), /Unrelated final turn/);
  assert.equal(await evaluate(`document.querySelectorAll('#conversation-results a, #conversation-results .search-result').length`), 0);
  assert.match(await text('#conversation-results'), /2 个匹配轮次/);
  assert.equal(await evaluate(`document.querySelectorAll('#chat-stream article[id^="turn-"]').length`), 2);
  await setConversationQuery('');
  assert.equal(await visibleTurns(), allTurns);
  assert.match(await text('#chat-stream'), /Unrelated final turn/);
  assert.equal(await text('#conversation-results'), '');
  assert.equal(await evaluate(`document.querySelectorAll('#conversation-results a, #conversation-results .search-result').length`), 0);

  // Web history is tab-local: create a second session, search both persisted
  // Q&A bodies, and verify the result keeps the stable turn anchor.
  await navigate('/html/sessions.html?mode=web');
  await ready('sessions');
  await evaluate(`document.querySelector('#new-session').value = '第二个 Web 会话'; document.querySelector('#new-session-form').requestSubmit()`);
  await ready('chat');
  await send('Only second Web body');
  await waitText('#chat-stream', 'Only second Web body');
  const secondSession = await evaluate('new URLSearchParams(location.search).get("session")');
  await navigate(`/html/sessions.html?mode=web&session=${encodeURIComponent(secondSession)}`);
  await ready('sessions');
  await evaluate(`document.querySelector('#session-search').value = 'Only second Web body'; document.querySelector('#session-search').dispatchEvent(new Event('input'))`);
  await waitText('#session-search-results', 'Only second Web body');
  assert.equal(await evaluate('document.querySelectorAll("#session-search-results .search-result").length'), 1);
  assert.match(await evaluate('document.querySelector("#session-search-results .search-result").href'), /message=turn-/);
  await evaluate('document.querySelector("#session-search-results .search-result").click()');
  await ready('chat');
  await waitText('#chat-stream', 'Only second Web body');
  assert.equal(await evaluate('document.querySelector("#chat-stream .message").id.startsWith("turn-")'), true);
  await run('Page.reload');
  await waitText('#chat-stream', 'Only second Web body');
  await navigate(`/html/index.html?mode=web&session=${encodeURIComponent(secondSession)}`);
  await ready('chat');
  assert.doesNotMatch(await text('#chat-stream'), /List my workspace/);

  await evaluate(`document.querySelector('.task-nav a[href*="/tools.html?mode=web"]').click()`);
  await ready('tools');
  const expected = (await (await fetch(`${origin}/api/tools`)).json()).tools;
  const directory = await evaluate(`[...document.querySelectorAll('#tool-list tr')].map(row => [
    row.cells[0].textContent, row.cells[2].textContent
  ])`);
  assert.deepEqual(directory, [...expected].sort((a, b) => a.schema.function.name.localeCompare(b.schema.function.name))
    .map(({ schema, enabled, selectable }) => [schema.function.name,
      selectable ? (enabled ? '已启用 · 只读' : '未启用') : '受限 · 不可用']));
  assert.ok(requests.some(({ url }) => url === `${origin}/api/tools`));
  const listToggle = 'input[aria-label="list_files 工具开关"]';
  assert.equal(await evaluate(`document.querySelector(${JSON.stringify(listToggle)}).checked`), true);
  await evaluate(`document.querySelector(${JSON.stringify(listToggle)}).focus()`);
  for (const type of ['rawKeyDown', 'keyUp']) {
    await run('Input.dispatchKeyEvent', { type, key: ' ', code: 'Space', windowsVirtualKeyCode: 32 });
  }
  assert.equal(await evaluate(`document.activeElement === document.querySelector(${JSON.stringify(listToggle)})`), true);
  assert.equal(await evaluate(`document.querySelector(${JSON.stringify(listToggle)}).checked`), false);
  assert.equal(await evaluate(`document.querySelector(${JSON.stringify(listToggle)}).closest('td').textContent.includes('未启用')`), true);
  for (const type of ['rawKeyDown', 'keyUp']) {
    await run('Input.dispatchKeyEvent', { type, key: ' ', code: 'Space', windowsVirtualKeyCode: 32 });
  }
  assert.equal(await evaluate(`document.activeElement === document.querySelector(${JSON.stringify(listToggle)})`), true);
  assert.equal(await evaluate(`document.querySelector(${JSON.stringify(listToggle)}).checked`), true);
  await evaluate('document.querySelector("#tool-search").value = "list_files"; document.querySelector("#tool-search").dispatchEvent(new Event("input", { bubbles: true }))');
  assert.deepEqual(await evaluate('[...document.querySelectorAll("#tool-list tr")].map(row => row.cells[0].textContent)'), ['list_files']);
  await evaluate('document.querySelector("#tool-search").value = ""; document.querySelector("#tool-search").dispatchEvent(new Event("input", { bubbles: true }))');
  await run('Page.reload');
  await ready('tools');
  assert.equal(await evaluate(`document.querySelector(${JSON.stringify(listToggle)}).checked`), true);
  for (const page of ['approvals', 'subagents', 'audit']) {
    await navigate(`/html/${page}.html?mode=web`);
    await ready(page);
    await waitText('#page', 'Web 尚未接入');
    assert.equal(await evaluate('document.querySelectorAll("#page button, #page form").length'), 0);
    assert.equal(await evaluate('[...document.querySelectorAll(".sidebar a")].every(a => new URL(a.href).searchParams.get("mode") === "web")'), true);
  }
  await navigate('/html/sessions.html?mode=web');
  await ready('sessions');
  assert.match(await text('#recovery-action'), /未提供恢复/);
  assert.match(await text('#rollback-result'), /未提供回滚/);
  assert.match(await text('#context'), /上下文/);
  await navigate('/html/settings.html?mode=web');
  await ready('settings');
  await waitText('#page', '离线 FakeProvider');
  assert.doesNotMatch(await text('#page'), /OPENAI_API_KEY|base_url/);

  // Block only API calls; keep the shell available to inspect failure and retry states.
  await navigate('/');
  await ready('chat');
  await run('Network.setBlockedURLs', { urls: [`${origin}/api/*`] });
  assert.equal(await send('Request while disconnected'), true);
  await waitText('#error', '无法连接同源 Web 服务');
  await waitText('#event-stream', '未收到本轮事件');
  await navigate('/html/tools.html?mode=web');
  await waitText('#error', '无法连接同源 Web 服务');
  assert.equal(await evaluate('!document.querySelector("#retry").hidden && document.querySelector("#page").hidden'), true);
  assert.equal(await text('#tool-list'), '');
  await run('Network.setBlockedURLs', { urls: [] });
  await evaluate('document.querySelector("#retry").click()');
  await ready('tools');
  assert.equal(await evaluate('sessionStorage.getItem("toy-harness.demo.v1.selected")'),
    JSON.parse(demoStore)['toy-harness.demo.v1.selected']);
  const beforeDemo = requests.length;
  await navigate('/html/index.html');
  await ready('chat');
  assert.equal(await text('#chat-stream'), demoChat);
  assert.equal(requests.slice(beforeDemo).some(({ url }) => new URL(url).pathname.startsWith('/api/')), false);
  assert.deepEqual(exceptions, []);
});

async function until(check, description, attempts = 100) {
  for (let i = 0; i < attempts; i++) {
    const value = await check();
    if (value) return value;
    await sleep(50);
  }
  assert.fail(`Timed out: ${description}`);
}

async function browser(t, executable) {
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

test('browser: workspace history, task ownership, settings keyboard, responsive pages and tab isolation', {
  timeout: 45_000,
}, async (t) => {
  assert.equal(typeof WebSocket, 'function', 'Browser acceptance requires Node.js 22+');
  const executable = browserExecutable();
  const asset = /^\/(?:html\/[a-z]+\.html|css\/[a-z]+\.css|js\/[a-z-]+\.js)$/;
  const server = createServer(async (req, res) => {
    try {
      const { pathname } = new URL(req.url, 'http://127.0.0.1');
      if (req.method !== 'GET' || !asset.test(pathname)) throw new Error('Not a static asset');
      const body = await readFile(new URL(pathname.slice(1), root));
      res.writeHead(200, { 'Content-Type': `${mime[pathname.split('.').at(-1)]}; charset=utf-8` }).end(body);
    } catch { res.writeHead(404).end(); }
  }).listen(0, '127.0.0.1');
  t.after(() => { server.close(); server.closeAllConnections(); });
  await once(server, 'listening');
  const origin = `http://127.0.0.1:${server.address().port}`;
  const { tab, exceptions, requests } = await browser(t, executable);

  const client = (run) => {
    const evaluate = (expression) => evaluateIn(run, expression);
    const ready = (page) => until(() => evaluate(`location.pathname === '/html/${page}.html' &&
      document.querySelector('#page:not([hidden])[aria-busy="false"]') !== null`), `${page} renders`);
    const open = async (page) => { await run('Page.navigate', { url: `${origin}/html/${page}.html` }); await ready(page); };
    const go = async (page) => {
      await click(page === 'index' ? '#session-history a[aria-current]' : page === 'settings' ? '.sidebar-foot'
        : `.task-nav a[href*="/${page}.html?"]`);
      await ready(page);
    };
    const click = (selector) => until(() => evaluate(`{
      const target = document.querySelector(${JSON.stringify(selector)});
      if (target && !target.disabled) target.click();
      !!target && !target.disabled;
    }`), `click ${selector}`);
    const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
    const waitText = (selector, value) => until(async () => (await text(selector)).includes(value), value);
    const selected = () => evaluate('document.querySelector("#session-select").value');
    const opened = (id) => until(() => evaluate(`document.querySelector('#page[data-page="chat"]:not([hidden])[aria-busy="false"]') &&
      new URLSearchParams(location.search).get('session') === ${JSON.stringify(id)} &&
      document.querySelector('#session-history [aria-current="page"]')?.dataset.sessionId === ${JSON.stringify(id)}`), `chat ${id}`);
    const chat = async (id) => { await click(`#session-history [data-session-id="${id}"]`); await opened(id); };
    return { run, evaluate, ready, open, go, click, text, waitText, selected, opened, chat };
  };
  const main = client(await tab());
  const targets = {
    index: ['#chat-stream', '工作区'], approvals: ['#approval-list', '待决定'], sessions: ['#session-list', '便笺更新'],
    subagents: ['#subagent-results', '已汇总'], tasks: ['#operation-list', 'demo_note'], tools: ['#tool-list', 'demo_note'],
    audit: ['#audit-list', '创建会话'], settings: ['#runtime-config', '8080'],
  };
  for (const [page, [selector, expected]] of Object.entries(targets)) {
    await main.open(page);
    assert.ok((await main.text(selector)).includes(expected), `${page}: ${await main.text(selector)}`);
    assert.deepEqual(await main.evaluate('[...document.styleSheets].map(s => new URL(s.href).pathname)'), [`/css/${page}.css`]);
    assert.equal(await main.evaluate('new URL(document.styleSheets[0].cssRules[0].styleSheet.href).pathname'), '/css/sidebar.css');
    assert.deepEqual(await main.evaluate(`[...document.querySelector('.sidebar').children].map(el => el.className)`),
      ['brand', 'button primary new-link', 'nav-label', 'sidebar-search', 'history-nav', 'task-nav', 'sidebar-foot']);
    assert.equal(await main.evaluate('document.querySelector(".task-nav a:first-child").textContent.includes("操作队列")'), true);
    assert.equal(await main.evaluate('document.querySelector(".task-nav a:nth-child(2)").textContent.includes("审批队列")'), true);
    assert.equal(await main.text('.nav-label'), '工作区');
    // The workspace search sits visually under the "工作区" title and before the
    // scrolling history list, matching the markup and Tab order.
    const boxes = await main.evaluate(`{
      const box = (selector) => document.querySelector(selector).getBoundingClientRect();
      const label = box('.nav-label');
      const search = box('.sidebar-search');
      const history = box('#session-history');
      ({ labelBottom: label.bottom, labelLeft: label.left, searchTop: search.top,
        searchLeft: search.left, historyTop: history.top });
    }`);
    assert.ok(boxes.searchTop >= boxes.labelBottom, `${page}: search below the workspace title`);
    assert.ok(boxes.searchTop <= boxes.historyTop, `${page}: search above the history list`);
    assert.ok(Math.abs(boxes.searchLeft - boxes.labelLeft) <= 8, `${page}: search aligned with the title`);
    assert.deepEqual(await main.evaluate(`[...document.querySelectorAll('.sidebar [aria-current="page"]')]
      .map(link => new URL(link.href).pathname)`), [`/html/${page}.html`]);
    assert.equal(await main.evaluate(`[...document.querySelectorAll('.sidebar a')].every(link => {
      const url = new URL(link.href);
      return url.origin === location.origin && url.searchParams.has('session');
    })`), true);
    await main.run('Emulation.setDeviceMetricsOverride', { width: 320, height: 820, deviceScaleFactor: 1, mobile: false });
    assert.equal(await main.evaluate('document.documentElement.scrollWidth <= innerWidth'), true, `${page} fits at 320px`);
    assert.equal(await main.evaluate('document.querySelector(".sidebar-foot").checkVisibility()'), true);
    await main.run('Emulation.clearDeviceMetricsOverride');
  }

  const filter = (selector, value, event = 'input') => main.evaluate(`{
    const field = document.querySelector(${JSON.stringify(selector)});
    field.value = ${JSON.stringify(value)}; field.dispatchEvent(new Event(${JSON.stringify(event)}));
  }`);
  await main.open('tasks');
  assert.ok(await main.evaluate('document.querySelectorAll("#operation-list > article[data-operation-id]").length > 0'));
  assert.match(await main.text('#operation-list'), /事件：|审批：|进度：|子代理：/);
  await filter('#operation-scope', 'current', 'change');
  assert.ok(await main.evaluate('document.querySelectorAll("#operation-list > article").length > 0'));
  await filter('#operation-search', '不会匹配的操作');
  await until(() => main.evaluate('document.querySelectorAll("#operation-list > article[data-operation-id]").length === 0'), 'operation queue filter');

  await main.open('index');
  assert.equal(await main.evaluate('document.querySelector("#events-title") === null && document.querySelector("#event-filter") === null'), true);
  assert.equal(await main.evaluate('document.querySelectorAll("#event-stream [data-event]").length'), 0);
  assert.match(await main.text('#operation-stream'), /子代理：|已汇总/);
  await main.evaluate('document.querySelector("#operation-stream details")?.setAttribute("open", "")');
  assert.match(await main.text('#operation-stream'), /subagent_finished/);
  const operationLink = await main.evaluate('document.querySelector("#operation-stream [data-operation-id] a").href');
  assert.match(operationLink, /(?:tasks|approvals)\.html\?session=[^&]+&operation=[^#]+/);
  await main.evaluate('document.querySelector("#operation-stream [data-operation-id] a").click()');
  await until(() => main.evaluate('location.pathname.endsWith("/tasks.html") || location.pathname.endsWith("/approvals.html")'), 'operation link navigation');
  await main.ready(new URL(await main.evaluate('location.href')).pathname.endsWith('/tasks.html') ? 'tasks' : 'approvals');
  assert.ok(await main.evaluate('new URLSearchParams(location.search).has("session")'));
  assert.ok(await main.evaluate('new URLSearchParams(location.search).has("operation")'));
  assert.equal(await main.evaluate(`{
    const params = new URLSearchParams(location.search);
    const operation = params.get('operation');
    const session = params.get('session');
    [...document.querySelectorAll('[data-operation-id], [data-session-id]')]
      .filter((row) => row.dataset.operationId === operation && row.dataset.sessionId === session).length;
  }`), 1);
  await main.open('index');

  const [first, selected, interrupted] = await main.evaluate('[...document.querySelector("#session-select").options].map(o => o.value)');
  const key = (key, code, windowsVirtualKeyCode) => main.run('Input.dispatchKeyEvent', { type: 'rawKeyDown', key, code, windowsVirtualKeyCode });
  await main.go('tools');
  await main.go('settings');
  await main.evaluate('document.querySelector("#llm-tab").focus()');
  await key('ArrowRight', 'ArrowRight', 39);
  assert.equal(await main.evaluate('document.activeElement.id === "runtime-tab" && !document.querySelector("#runtime-panel").hidden && document.querySelector("#llm-panel").hidden'), true);
  await key('Home', 'Home', 36);
  assert.equal(await main.evaluate('document.activeElement.id === "llm-tab" && !document.querySelector("#llm-panel").hidden'), true);
  await key('End', 'End', 35);
  await key('Tab', 'Tab', 9);
  assert.equal(await main.evaluate('document.activeElement.id'), 'runtime-panel');
  await main.go('sessions');
  assert.equal(await main.evaluate('document.querySelectorAll("#session-list > tr").length'), 3);
  await filter('#session-filter', 'open', 'change');
  assert.match(await main.text('#session-list'), /中断恢复示例/);
  assert.doesNotMatch(await main.text('#session-list'), /便笺更新/);
  await filter('#session-search', 'not found');
  assert.equal(await main.evaluate('document.querySelectorAll("#session-search-results .search-result").length'), 0);
  await main.go('tools');
  await filter('#tool-search', 'demo_note');
  assert.equal(await main.evaluate('document.querySelectorAll("#tool-list > tr").length'), 1);
  assert.doesNotMatch(await main.text('#tool-list'), /demo_read/);
  await main.go('audit');
  await filter('#audit-scope', 'all', 'change');
  await main.waitText('#audit-list', '启动子代理');
  await filter('#audit-action', 'session_created', 'change');
  assert.equal(await main.evaluate('document.querySelectorAll("#audit-list > tr").length'), 3);
  await filter('#audit-search', '便笺更新');
  assert.equal(await main.evaluate('document.querySelectorAll("#audit-list > tr").length'), 1);

  await main.click('.new-link');
  await main.ready('sessions');
  await until(() => main.evaluate('document.activeElement.id === "new-session"'), 'create form focused');
  await main.evaluate(`document.querySelector('#new-session').value = '浏览器新会话'; document.querySelector('#new-session-form').requestSubmit()`);
  await main.ready('index');
  await main.waitText('#chat-stream', '空会话');
  const created = await main.selected();
  await main.opened(created);
  assert.equal(await main.evaluate('document.querySelector("#session-history a").dataset.sessionId'), created);
  const createdUrl = await main.evaluate('document.querySelector("#session-history a[aria-current]").href');
  await main.evaluate(`document.querySelector('#message').value = '只在新会话'; document.querySelector('#send').click()`);
  await main.waitText('#chat-stream', '收到这条演示消息');
  // In-session search filters the rendered turns only: the stream never grows
  // a second list of duplicate jump links above the conversation.
  const replyCount = () => main.evaluate('(document.querySelector("#chat-stream").textContent.match(/这是本地固定规则回复/g) ?? []).length');
  const prompts = ['胶囊搜索 第一轮', '胶囊搜索 第二轮', '无关轮次'];
  for (const [index, prompt] of prompts.entries()) {
    await main.evaluate(`{ document.querySelector('#message').value = ${JSON.stringify(prompt)}; document.querySelector('#send').click(); }`);
    await until(async () => (await replyCount()) === index + 2, `demo reply for ${prompt}`);
  }
  const messageCount = () => main.evaluate('document.querySelectorAll("#chat-stream > article").length');
  assert.equal(await messageCount(), 8);
  await filter('#conversation-search', '胶囊搜索');
  await until(async () => (await messageCount()) === 4, 'conversation search filters rendered messages');
  assert.doesNotMatch(await main.text('#chat-stream'), /只在新会话|无关轮次/);
  assert.equal(await main.evaluate('document.querySelectorAll("#conversation-results a").length'), 0);
  assert.equal(await main.evaluate(`document.querySelectorAll("#chat-stream article[id^='message-']").length`), 4);
  assert.match(await main.text('#conversation-results'), /4 条匹配消息/);
  await filter('#conversation-search', '');
  await until(async () => (await messageCount()) === 8, 'clearing the conversation search restores every turn');
  assert.equal(await main.text('#conversation-results'), '');
  await main.chat(first);
  assert.doesNotMatch(await main.text('#chat-stream'), /只在新会话/);
  await main.evaluate('history.back(); true');
  await main.opened(created);
  await main.waitText('#chat-stream', '只在新会话');
  await main.evaluate('history.forward(); true');
  await main.opened(first);

  const assertScope = async (scope, rows, nodeType = 'article') => {
    const read = () => main.evaluate(`[...document.querySelectorAll('${rows} > ${nodeType}')].flatMap(row => {
      const owner = row.dataset.sessionId ?? new URL(row.querySelector('a[href*="session="]')?.href ?? location.href).searchParams.get('session');
      const stamp = row.dataset.createdAt ?? Date.parse(row.querySelector('time')?.dateTime) / 1000;
      return Number.isFinite(Number(stamp)) ? [[owner, Number(stamp)]] : [];
    })`);
    assert.equal(await main.evaluate(`document.querySelector('${scope}').value`), 'all');
    const all = await read();
    assert.ok(new Set(all.map(([id]) => id)).size > 1);
    assert.deepEqual(all, [...all].sort((a, b) => b[1] - a[1]));
    await filter(scope, 'current', 'change');
    assert.deepEqual(await read(), all.filter(([id]) => id === first));
    await filter('#session-select', selected, 'change');
    await until(async () => JSON.stringify(await read()) === JSON.stringify(all.filter(([id]) => id === selected)), 'scope follows selected session');
    await main.evaluate('history.back(); true');
    await until(async () => await main.selected() === first &&
      JSON.stringify(await read()) === JSON.stringify(all.filter(([id]) => id === first)), 'back restores scope owner');
    await filter(scope, 'all', 'change');
  };
  await main.go('subagents');
  await assertScope('#subagent-scope', '#subagent-list');
  await main.click(`#subagent-list [data-session-id="${interrupted}"] button`);
  assert.match(await main.text('#subagent-detail'), /中断恢复示例/);
  await main.go('audit');
  await assertScope('#audit-scope', '#audit-list', 'tr');

  await main.chat(created);
  await main.evaluate(`document.querySelector('#message').value = '第二个审批'; document.querySelector('#write').click()`);
  await main.waitText('#chat-stream', '第二个审批');
  await main.chat(first);
  await main.go('approvals');
  await assertScope('#approval-scope', '#approval-list');
  await main.waitText('#approval-list', '待决定');
  const review = `#approval-list [data-session-id="${selected}"] button`;
  await main.click(review);
  assert.equal(await main.evaluate('document.querySelector("dialog").open'), true);
  assert.match(await main.text('#dialog-body'), /便笺更新/);
  assert.equal(await main.evaluate('document.activeElement.id'), 'dialog-close');
  await main.run('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Tab', code: 'Tab', modifiers: 8, windowsVirtualKeyCode: 9 });
  assert.equal(await main.evaluate('document.activeElement.matches("#dialog-actions .primary")'), true);
  await main.run('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  await until(() => main.evaluate('!document.querySelector("dialog").open && document.activeElement.matches("#approval-list button")'), 'Escape restores focus');
  await main.click(review);
  await main.click('dialog button.primary');
  await main.waitText('#approval-list', '已批准');
  await main.open('checkpoints');
  await assertScope('#checkpoint-scope', '#checkpoint-list');
  assert.match(await main.text('#note'), /便笺/);
  assert.match(await main.text('#checkpoint-list'), /更新便笺前/);
  const point = await main.evaluate(`[...document.querySelector('#rollback-target').options].find(option => option.value.startsWith('${selected}:')).value`);
  await filter('#rollback-target', point, 'change');
  assert.equal(await main.evaluate('document.querySelector("#rollback-review").disabled'), true);
  assert.equal(await main.evaluate('document.querySelector("#rollback-blocked").hidden'), false);
  await main.go('approvals');
  assert.equal(await main.selected(), first);
  await main.click(`#approval-list [data-session-id="${selected}"] [data-focus^="resume:"]`);
  await until(() => main.evaluate(`!document.querySelector('#approval-list [data-session-id="${selected}"] [data-focus^="resume:"]')`), 'approval owner resumed');
  await main.run('Page.navigate', { url: `${origin}/html/sessions.html?session=${encodeURIComponent(selected)}` });
  await main.ready('sessions');
  await main.evaluate('document.querySelector("#checkpoint-rollback").scrollIntoView()');
  assert.match(await main.text('#note'), /便笺/);
  await filter('#rollback-target', point, 'change');
  await main.click('#rollback-review');
  assert.match(await main.text('#dialog-body'), /便笺更新/);
  await main.click('dialog button.danger');
  await main.waitText('#rollback-result', '最近一次回滚');
  assert.match(await main.text('#rollback-result'), /便笺更新/);
  assert.match(await main.text('#note'), /初始版本/);
  await main.chat(selected);
  assert.match(await main.text('#chat-stream'), /便笺已在演示内存中更新/);
  await main.run('Page.navigate', { url: `${origin}/html/sessions.html?session=${encodeURIComponent(selected)}` });
  await main.ready('sessions');
  await main.evaluate('document.querySelector("#checkpoint-rollback").scrollIntoView()');
  assert.match(await main.text('#note'), /初始版本/);
  await main.go('index');
  for (let i = 0; i < 3; i++) {
    await main.evaluate(`document.querySelector('#message').value = '裁剪测试 ${i}'; document.querySelector('#send').click()`);
    await main.waitText('#chat-stream', `收到这条演示消息：\n裁剪测试 ${i}`);
  }
  await main.open('sessions');
  await main.evaluate('document.querySelector("#context").scrollIntoView()');
  const summary = await main.evaluate(`Object.fromEntries([...document.querySelectorAll('#context-summary dt')]
    .map(dt => [dt.textContent, dt.nextElementSibling.textContent]))`);
  assert.equal(summary['剔除历史条数'], '3');
  const tail = JSON.parse(await main.text('#context-messages'));
  assert.equal(tail.length, 7);
  assert.ok(!tail.some((message) => message.role === 'tool' || message.tool_calls));
  await main.open('sessions');
  await main.evaluate('document.querySelector("#checkpoint-rollback").scrollIntoView()');
  await main.evaluate('window.beforeReload = true');
  await main.run('Page.reload');
  await until(() => main.evaluate('!window.beforeReload'), 'new document after reload');
  await main.waitText('#rollback-result', '最近一次回滚');
  assert.match(await main.text('#note'), /初始版本/);

  await main.evaluate(`document.querySelector('#session-select').selectedIndex = 0;
    document.querySelector('#session-select').dispatchEvent(new Event('change'));`);
  await until(async () => await main.selected() === first && await main.evaluate('document.querySelector("#page").getAttribute("aria-busy") === "false"'), 'first checkpoint session');
  await filter('#checkpoint-scope', 'current', 'change');
  await main.waitText('#checkpoint-list', '巡检完成 · 初始检查点');
  assert.doesNotMatch(await main.text('#checkpoint-list'), /更新便笺前/);
  assert.match(await main.text('#rollback-result'), /尚未回滚/);
  await main.go('approvals');
  await filter('#approval-scope', 'current', 'change');
  assert.match(await main.text('#approval-list'), /没有符合/);
  const other = client(await tab());
  await other.open('approvals');
  await other.waitText('#approval-list', '待决定');
  assert.doesNotMatch(await other.text('#session-history'), /浏览器新会话/);
  assert.equal(await main.evaluate('document.querySelector("#session-select").selectedIndex'), 0);
  await other.click('.new-link');
  await other.ready('sessions');
  await other.evaluate(`document.querySelector('#new-session').value = '独立标签页新会话'; document.querySelector('#new-session-form').requestSubmit()`);
  await other.ready('index');
  const otherCreated = await other.selected();
  await other.opened(otherCreated);
  const otherUrl = await other.evaluate('document.querySelector("#session-history a[aria-current]").href');

  await other.run('Page.navigate', { url: createdUrl });
  await other.waitText('#error', '找不到链接中的会话');
  await main.run('Page.navigate', { url: otherUrl });
  await main.waitText('#error', '找不到链接中的会话');
  await main.run('Page.navigate', { url: createdUrl });
  await main.opened(created);
  await main.waitText('#chat-stream', '只在新会话');
  await other.run('Page.navigate', { url: otherUrl });
  await other.opened(otherCreated);
  await other.waitText('#chat-stream', '空会话');

  await other.chat(interrupted);
  await other.run('Page.navigate', { url: `${origin}/html/sessions.html?session=${encodeURIComponent(interrupted)}` });
  await other.ready('sessions');
  await other.evaluate('document.querySelector("#context").scrollIntoView()');
  await other.waitText('#context-session', '中断恢复示例');
  await other.click('[data-focus="resume"]');
  await other.waitText('#turn-summary', '已完成');
  await other.go('index');
  assert.match(await other.text('#chat-stream'), /已恢复这条未完成的演示轮次/);

  const layout = client(await tab());
  const measure = () => layout.evaluate(`{
    const history = document.querySelector('#session-history');
    const sidebar = history.parentElement;
    const bounds = sidebar.getBoundingClientRect();
    ({ count: history.children.length, height: history.getBoundingClientRect().height,
      scrollHeight: history.scrollHeight, clientHeight: history.clientHeight,
      taskTop: sidebar.querySelector('.task-nav').getBoundingClientRect().top - bounds.top,
      settingsBottom: sidebar.querySelector('.sidebar-foot').getBoundingClientRect().bottom - bounds.top,
      sidebarHeights: [sidebar.scrollHeight, sidebar.clientHeight],
      sidebarWidths: [sidebar.scrollWidth, sidebar.clientWidth],
      listWidths: [history.scrollWidth, history.clientWidth],
      pageWidths: [document.documentElement.scrollWidth, innerWidth],
      separateFromMain: bounds.right <= document.querySelector('main').getBoundingClientRect().left ||
        bounds.bottom <= document.querySelector('main').getBoundingClientRect().top });
  }`);
  const viewports = [[1280, 720], [1280, 960], [320, 820], [1280, 360], [320, 240]];
  const setLayoutViewport = (width, height) => layout.run('Emulation.setDeviceMetricsOverride', {
    width, height, deviceScaleFactor: 1, mobile: false,
  });
  const measureViewports = async () => {
    const samples = [];
    for (const viewport of viewports) {
      await setLayoutViewport(...viewport);
      samples.push(await measure());
    }
    return samples;
  };
  await layout.open('tools');
  const few = await measureViewports();
  await layout.evaluate('sessionStorage.setItem("toy-harness.demo.v1.state", JSON.stringify({ sessions: [] }))');
  await layout.run('Page.navigate', { url: `${origin}/html/tools.html?layout=empty` });
  await until(() => layout.evaluate(`location.search === '?layout=empty' &&
    !document.querySelector('#page')?.hidden && document.querySelector('#session-history')?.children.length === 0`), 'empty workspace renders');
  const empty = await measureViewports();
  await layout.evaluate(`import('/js/service.js').then(async ({ service }) => {
    for (let i = 0; i < 20; i++) await service.createSession('LongSessionName'.repeat(5) + i);
    location.replace('tools.html?layout=many');
  }); true`);
  await until(() => layout.evaluate(`new URLSearchParams(location.search).get('layout') === 'many' &&
    document.querySelector('#session-history')?.children.length === 20`), 'populated workspace renders');
  const many = await measureViewports();
  for (const [i, crowded] of many.entries()) {
    const viewport = viewports[i].join('×');
    const short = i >= 3;
    assert.deepEqual([empty[i].count, few[i].count, crowded.count], [0, 3, 20], viewport);
    assert.ok(few[i].height > 0, viewport);
    for (const sample of [empty[i], few[i], crowded]) {
      assert.equal(sample.height, few[i].height, viewport);
      assert.equal(sample.taskTop, few[i].taskTop, viewport);
      assert.equal(sample.settingsBottom, few[i].settingsBottom, viewport);
      assert.equal(sample.sidebarHeights[0] > sample.sidebarHeights[1], short, viewport);
      assert.ok(sample.separateFromMain, viewport);
      for (const [scrollWidth, clientWidth] of [sample.listWidths, sample.sidebarWidths, sample.pageWidths]) {
        assert.ok(scrollWidth <= clientWidth, `${viewport}: ${JSON.stringify(sample)}`);
      }
    }
    assert.ok(crowded.scrollHeight > crowded.clientHeight, viewport);
    if (short) continue;

    await setLayoutViewport(...viewports[i]);
    const point = await layout.evaluate(`{
      window.scrollTo(0, 0);
      const history = document.querySelector('#session-history');
      history.scrollTop = 0;
      const { left, top, width, height } = history.getBoundingClientRect();
      const x = left + width / 2;
      const y = top + height / 2;
      ({ x, y, hitsHistory: history.contains(document.elementFromPoint(x, y)) });
    }`);
    assert.equal(point.hitsHistory, true, `wheel point hits the history list at ${viewport}`);
    await layout.run('Input.dispatchMouseEvent', { type: 'mouseWheel', x: point.x, y: point.y, deltaX: 0, deltaY: 120 });
    await until(() => layout.evaluate('document.querySelector("#session-history").scrollTop > 0'), `history scrolls at ${viewport}`);
    assert.deepEqual(await layout.evaluate('[scrollY, document.querySelector(".sidebar").scrollTop]'), [0, 0], viewport);
  }
  assert.equal(many[1].height - many[0].height, viewports[1][1] - viewports[0][1]);
  assert.equal(many[1].taskTop - many[0].taskTop, many[1].height - many[0].height);
  assert.equal(many[1].settingsBottom - many[0].settingsBottom, many[1].height - many[0].height);

  await setLayoutViewport(...viewports.at(-1));
  const layoutKey = async (key, windowsVirtualKeyCode) => {
    for (const type of ['rawKeyDown', 'keyUp']) {
      await layout.run('Input.dispatchKeyEvent', { type, key, code: key, windowsVirtualKeyCode });
    }
  };
  const assertFocusedAndReachable = async (selector) => {
    assert.equal(await layout.evaluate(`{
      const target = document.activeElement;
      const { x, y, width, height } = target.getBoundingClientRect();
      target.matches(${JSON.stringify(selector)}) &&
        target.contains(document.elementFromPoint(x + width / 2, y + height / 2));
    }`), true, `${selector} is focused and visible at ${viewports.at(-1).join('×')}`);
  };
  const last = await layout.evaluate(`{
    const history = document.querySelector('#session-history');
    document.querySelector('.new-link').focus();
    history.scrollTop = 0;
    history.lastElementChild.dataset.sessionId;
  }`);
  assert.equal(await layout.evaluate(`{
    const history = document.querySelector('#session-history');
    history.lastElementChild.getBoundingClientRect().top >= history.getBoundingClientRect().bottom;
  }`), true);
  for (let i = 0; i < 21; i++) {
    await layoutKey('Tab', 9);
    if (await layout.evaluate(`document.activeElement.dataset.sessionId === ${JSON.stringify(last)}`)) break;
  }
  assert.equal(await layout.evaluate(`{
    const history = document.querySelector('#session-history');
    document.activeElement === history.lastElementChild && history.scrollTop > 0 &&
      document.activeElement.getBoundingClientRect().top < history.getBoundingClientRect().bottom;
  }`), true);
  await assertFocusedAndReachable('#session-history a:last-child');
  await layoutKey('Enter', 13);
  await layout.opened(last);
  // Markup order is the Tab order: the workspace search field comes right after
  // "工作区" and before the history links, then the task navigation.
  await layout.evaluate('document.querySelector(".new-link").focus()');
  await layoutKey('Tab', 9);
  await assertFocusedAndReachable('#global-search');
  await layoutKey('Tab', 9);
  await assertFocusedAndReachable('#session-history a:first-child');
  await layout.evaluate('document.querySelector("#session-history a:last-child").focus()');
  const taskCount = await layout.evaluate('document.querySelector(".task-nav").children.length');
  for (let i = 1; i <= taskCount; i++) {
    await layoutKey('Tab', 9);
    await assertFocusedAndReachable(`.task-nav a:nth-child(${i})`);
  }
  assert.ok(await layout.evaluate('document.querySelector(".sidebar").scrollTop > 0'));
  await layoutKey('Enter', 13);
  await layout.open('sessions');
  assert.equal(await layout.selected(), last);

  await layout.evaluate('document.querySelector(".task-nav a:last-child").focus()');
  await layoutKey('Tab', 9);
  await assertFocusedAndReachable('.sidebar-foot');
  await layoutKey('Enter', 13);
  await layout.ready('settings');
  assert.equal(await layout.selected(), last);

  await layout.evaluate('document.querySelector("#skip").focus()');
  await layoutKey('Tab', 9);
  await assertFocusedAndReachable('.new-link');
  await layoutKey('Enter', 13);
  await layout.ready('sessions');
  await until(() => layout.evaluate('location.hash === "#new-session" && document.activeElement.id === "new-session"'), 'short viewport create form focused');
  assert.equal(await layout.selected(), last);

  assert.deepEqual(exceptions, []);
  assert.ok(requests.length > 9);
  for (const path of ['/html/sidebar.html', '/css/sidebar.css']) {
    assert.ok(requests.some(({ url }) => url === `${origin}${path}`), `${path} loaded from the static server`);
  }
  for (const { url, method } of requests) {
    if (url.startsWith('data:') || url === 'about:blank') continue;
    assert.equal(new URL(url).origin, origin, url);
    assert.equal(method, 'GET', url);
    assert.match(new URL(url).pathname, asset, url);
  }
});