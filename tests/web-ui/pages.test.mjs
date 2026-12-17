import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { readFile, readdir } from 'node:fs/promises';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = new URL('../../static/', import.meta.url);
const repo = fileURLToPath(new URL('../../', import.meta.url));
const pages = ['index', 'approvals', 'sessions', 'checkpoints', 'subagents', 'tasks', 'tools', 'audit', 'context', 'settings'];

// A fresh worktree has no `.venv` because it is not tracked. The stage entry
// runs this Node suite first and then `.venv/Scripts/python.exe -m pytest`, so
// prepare the locked environment here; otherwise the Python half cannot start.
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

ensureProjectEnvironment();

test('parent replies stay ordered and searchable within one turn across approval and reload', async () => {
  const { turnsFromServerDetail, mergeTurnViews } = await import('../../static/js/session-history.js');
  const { sessionTurnMatches } = await import('../../static/js/session-search.js');
  const detail = {
    turns: [{ id: 'parent', status: 'waiting_approval' }],
    messages: [
      ['user', '测试工具'], ['assistant', '第一份报告'], ['tool', '内部结果'],
      ['assistant', '  '], ['assistant', '第二份报告'], ['summary', '内部摘要'],
    ].map(([role, content]) => ({ turn_id: 'parent', role, content })),
  };
  const [paused] = turnsFromServerDetail(detail);
  assert.deepEqual(paused.earlierResponses, ['第一份报告', '第二份报告']);
  assert.match(paused.response, /等待审批/);
  detail.turns[0].status = 'completed';
  detail.messages.push({ turn_id: 'parent', role: 'assistant', content: '最终汇总' });
  const turns = mergeTurnViews(turnsFromServerDetail(detail), [paused]);
  assert.equal(turns.length, 1);
  assert.deepEqual(turns[0].earlierResponses, paused.earlierResponses);
  assert.equal(turns[0].response, '最终汇总');
  assert.ok(sessionTurnMatches(turns[0], '第一份报告'));
  assert.ok(!sessionTurnMatches(turns[0], '内部摘要'));
});

