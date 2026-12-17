/**
 * Real-LLM Chromium Browser E2E Suite (opt-in, NOT part of offline CI).
 *
 * Reads PROVIDER / MODEL / BASE_URL / OPENAI_API_KEY from process env or the
 * local gitignored `.env` file (never hardcoded in the repository).
 *
 * Run via:
 *   powershell -NoProfile -File scripts/run-live-e2e.ps1
 *   powershell -NoProfile -File scripts/run-live-e2e.ps1 -Provider openai
 */
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { once } from 'node:events';
import { mkdir, mkdtemp, open, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';

const repo = fileURLToPath(new URL('../..', import.meta.url));
const BROWSER_ENV = 'TOY_HARNESS_BROWSER';
const POLL_INTERVAL_MS = 150;
const COMMAND_TIMEOUT_MS = 90_000;

function parseDotEnv(text) {
  const result = {};
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    let value = line.slice(eq + 1).trim();
    if ((value.startsWith('"') && value.endsWith('"'))
        || (value.startsWith("'") && value.endsWith("'"))) {
      value = value.slice(1, -1);
    }
    result[key] = value;
  }
  return result;
}

async function resolveLiveConfig() {
  const envPath = join(repo, '.env');
  const fileValues = existsSync(envPath) ? parseDotEnv(await readFile(envPath, 'utf8')) : {};
  const merged = { ...fileValues, ...process.env };
  const target = (process.env.TOY_HARNESS_LIVE_PROVIDER || merged.PROVIDER || 'deepseek').trim();
  let provider = target;
  let model = (process.env.TOY_HARNESS_LIVE_MODEL || '').trim();
  let apiKey = (process.env.TOY_HARNESS_LIVE_API_KEY || '').trim();
  const baseUrl = (process.env.TOY_HARNESS_LIVE_BASE_URL || merged.BASE_URL || '').trim();

  if (target === 'openai') {
    model ||= (merged.PROVIDER === 'openai' ? merged.MODEL : '') || 'gpt-5.6-sol';
    apiKey ||= merged.TA_OPENAI_API_KEY || merged.OPENAI_API_KEY || '';
  } else {
    provider = target || 'deepseek';
    model ||= merged.MODEL || 'deepseek-flash';
    apiKey ||= merged.DEEPSEEK_API_KEY || merged.OPENAI_API_KEY || '';
  }

  if (!apiKey || !baseUrl) {
    throw new Error(
      'Missing live LLM credentials. Configure BASE_URL and OPENAI_API_KEY in local .env '
      + '(gitignored) or set TOY_HARNESS_LIVE_BASE_URL / TOY_HARNESS_LIVE_API_KEY.'
    );
  }
  return { provider, model, baseUrl, apiKey };
}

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
  return (env.PATH || '').split(delimiter).filter(Boolean).flatMap((dir) => names.map((n) => join(dir, n)));
}

function resolveBrowser(env = process.env) {
  const configured = (env[BROWSER_ENV] || '').trim();
  if (configured) {
    if (existsSync(configured)) return configured;
    throw new Error(`${BROWSER_ENV} does not exist: ${configured}`);
  }
  const found = defaultBrowserPaths(env).find((p) => existsSync(p));
  if (found) return found;
  throw new Error(`No Chromium-family browser found; set ${BROWSER_ENV}`);
}

function pythonLauncher() {
  const venv = join(repo, '.venv', process.platform === 'win32' ? 'Scripts' : 'bin',
    process.platform === 'win32' ? 'python.exe' : 'python');
  if (existsSync(venv)) return { command: venv, args: ['-m'] };
  const uv = spawnSync('uv', ['--version'], { stdio: 'ignore' });
  if (uv.status === 0) return { command: 'uv', args: ['run', '--no-sync', 'python', '-m'] };
  throw new Error('Project .venv or uv is required. Run `uv sync --locked` first.');
}

async function until(check, description, timeoutMs = 120_000) {
  const deadline = Date.now() + timeoutMs;
  let lastError;
  while (Date.now() < deadline) {
    try {
      const value = await check();
      if (value) return value;
      lastError = undefined;
    } catch (err) {
      lastError = err;
    }
    await sleep(POLL_INTERVAL_MS);
  }
  throw lastError ?? new Error(`Timed out waiting for ${description}`);
}

async function startLiveServer(t, liveConfig) {
  const reservation = createServer().listen(0, '127.0.0.1');
  await once(reservation, 'listening');
  const port = reservation.address().port;
  await new Promise((resolve) => reservation.close(resolve));

  const temp = await mkdtemp(join(tmpdir(), 'toy-harness-live-'));
  const workspace = join(temp, 'workspace');
  const database = join(temp, 'live.db');
  const providerEnvFile = join(temp, 'provider.env');
  const logPath = join(temp, 'server.log');
  await mkdir(workspace);
  await writeFile(join(workspace, 'secret-code.txt'), 'HARNESS-LIVE-7319\n', 'utf8');
  await writeFile(join(workspace, 'subtask-info.txt'), 'SUBAGENT-LIVE-4820\n', 'utf8');
  await writeFile(providerEnvFile, [
    `PROVIDER=${liveConfig.provider}`,
    `MODEL=${liveConfig.model}`,
    `BASE_URL=${liveConfig.baseUrl}`,
    `OPENAI_API_KEY=${liveConfig.apiKey}`,
  ].join('\n') + '\n', 'utf8');

  const { command, args } = pythonLauncher();
  const childEnv = { ...process.env };
  for (const key of ['PROVIDER', 'MODEL', 'BASE_URL', 'OPENAI_API_KEY', 'DEEPSEEK_API_KEY',
    'ANTHROPIC_API_KEY', 'MODEL_PROFILES']) {
    delete childEnv[key];
  }
  const log = await open(logPath, 'w');
  const server = spawn(command, [
    ...args, 'app.web',
    '--workspace', workspace,
    '--port', String(port),
    '--provider-env-file', providerEnvFile,
    '--database', database,
  ], { cwd: repo, env: childEnv, stdio: ['ignore', log.fd, log.fd] });
  await log.close();

  const stop = async () => {
    if (server.pid && server.exitCode == null && server.signalCode == null) {
      const exited = once(server, 'exit').catch(() => undefined);
      if (process.platform === 'win32') {
        const killer = spawn('taskkill.exe', ['/pid', String(server.pid), '/t', '/f'], { stdio: 'ignore' });
        await once(killer, 'exit').catch(() => undefined);
      }
      if (server.exitCode == null && server.signalCode == null) server.kill();
      await Promise.race([exited, sleep(10_000)]);
    }
  };
  t.after(async () => {
    await stop();
    await rm(temp, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  });

  const origin = `http://127.0.0.1:${port}`;
  try {
    await until(async () => {
      if (server.exitCode != null) throw new Error(`Server exited (${server.exitCode})`);
      return (await fetch(`${origin}/api/runtime`).catch(() => null))?.ok;
    }, 'live Web server startup', 60_000);
  } catch (err) {
    const tail = (await readFile(logPath, 'utf8')).trim().split(/\r?\n/).slice(-10).join('\n');
    throw new Error(`${err.message}\n${tail}`);
  }
  return { origin, workspace, database, stop };
}

async function launchBrowser(t, executable) {
  const profile = await mkdtemp(join(tmpdir(), 'toy-harness-live-chrome-'));
  const chrome = spawn(executable, [
    '--headless=new', '--disable-gpu', '--no-sandbox',
    '--no-first-run', '--remote-debugging-port=0',
    `--user-data-dir=${profile}`, 'about:blank',
  ], { stdio: 'ignore' });

  const devToolsUrl = await until(async () => {
    if (chrome.exitCode != null) throw new Error(`Chrome exited (${chrome.exitCode})`);
    const raw = await readFile(join(profile, 'DevToolsActivePort'), 'utf8').catch(() => '');
    const [port, path] = raw.trim().split(/\r?\n/);
    return port && path ? `ws://127.0.0.1:${port}${path}` : null;
  }, 'DevToolsActivePort', 60_000);

  const socket = new WebSocket(devToolsUrl);
  await once(socket, 'open');
  let nextId = 0;
  const pending = new Map();
  const exceptions = [];
  socket.addEventListener('message', ({ data }) => {
    const msg = JSON.parse(String(data));
    if (msg.method === 'Runtime.exceptionThrown') {
      exceptions.push(msg.params?.exceptionDetails?.exception?.description
        ?? msg.params?.exceptionDetails?.text ?? 'exception');
    }
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject, timer } = pending.get(msg.id);
      clearTimeout(timer);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(`${msg.error.code}: ${msg.error.message}`));
      else resolve(msg.result);
    }
  });
  const send = (method, params = {}, sessionId = undefined) => new Promise((resolve, reject) => {
    const id = ++nextId;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`CDP timeout: ${method}`));
    }, COMMAND_TIMEOUT_MS);
    pending.set(id, { resolve, reject, timer });
    socket.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
  });

  t.after(async () => {
    try { await send('Browser.close'); } catch {}
    try { socket.close(); } catch {}
    if (chrome.pid && chrome.exitCode == null && chrome.signalCode == null) {
      if (process.platform === 'win32') {
        const killer = spawn('taskkill.exe', ['/pid', String(chrome.pid), '/t', '/f'], { stdio: 'ignore' });
        await once(killer, 'exit').catch(() => undefined);
      } else {
        chrome.kill();
      }
    }
    await rm(profile, { recursive: true, force: true, maxRetries: 8, retryDelay: 150 }).catch(() => {});
  });

  const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
  const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
  const run = (method, params = {}) => send(method, params, sessionId);
  await run('Page.enable');
  await run('Runtime.enable');
  const evaluate = async (expression) => {
    const { result, exceptionDetails } = await run('Runtime.evaluate', { expression, returnByValue: true });
    assert.ok(!exceptionDetails, exceptionDetails?.exception?.description);
    return result.value;
  };
  return { run, evaluate, exceptions };
}