test('each HTML document owns one stylesheet and works as a static navigation target', async () => {
  for (const [dir, ext] of [['html', 'html'], ['css', 'css']]) {
    assert.deepEqual((await readdir(new URL(`${dir}/`, root))).filter((name) => name.endsWith(`.${ext}`)).sort(),
      [...pages, 'sidebar'].map((page) => `${page}.${ext}`).sort());
  }
  for (const page of pages) {
    const html = await readFile(new URL(`html/${page}.html`, root), 'utf8');
    const css = await readFile(new URL(`css/${page}.css`, root), 'utf8');
    assert.doesNotMatch(html, /id="session-select"|<header class="masthead">(?:(?!<\/header>)[\s\S])*<select\b/, page);
    assert.match(html, /<main\b[^>]*>[\s\S]*<h1\b[^>]*>[^<]+<\/h1>[\s\S]*<section\b/);
    assert.doesNotMatch(html, /<style\b|\s(?:style|on[\w-]+)\s*=|javascript\s*:/i);
    assert.ok(css.startsWith('@import "sidebar.css";'));
    assert.doesNotMatch(css.slice('@import "sidebar.css";'.length), /@import\b|url\s*\(/i);
    assert.doesNotMatch(css, /\.(?:sidebar|brand|logo|nav-label|new-link|nav-icon|history-nav|task-nav)\b|\bnav\s*(?:\{|a\b)/);
    const stylesheets = [...html.matchAll(/<link\b[^>]*\brel="stylesheet"[^>]*>/gi)].map(([tag]) => tag);
    assert.deepEqual(stylesheets, [`<link rel="stylesheet" href="../css/${page}.css">`]);
    assert.equal((html.match(/<script\b/gi) ?? []).length, 1);
    assert.match(html, /<script type="module" src="\.\.\/js\/app\.js"><\/script>/);
    assert.match(html, /<div id="sidebar-slot"><\/div>\s*<main\b/);
    assert.doesNotMatch(html, /class="sidebar\b|id="session-history"/);
    assert.match(html, /Web 模式/);
  }
});

test('one inert sidebar fragment owns the navigation markup and link targets', async () => {
  const html = await readFile(new URL('html/sidebar.html', root), 'utf8');
  const css = await readFile(new URL('css/sidebar.css', root), 'utf8');
  assert.match(html, /^<aside class="sidebar">[\s\S]*<\/aside>\s*$/);
  assert.doesNotMatch(html, /<!doctype\b|<(?:html|head|body|main|style|script|link)\b|\s(?:style|on[\w-]+|aria-current)\s*=|javascript\s*:/i);
  assert.match(html, /class="brand"[^>]*>.*<\/div>\s*<a class="button primary new-link" href="index.html\?mode=web#new-session">.*<\/a>[\s\S]*<h2[^>]*>工作区<\/h2>\s*<section class="sidebar-search"[\s\S]*<nav\b[^>]*id="session-history"><\/nav>[\s\S]*<nav class="task-nav"/);
  // The markup order is the paint and Tab order: never re-order sidebar blocks
  // with flex `order`, so keyboard focus follows the visible search field.
  assert.doesNotMatch(css, /\.sidebar > [^{]*\{[^}]*\border\s*:/);
  const nav = html.match(/<nav class="task-nav"[^>]*>([\s\S]+?)<\/nav>/)[1];
  assert.deepEqual([...nav.matchAll(/<a href="([^"]+)"/g)].map(([, href]) => href),
    ['tasks.html', 'approvals.html', 'sessions.html', 'checkpoints.html', 'subagents.html', 'tools.html', 'audit.html']);
  assert.ok(nav.indexOf('tasks.html') < nav.indexOf('approvals.html'));
  assert.equal((html.match(/href="settings\.html"/g) ?? []).length, 1);
  assert.match(html, /<\/nav>\s*<a class="sidebar-foot" href="settings\.html"[^>]*>.*<\/a>\s*<\/aside>/);
  assert.doesNotMatch(css, /@import\b|url\s*\(/i);
});

test('session homepage exposes the current operation projection and scoped links', async () => {
  const html = await readFile(new URL('html/index.html', root), 'utf8');
  const js = await readFile(new URL('js/views.js', root), 'utf8');
  const webApp = await readFile(new URL('js/web-app.js', root), 'utf8');
  assert.match(html, /id="operation-search"/);
  assert.match(html, /id="operation-stream"/);
  assert.match(js, /s\.operations/);
  assert.match(js, /approvals\.html/);
  assert.match(js, /tasks\.html/);
  assert.match(js, /searchParams\.set\('session', operation\.session_id\)/);
  assert.match(js, /searchParams\.set\('operation', operation\.id\)/);
  assert.match(html, /id="conversation-results"[^>]*role="status"/);
  assert.match(webApp, /sessionTurnMatches\(turn, query\)/);
  assert.doesNotMatch(webApp, /renderSearch\(conversationResults/);
  assert.match(js, /renderConversation/);
  assert.doesNotMatch(js, /renderConversationSearch/);
});

test('approval queue exposes all unified terminal states', async () => {
  const html = await readFile(new URL('html/approvals.html', root), 'utf8');
  const js = await readFile(new URL('js/views.js', root), 'utf8');
  assert.match(html, /<option value="expired">已过期<\/option>/);
  assert.match(html, /<option value="cancelled">已取消<\/option>/);
  assert.match(js, /expired: '已过期'/);
  assert.match(js, /cancelled: '已取消'/);
});

test('tool directories sort default and filtered results by name stably', async () => {
  const webApp = await readFile(new URL('js/web-app.js', root), 'utf8');
  const views = await readFile(new URL('js/views.js', root), 'utf8');
  assert.match(webApp, /const sortedTools = sortToolsByName\(tools\);/);
  assert.match(webApp, /sortedTools\.filter\(/);
  assert.match(views, /const sortedTools = ui\.tools\.map\(\(tool, index\) =>/);
  assert.match(views, /sortedTools\.filter\(/);
  assert.match(webApp, /a\.index - b\.index/);
  assert.match(views, /a\.index - b\.index/);
});

test('session detail keeps the history switcher, one title-row chat link and no unsupported cards', async () => {
  const html = await readFile(new URL('html/sessions.html', root), 'utf8');
  const css = await readFile(new URL('css/sessions.css', root), 'utf8');
  const js = await readFile(new URL('js/web-app.js', root), 'utf8');
  // The left history column is the session switcher on the detail page; the
  // navigation code must not hide it and must link back to sessions.html there.
  assert.doesNotMatch(js, /history\.hidden = route === 'sessions'/);
  assert.match(js, /function sessionHref\(id, anchor = ''\) \{\s*if \(route === 'checkpoints'\) return checkpointUrl\(id\);\s*return route === 'sessions' \? detailUrl\(id, anchor\) : sessionUrl\(id, anchor\);/);
  assert.match(js, /history\.hidden = false/);
  // The chat transcript remains in the title row, with recovery in the detail body.
  assert.ok(html.indexOf('id="sessions-title"') < html.indexOf('id="session-chat-link"'));
  assert.match(html, /<div class="section-head">\s*<div>[\s\S]*?id="sessions-title"[\s\S]*?<\/div>\s*<a href="index\.html" id="session-chat-link"[^>]*hidden>查看聊天历史<\/a>\s*<\/div>/);
  assert.match(css, /\.chat-history-link \{ flex: none; margin-inline-start: auto; \}/);
  // The in-page context jump and the permanently disabled checkpoint/context
  // cards were the duplicate or non-functional entries this page must drop.
  assert.doesNotMatch(html, /href="#context"|id="checkpoint-rollback"|id="context"|data-current-session/);
  assert.doesNotMatch(html, /创建检查点|审阅并恢复检查点/);
  assert.match(html, /id="session-checkpoint-link" href="checkpoints\.html" hidden/);
  assert.match(html, /id="session-empty"[^>]*>未选择会话/);
  assert.equal((html.match(/class="card panel/g) ?? []).length, 2, 'current session and workspace cards only');
});

test('session detail manages the server workspace registry', async () => {
  const sessionsHtml = await readFile(new URL('html/sessions.html', root), 'utf8');
  const settingsHtml = await readFile(new URL('html/settings.html', root), 'utf8');
  for (const id of ['workspace-runtime', 'workspace-precedence', 'workspace-source-badge']) {
    assert.match(sessionsHtml, new RegExp(`id="${id}"`), `sessions.html exposes ${id}`);
  }
  assert.match(sessionsHtml, /实际运行目录|实际目录/);
  assert.match(sessionsHtml, /不会隐式上传|不会被隐式上传/);
  for (const id of ['workspace-register-form', 'workspace-path', 'workspace-name',
    'workspace-select', 'workspace-rename-form', 'workspace-rename',
    'workspace-set-default', 'workspace-clear-default', 'workspace-list',
    'workspace-status', 'workspace-runtime', 'workspace-precedence']) {
    assert.match(sessionsHtml, new RegExp(`id="${id}"`), `sessions.html exposes ${id}`);
    assert.doesNotMatch(settingsHtml, new RegExp(`id="${id}"`));
  }
  assert.match(sessionsHtml, /服务端/);
  assert.match(sessionsHtml, /默认工作区/);

  const js = await readFile(new URL('js/web-app.js', root), 'utf8');
  const service = await readFile(new URL('js/web-service.js', root), 'utf8');
  for (const call of ['initWorkspaceManager', 'refreshServerHistory', 'ensureSessionRow',
    'hydrateServerSessionViews', 'service.registerWorkspace', 'service.renameWorkspace',
    'service.setDefaultWorkspace', 'service.clearDefaultWorkspace', 'service.renameSession']) {
    assert.ok(js.includes(call), `web-app.js uses ${call}`);
  }
  assert.match(js, /mergeSessionViews/);
  assert.match(js, /旧标签历史/);
  assert.match(js, /workspaceId: selectedWorkspace/);
  for (const call of ['async listWorkspaces', 'async registerWorkspace', 'async renameWorkspace',
    'async setDefaultWorkspace', 'async clearDefaultWorkspace', 'async renameSession']) {
    assert.ok(service.includes(call), `web-service.js exposes ${call}`);
  }
  // Only the first-run payload may pick a workspace; resuming a suspended turn
  // must keep the directory fixed by the server.
  const runStream = service.slice(service.indexOf('async runStream'), service.indexOf('async listApprovals'));
  const resumeRun = service.slice(service.indexOf('async resumeRun'), service.indexOf('async getRun('));
  assert.ok(runStream && resumeRun);
  assert.match(runStream, /workspace_id/);
  assert.doesNotMatch(resumeRun, /workspace/i);
});

test('server history is authoritative while tab history stays view-only', async () => {
  const { mergeSessionViews, mergeTurnViews, serverTitleSource, turnsFromServerDetail } =
    await import(new URL('../../static/js/session-history.js', import.meta.url));
  const server = mergeSessionViews(
    [{ id: 'same', title: 'local title', updated_at: 1, turns: [{ id: 'local-turn', prompt: 'local' }] },
      { id: 'legacy', title: 'Old tab session', title_source: 'manual', updated_at: 5, turns: [] }],
    [{ id: 'same', title: 'Server title', workspace_id: 'ws-1', cwd: '/root/alpha',
      status: 'completed', updated_at: 9, created_at: 9 }],
  );
  const same = server.find((row) => row.id === 'same');
  assert.equal(same.server, true);
  assert.equal(same.title, 'Server title');
  assert.equal(same.title_source, 'server');
  assert.equal(same.workspace_id, 'ws-1');
  assert.equal(same.cwd, '/root/alpha');
  assert.equal(same.local.title, 'local title', 'the tab cache is kept but never wins');
  const legacy = server.find((row) => row.id === 'legacy');
  assert.equal(legacy.server, false);
  assert.equal(legacy.title, 'Old tab session');

  const detail = {
    turns: [{ id: 'run-1', status: 'completed', started_at: 10 },
      { id: 'run-2', status: 'failed', started_at: 20 }],
    messages: [
      { turn_id: 'run-1', role: 'user', content: 'Plan release checklist' },
      { turn_id: 'run-1', role: 'assistant', content: 'done' },
      { turn_id: 'run-2', role: 'user', content: 'Triage flaky tests' },
    ],
    events: [{ run_id: 'run-1', seq: 1, kind: 'tool_end', call_id: 'call-1' },
      { run_id: 'run-2', seq: 2, kind: 'agent_end' }],
  };
  const durable = turnsFromServerDetail(detail);
  assert.equal(durable.length, 2);
  assert.equal(durable[0].id, 'run-1');
  assert.equal(durable[0].run_id, 'run-1');
  assert.equal(durable[0].prompt, 'Plan release checklist');
  assert.equal(durable[0].response, 'done');
  assert.equal(durable[0].events.length, 1);
  assert.equal(durable[1].status, 'failed');
  assert.match(durable[1].response, /失败/);

  const merged = mergeTurnViews(durable, [
    { id: 'turn-local-1', run_id: 'run-1', prompt: 'stale local prompt',
      attachments: [{ name: 'note.py', size: 4 }], model: { label: 'm' }, permission: 'read_only' },
    { id: 'turn-live', prompt: 'live prompt', events: [] },
  ]);
  assert.equal(merged.length, 3);
  assert.equal(merged[0].prompt, 'Plan release checklist', 'server prompt wins');
  assert.deepEqual(merged[0].attachments, [{ name: 'note.py', size: 4 }]);
  assert.equal(merged[0].permission, 'read_only');
  assert.equal(merged[2].id, 'turn-live');
  assert.equal(serverTitleSource('Plan release checklist', detail), 'auto');
  assert.equal(serverTitleSource('Manual name', detail), 'manual');
});

test('durable history keeps the latest operation and identifies the denied subagent tool', async () => {
  const { mergeTurnViews, turnsFromServerDetail } = await import('../../static/js/session-history.js');
  const { projectTurnOperations } = await import('../../static/js/operation-model.js');
  const turns = turnsFromServerDetail({
    turns: [{ id: 'r', started_at: 1000, status: 'failed', finish_reason: 'Tool approval denied' }],
    messages: [{ role: 'user', turn_id: 'r', content: 'check files' },
      { role: 'tool', turn_id: 'r', tool_call_id: 'a', content: JSON.stringify({status:'error',
        result:'Subagent can only use tools enabled in this turn.'}) }],
    tool_calls: [{ id: 'a', turn_id: 'r', tool_name: 'delegate_task', status: 'failed',
      arguments: { tools: ['list_files', 'search_files'] } }],
    events: [{ run_id: 'r', kind: 'tool_failed', tool_call_id: 'a', seq: 1 }],
  });
  const merged = mergeTurnViews(turns, [{ id: 'temp', status: 'running', prompt: 'check files', created_at: 990 }]);
  assert.equal(merged.length, 1);
  assert.match(merged[0].failure, /search_files/);
  assert.match(projectTurnOperations('s', merged[0])[0].failure, /search_files/);
});

test('first-prompt summary is deterministic, single-line and bounded', async () => {
  const { summarizePrompt } = await import(new URL('../../static/js/session-history.js', import.meta.url));
  assert.equal(summarizePrompt('first real message'), 'first real message');
  assert.equal(summarizePrompt('  \n  # Fix the build\n second line'), 'Fix the build');
  assert.equal(summarizePrompt('one   two\n\nthree'), 'one two');
  assert.equal(summarizePrompt('x'.repeat(80)), `${'x'.repeat(24)}…`);
  assert.equal(summarizePrompt('one two three four five six seven eight nine').endsWith('…'), true);
  assert.equal(summarizePrompt('   '), '');
  assert.equal(summarizePrompt('same input'), summarizePrompt('same input'));
});

test('upgraded tabs derive the first-message title without touching saved timestamps', async () => {
  const { loadSessionHistory } = await import(new URL('../../static/js/session-history.js', import.meta.url));
  const saved = globalThis.sessionStorage;
  const stamp = 1_700_000_000_000;
  const record = (id, title, prompts, extra = {}) => ({
    id, title, created_at: stamp, updated_at: stamp, ...extra,
    turns: prompts.map((prompt, index) => ({ id: `${id}-turn-${index}`, prompt, response: 'done',
      status: 'completed', events: [] })),
  });
  const rows = [
    record('legacy-default', '新会话', ['   ', 'Review release checklist', 'Second prompt']),
    record('legacy-manual', 'Legacy manual name', ['Unrelated first prompt']),
    record('untouched', '新会话', []),
    record('explicit-default', '新会话', ['Explicit default title'], { title_source: 'default' }),
    record('already-auto', 'Existing summary', ['Later prompt'], { title_source: 'auto' }),
  ];
  let writes = 0;
  globalThis.sessionStorage = {
    getItem: (key) => (key === 'toy-harness.web.sessions.v3' ? JSON.stringify({ web: rows }) : null),
    setItem: () => { writes += 1; },
  };
  try {
    const [defaulted, manual, untouched, explicit, auto] = loadSessionHistory();
    assert.equal(defaulted.title, 'Review release checklist');
    assert.equal(defaulted.title_source, 'auto');
    assert.equal(defaulted.turns.length, 3);
    assert.equal(defaulted.updated_at, stamp);
    assert.equal(defaulted.created_at, stamp);
    assert.equal(manual.title, 'Legacy manual name');
    assert.equal(manual.title_source, 'manual');
    assert.equal(manual.updated_at, stamp);
    assert.equal(untouched.title, '新会话');
    assert.equal(untouched.title_source, 'default');
    assert.equal(explicit.title, 'Explicit default title');
    assert.equal(explicit.title_source, 'auto');
    assert.equal(auto.title, 'Existing summary');
    assert.equal(auto.title_source, 'auto');
    assert.equal(writes, 0, 'loading history stays a read; the migration is derived again on every load');
  } finally {
    if (saved === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = saved;
  }
});

test('stage acceptance can start the Python suite from a fresh worktree', () => {
  assert.ok(existsSync(ensureProjectEnvironment()), 'expected the locked .venv Python interpreter');
});

test('stage acceptance entry resolves a browser and runs both suites', async () => {
  const script = await readFile(new URL('../../scripts/run-tests.ps1', import.meta.url), 'utf8');
  assert.match(script, /TOY_HARNESS_BROWSER/);
  assert.match(script, /Google\\Chrome\\Application\\chrome\.exe/);
  assert.match(script, /Microsoft\\Edge\\Application\\msedge\.exe/);
  assert.match(script, /uv sync --locked/);
  assert.match(script, /node --test tests\/web-ui tests\/test_chat_modules\.mjs tests\/test_operation_model\.mjs/);
  assert.match(script, /uv run --no-sync pytest -q -ra/);
  const browser = await readFile(new URL('./browser.test.mjs', import.meta.url), 'utf8');
  assert.match(browser, /function resolveBrowser\(/);
  assert.match(browser, /function browserExecutable\(\)/);
  assert.match(browser, /function pythonLauncher\(\)/);
});

test('every real page shares one rounded select enhancement and stylesheet', async () => {
  const app = await readFile(new URL('../../static/js/app.js', import.meta.url), 'utf8');
  assert.match(app, /import\('\.\/web-app\.js'\)/);
  const webApp = await readFile(new URL('../../static/js/web-app.js', import.meta.url), 'utf8');
  assert.match(webApp, /import \{ mountSelectControls \} from '\.\/select-control\.js';/);
  assert.match(webApp, /mountSelectControls\(\);/);

  // The enhancement keeps the native select as the form/focus control: it only
  // wraps it and mirrors options into the shared listbox.
  const control = await readFile(new URL('../../static/js/select-control.js', import.meta.url), 'utf8');
  assert.match(control, /export function mountSelectControls/);
  assert.match(control, /setAttribute\('role', 'listbox'\)/);
  assert.match(control, /selectedIndex = index/);
  assert.match(control, /new Event\('change', \{ bubbles: true \}\)/);
  assert.match(control, /key === 'Escape'/);
  assert.match(control, /addEventListener\('pointerdown'/);
  assert.match(control, /function position\(/);

  // All page stylesheets already import the shared sidebar.css, so the popup
  // capsule, trigger radius and narrow-screen rules live in exactly one file.
  const shared = await readFile(new URL('../../static/css/sidebar.css', import.meta.url), 'utf8');
  for (const token of ['.select-control', '.select-menu', '.select-option', 'border-radius: 16px',
    'max-inline-size: calc(100vw - 20px)']) {
    assert.ok(shared.includes(token), `sidebar.css owns ${token}`);
  }
  for (const page of pages) {
    const css = await readFile(new URL(`css/${page}.css`, root), 'utf8');
    assert.ok(css.startsWith('@import "sidebar.css";'));
    assert.doesNotMatch(css, /\.select-(?:control|menu|option)\b/, `${page}.css must not duplicate the shared select rules`);
  }
});