test('live browser E2E: real LLM read_file, write approval + rollback, subagent delegation and token usage', {
  timeout: 300_000,
}, async (t) => {
  const live = await resolveLiveConfig();
  const { origin, workspace } = await startLiveServer(t, live);
  const { run, evaluate, exceptions } = await launchBrowser(t, resolveBrowser());
  const text = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ''`);
  const navigate = async (path, page) => {
    await run('Page.navigate', { url: new URL(path, origin).href });
    await until(() => evaluate(
      `Boolean(document.querySelector('#page[data-page="${page}"]:not([hidden])[aria-busy="false"]'))`
    ), page, 30_000);
  };
  const submitPrompt = async (prompt) => {
    await evaluate(`document.querySelector('#message').value = ${JSON.stringify(prompt)};
      document.querySelector('#composer').requestSubmit()`);
  };

  // Verify runtime reports real live mode (offline=false) and hides raw API key.
  const runtimeInfo = await (await fetch(`${origin}/api/runtime`)).json();
  assert.equal(runtimeInfo.provider_mode, 'configured');
  assert.doesNotMatch(JSON.stringify(runtimeInfo), new RegExp(live.apiKey.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));

  // --- Case 1: Real LLM read_file + persisted token usage ---
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await submitPrompt('请调用 read_file 工具读取 secret-code.txt，然后只回复里面的编号，不要输出其他文字。');
  await until(() => text('#chat-stream').then((v) => v.includes('HARNESS-LIVE-7319')),
    'real LLM read_file answer containing HARNESS-LIVE-7319', 90_000);
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'case 1 composer ready', 30_000);

  const readSessionId = await evaluate('document.querySelector("#session-history a")?.dataset.sessionId');
  assert.ok(readSessionId, 'live session created');
  const readCalls = await (await fetch(`${origin}/api/sessions/${readSessionId}/model-calls`)).json();
  assert.ok(readCalls.model_calls.length >= 2, `expected >=2 model calls (tool + answer), got ${readCalls.model_calls.length}`);
  const readTokens = readCalls.model_calls.reduce((sum, row) => sum + (row.total_tokens || 0), 0);
  assert.ok(readTokens > 0, 'real LLM calls recorded positive total_tokens');

  // --- Case 2: Real LLM write_file -> approval suspend -> approve -> disk write -> rollback ---
  await navigate('/html/tools.html?mode=web', 'tools');
  await evaluate(`document.querySelector('input[aria-label="write_file 工具开关"]').click()`);
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  const writtenPath = join(workspace, 'live-note.txt');
  assert.equal(existsSync(writtenPath), false);

  await submitPrompt('请立刻调用 write_file 工具创建文件 live-note.txt，内容严格为 LIVE-WRITE-OK（不加多余内容）。');
  await until(() => text('#chat-stream').then((v) => v.includes('等待审批')),
    'real LLM write_file waiting_approval', 90_000);
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'waiting turn settled', 30_000);
  assert.equal(existsSync(writtenPath), false, 'write_file must not execute before approval');

  let pendingApproval;
  await until(async () => {
    const data = await (await fetch(`${origin}/api/approvals?pending=1`)).json();
    pendingApproval = data.approvals.find((row) => row.tool_name === 'write_file');
    return Boolean(pendingApproval);
  }, 'pending write_file approval persisted in SQLite', 30_000);
  const writeSessionId = pendingApproval.session_id;

  await navigate(`/html/approvals.html?mode=web&session=${encodeURIComponent(writeSessionId)}`, 'approvals');
  const approvalSelector = `#approval-list [data-approval-id="${pendingApproval.id}"] [data-decision="approved"]`;
  await until(() => evaluate(`Boolean(document.querySelector(${JSON.stringify(approvalSelector)}))`), 'approval button', 30_000);
  await evaluate(`document.querySelector(${JSON.stringify(approvalSelector)}).click()`);
  await until(() => existsSync(writtenPath), 'live-note.txt written after approval', 90_000);
  assert.match(await readFile(writtenPath, 'utf8'), /LIVE-WRITE-OK/);
  // Wait for approvals.html to finish resumeRun + commitOutcome + refresh() before navigating away.
  await until(() => evaluate(
    `document.querySelectorAll('#approval-list [data-status="pending"]').length === 0`
    + ` && Boolean(document.querySelector('#approval-list [data-approval-id="${pendingApproval.id}"][data-status="approved"]'))`
  ), 'approvals UI committed resumed real LLM outcome', 90_000);

  // Roll back the real file via Checkpoints UI and verify cleanup + audit log.
  await navigate(`/html/checkpoints.html?mode=web&session=${encodeURIComponent(writeSessionId)}`, 'checkpoints');
  await until(() => evaluate('Boolean(document.querySelector("#checkpoint-list button[data-checkpoint-id]"))'),
    'auto pre-write checkpoint visible', 30_000);
  await evaluate('document.querySelector("#checkpoint-list button[data-checkpoint-id]").click()');
  await until(() => evaluate('Boolean(document.querySelector("#rollback-review")) && !document.querySelector("#rollback-review").disabled'),
    'rollback preview ready', 30_000);
  await evaluate('document.querySelector("#rollback-review").click()');
  await until(() => evaluate('Boolean(document.querySelector("#dialog-actions .primary"))'), 'confirm dialog', 15_000);
  await evaluate('document.querySelector("#dialog-actions .primary").click()');
  await until(() => text('#rollback-result').then((v) => v.includes('回滚成功')), 'rollback succeeded', 30_000);
  assert.equal(existsSync(writtenPath), false, 'live-note.txt removed by checkpoint rollback');

  await navigate(`/html/audit.html?mode=web&session=${encodeURIComponent(writeSessionId)}`, 'audit');
  const auditText = await text('#audit-list');
  assert.match(auditText, /审批决定/);
  assert.match(auditText, /检查点回滚/);

  // --- Case 3: Real LLM background subagent delegation ---
  await navigate('/html/tools.html?mode=web', 'tools');
  await evaluate(`document.querySelector('input[aria-label="write_file 工具开关"]').click()`);
  await evaluate(`document.querySelector('input[aria-label="delegate_task 工具开关"]').click()`);
  await navigate('/html/index.html?mode=web#new-session', 'chat');
  await submitPrompt('你必须只调用一次 delegate_task 工具委派后台子代理去读取 subtask-info.txt 并汇报其中编号；不要自己直接调用 read_file。收到结果后简短回复该编号。');
  let completedSubagent;
  await until(async () => {
    const data = await (await fetch(`${origin}/api/subagents`)).json();
    completedSubagent = data.subagents.find((row) => row.status === 'success');
    return Boolean(completedSubagent);
  }, 'real LLM subagent completed', 120_000);
  await until(() => evaluate('!document.querySelector("#send").disabled'), 'subagent parent turn ready', 60_000);

  const subSessionId = completedSubagent.session_id;
  await navigate(`/html/subagents.html?mode=web&session=${encodeURIComponent(subSessionId)}`, 'subagents');
  assert.equal(await evaluate('document.querySelector("#subagent-list [data-subagent-run-id]")?.dataset.status'), 'success');
  const subResultText = await text('#subagent-results');
  assert.ok((completedSubagent.tokens || 0) > 0, 'subagent recorded real token usage');
  assert.match(subResultText, /SUBAGENT-LIVE-4820/, 'real subagent read subtask-info.txt');

  // Ensure API key never appeared in page DOM.
  assert.doesNotMatch(await text('#page'), new RegExp(live.apiKey.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
  assert.deepEqual(exceptions, []);
});
