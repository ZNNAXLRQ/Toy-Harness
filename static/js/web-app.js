import { mountSidebar } from './sidebar.js';
import { mountSelectControls } from './select-control.js';
import { code, el, kv, table } from './views.js';
import { createWebService } from './web-service.js';
import { isRecoveryCheckpoint, operationApprovalId, operationLink, operationRoute, projectArchivedOperations, projectHistoryOperations, projectRecoveryOperations, projectTurnOperations, resolveOperationTarget } from './operation-model.js';
import { mountProviderSettings, mountModelProfiles } from './settings-provider.js';
import { autoNameBrowserSession, createBrowserSession, latestTurn, loadSessionHistory, mergeSessionViews, mergeTurnViews, renameBrowserSession, saveSessionHistory, serverSessionView, serverTitleSource, stableTurnId, turnAnchor, turnForRun, turnsFromServerDetail } from './session-history.js';
import { searchBrowserSessions, searchHref, sessionTurnMatches } from './session-search.js';
import { renderMarkdown } from './markdown.js';
import { bindChatInput } from './chat-input.js';

const $ = (id) => document.getElementById(id);
const page = $('page');
const route = page.dataset.page;
const heading = $('page-title');
const service = createWebService();
const mode = document.querySelector('.badge.mode');
const intro = document.querySelector('.masthead p');
const footer = document.querySelector('main > footer');
let sessions = [];
let localSessions = [];
let serverSessions = [];
let serverWorkspaces = [];
let currentSessionId;
const detailCache = new Map();
const NO_SESSION = '__none__';
const TOOL_PREFS = 'toy-harness.web.tools.v1';
function readToolPrefs() {
  try { const value = JSON.parse(localStorage.getItem(TOOL_PREFS)); return Array.isArray(value) ? value : null; }
  catch { $('storage-warning').hidden = false; return null; }
}
function writeToolPrefs(value) {
  try { localStorage.setItem(TOOL_PREFS, JSON.stringify(value)); }
  catch { $('storage-warning').hidden = false; }
}
function selectedTools() { return readToolPrefs() ?? ['read_file', 'list_files']; }
function requestTools() { return readToolPrefs() ?? undefined; }
const MODEL_PROFILE_PREF = 'toy-harness.web.model-profile.v1';
const ATTACHMENT_LIMITS = { files: 5, file: 32 * 1024, total: 128 * 1024 };
const TEXT_ATTACHMENT_EXTENSIONS = new Set([
  'txt', 'text', 'md', 'markdown', 'rst', 'log', 'csv', 'tsv',
  'py', 'pyi', 'js', 'mjs', 'cjs', 'jsx', 'ts', 'tsx', 'json', 'jsonl', 'map',
  'html', 'htm', 'css', 'scss', 'less', 'xml', 'svg', 'yaml', 'yml', 'toml',
  'ini', 'cfg', 'conf', 'properties', 'env', 'sql', 'graphql', 'gql',
  'sh', 'bash', 'zsh', 'ps1', 'bat', 'cmd', 'c', 'h', 'cc', 'cpp', 'hpp',
  'cs', 'java', 'kt', 'kts', 'go', 'rs', 'rb', 'php', 'pl', 'lua', 'swift',
  'scala', 'r', 'm', 'dart', 'ex', 'exs', 'vue', 'svelte',
]);
const TEXT_ATTACHMENT_MEDIA = new Set([
  'application/json', 'application/ld+json', 'application/xml', 'application/xhtml+xml',
  'application/javascript', 'application/ecmascript', 'application/x-yaml',
  'application/yaml', 'application/toml', 'application/x-sh', 'application/sql',
]);
const PERMISSION_LABELS = {
  read_only: '只读（默认）', workspace_write: '工作区内放权', full_access: '完全权限',
};

function report(message = '') {
  $('error').textContent = message;
  $('error').hidden = !message;
}

function announced(message) { $('status').textContent = message; }

function saveLocalSessions() {
  saveSessionHistory(localSessions);
  sessions = mergeSessionViews(localSessions, serverSessions);
}

function createSession() {
  const row = createBrowserSession();
  localSessions.unshift(row);
  saveLocalSessions();
  return row;
}

/** Create the tab's display cache for a session that already exists server-side. */
function ensureLocalRecord(view) {
  let record = localSessions.find((row) => row.id === view.id);
  if (!record) {
    record = {
      id: view.id,
      title: view.title,
      // The server already named the session; the tab cache must not auto-name
      // it from a later prompt.
      title_source: 'manual',
      created_at: view.created_at || Date.now(),
      updated_at: Date.now(),
      turns: [],
    };
    localSessions.unshift(record);
  }
  // A tab record is pure data; never keep the merged view's back-pointers.
  delete record.local;
  delete record.detail;
  return record;
}

/** Reload the server registry and session list, then rebuild the merged view. */
async function refreshServerHistory() {
  const [workspaces, rows] = await Promise.all([service.listWorkspaces(), service.listSessions()]);
  serverWorkspaces = workspaces;
  const byId = new Map();
  for (const row of rows) byId.set(row.id, row);
  // A workspace groups only its newest 50 sessions; the flat list may omit an
  // older server session.  Keep every row the registry already returned so the
  // sidebar never loses a session it can still open.
  for (const workspace of workspaces) {
    for (const row of workspace.sessions ?? []) if (!byId.has(row.id)) byId.set(row.id, row);
  }
  serverSessions = [...byId.values()].sort((left, right) =>
    (Number(right.updated_at) || 0) - (Number(left.updated_at) || 0));
  sessions = mergeSessionViews(localSessions, serverSessions);
}

/**
 * Resolve a deep-linked id that may be older than the first session page.
 * A server detail is queried only when the merged list does not know the id.
 */
async function ensureSessionRow(id) {
  if (!id) return null;
  const found = sessions.find((session) => session.id === id);
  if (found) return found;
  try {
    const detail = await service.getSession(id);
    const row = detail?.session;
    if (!row || typeof row.id !== 'string') return null;
    detailCache.set(id, detail);
    if (!serverSessions.some((candidate) => candidate.id === row.id)) {
      serverSessions = [...serverSessions, row];
      sessions = mergeSessionViews(localSessions, serverSessions);
    }
    return sessions.find((session) => session.id === id) ?? null;
  } catch {
    return null;
  }
}

async function loadSessionDetail(session) {
  if (!session?.server) return null;
  if (!detailCache.has(session.id)) {
    detailCache.set(session.id, await service.getSession(session.id));
  }
  return detailCache.get(session.id);
}

/**
 * Build the chat view for one session.  A server-backed session reads its
 * durable detail and keeps only display-only cache fields (attachments, model,
 * permission) from the tab record; a local-only legacy session is viewable but
 * never uploaded.
 */
async function hydratedSession(session) {
  if (!session) return null;
  if (!session.server) {
    return { ...session, turns: Array.isArray(session.local?.turns)
      ? session.local.turns : (Array.isArray(session.turns) ? session.turns : []) };
  }
  const detail = await loadSessionDetail(session);
  const row = detail?.session
    ? serverSessionView({ ...detail.session, workspace_id: detail.session.workspace_id ?? detail.workspace_id })
    : session;
  const turns = mergeTurnViews(turnsFromServerDetail(detail), session.local?.turns ?? []);
  const merged = { ...session, ...row, server: true, local: session.local ?? null, turns, detail };
  if (session.local?.keep_title) {
    merged.title = session.local.title;
    merged.title_source = session.local.title_source;
  }
  return merged;
}

/**
 * Fill the merged views with durable turns for operation projection.
 *
 * Queue pages never write these turns back to a browser record; they only let
 * the existing operation model address server history after a restart or from
 * another tab.  The newest 25 sessions are enough for one local queue view.
 */
async function hydrateServerSessionViews(ids = null) {
  const wanted = ids ? new Set(ids) : null;
  const targets = sessions.filter((session) => session.server && (!wanted || wanted.has(session.id)));
  await Promise.all(targets.map(async (view) => {
    try {
      const detail = await loadSessionDetail(view);
      view.turns = mergeTurnViews(turnsFromServerDetail(detail), view.local?.turns ?? []);
    } catch {
      // One unreadable session must not hide the rest of the queue.
    }
  }));
}

function currentSession() {
  const requested = new URLSearchParams(location.search).get('session');
  const found = requested ? sessions.find((session) => session.id === requested) ?? null : sessions[0] ?? null;
  // A stale/deep-linked id must never silently open another session.  This is
  // important for isolation when a tab is refreshed after its storage has been
  // cleared or when a link came from a different tab.
  if (requested && !found) throw new Error('找不到链接中的会话；请从工作区历史打开可用会话。');
  return found;
}
function requestedSession() {
  const requested = new URLSearchParams(location.search).get('session');
  if (!requested) return null;
  const found = sessions.find((session) => session.id === requested) ?? null;
  if (!found) throw new Error('找不到链接中的会话；请从工作区历史打开可用会话。');
  return found;
}
function sessionUrl(id, anchor = '') { return searchHref({ session_id: id, anchor }, location); }
function detailUrl(id, anchor = '') {
  const url = new URL('sessions.html', location.href);
  url.searchParams.set('mode', 'web');
  if (id) url.searchParams.set('session', id);
  if (anchor) url.hash = anchor;
  return `${url.pathname}${url.search}${url.hash}`;
}
// The left history column is a session switcher.  On the chat pages it opens the
// conversation; on the detail page it must stay on the detail page and swap the
// shown session, otherwise the history column would leave the page it serves.
function sessionHref(id, anchor = '') {
  if (route === 'checkpoints') return checkpointUrl(id);
  return route === 'sessions' ? detailUrl(id, anchor) : sessionUrl(id, anchor);
}
function recoveryUrl(pageName, id, params = {}) {
  const url = new URL(`${pageName}.html`, location.href);
  url.search = new URLSearchParams({ mode: 'web', session: id, ...params });
  return `${url.pathname}${url.search}`;
}
function checkpointUrl(id, checkpoint, rollback) {
  return recoveryUrl('checkpoints', id, { ...(checkpoint && { checkpoint }), ...(rollback && { rollback }) });
}
function rollbackAuditUrl(id, rollback) { return recoveryUrl('audit', id, { rollback }); }

function settingsUrl(id) {
  const url = new URL('settings.html', location.href);
  url.searchParams.set('mode', 'web');
  url.searchParams.set('session', id ?? NO_SESSION);
  return `${url.pathname}${url.search}${url.hash}`;
}
function searchRows(query, scope = 'workspace') {
  return searchBrowserSessions(sessions, query, { scope, sessionId: currentSessionId });
}
const searchType = (result) => ({ session: '会话', message: '消息', operation: '操作', event: '事件' }[result.type] ?? result.type);
function renderSearch(target, rows) {
  target.replaceChildren(...(rows.length ? rows.map((result) => el('a', { class: 'search-result', href: searchHref(result) },
    el('strong', {}, result.label || result.type),
    el('span', { class: 'result-meta' }, el('span', {}, searchType(result)), el('span', {}, result.status || '已记录'),
      el('span', {}, result.session_title || '当前会话')))) : [el('p', { class: 'empty' }, '没有匹配结果。')]));
}

function workspaceGroups() {
  const groups = [];
  const grouped = new Set();
  for (const workspace of serverWorkspaces) {
    const rows = sessions.filter((session) => session.server && session.workspace_id === workspace.id);
    for (const row of rows) grouped.add(row.id);
    groups.push({
      key: workspace.id, label: workspace.name, default: workspace.default,
      unavailable: workspace.available === false, rows,
    });
  }
  const ungrouped = sessions.filter((session) => session.server && !grouped.has(session.id));
  if (ungrouped.length) groups.push({ key: '__other__', label: '未登记工作区', rows: ungrouped });
  const legacy = sessions.filter((session) => !session.server);
  // Old tab-local history stays viewable in its own group and is never uploaded
  // or allowed to overwrite a server row.
  if (legacy.length) groups.push({ key: '__local__', label: '旧标签历史', rows: legacy, legacy: true });
  return groups;
}

function renderNavigation() {
  const history = $('session-history');
  // The detail page keeps the shared history column: it is the only way to jump
  // between sessions without leaving the detail view.
  history.hidden = false;
  const groups = workspaceGroups();
  if (!groups.length) {
    history.replaceChildren(el('p', { class: 'empty' }, '还没有会话。发送首条非空消息后，服务端会按工作区列出会话。'));
  } else {
    history.replaceChildren(...groups.map((group) => el('section', {
      class: 'history-group',
      'data-workspace-id': group.key.startsWith('__') ? null : group.key,
      'data-history-group': group.legacy ? 'legacy' : 'workspace',
      'aria-label': group.label,
    },
      el('h3', { class: 'history-group-title' },
        el('span', { class: 'history-group-name' }, group.label),
        group.default && el('span', { class: 'badge default-badge' }, '默认'),
        group.unavailable && el('span', { class: 'badge failed' }, '不可用'),
        group.legacy && el('span', { class: 'badge' }, '仅本标签页')),
      ...(group.rows.length ? group.rows.map((session) => el('a', {
        href: sessionHref(session.id), 'data-session-id': session.id,
        'data-session-source': group.legacy ? 'local' : 'server',
        'aria-current': session.id === currentSessionId ? 'page' : null,
      }, session.title)) : [el('p', { class: 'history-group-empty' }, '暂无会话')]))));
  }
  const settings = sidebar?.querySelector('.sidebar-foot');
  if (settings) settings.href = settingsUrl(currentSessionId);
  const checkpoints = sidebar?.querySelector('.task-nav a[href*="checkpoints.html"]');
  if (checkpoints) checkpoints.href = checkpointUrl(currentSessionId ?? NO_SESSION);
}

function titleSourceLabel(session, detail = null) {
  if (!session.server) {
    return session.title_source === 'manual' ? '手动重命名'
      : session.title_source === 'auto' ? '首条消息自动概括' : '默认名称';
  }
  return serverTitleSource(session.title, detail) === 'auto'
    ? '首条消息自动概括（服务端）' : '手动重命名（服务端）';
}

function sessionWorkspace(session, detail = null) {
  const workspaceId = detail?.session?.workspace_id ?? detail?.workspace_id ?? session.workspace_id;
  return serverWorkspaces.find((workspace) => workspace.id === workspaceId) ?? null;
}

function renderSessionWorkspace(session, detail = null) {
  const workspace = sessionWorkspace(session, detail);
  const cwd = detail?.session?.cwd ?? session.cwd;
  const badge = $('workspace-source-badge');
  if (badge) badge.textContent = session.server ? '服务端登记' : '本标签页';
  $('workspace-runtime')?.replaceChildren(...[
    ['实际运行目录', session.server
      ? (cwd ? code(cwd) : '服务端未记录目录')
      : '浏览器本地历史，没有服务端目录'],
    ['所属工作区', workspace
      ? `${workspace.name}${workspace.default ? '（默认）' : ''}`
      : (session.server ? '未登记工作区（目录仍按会话固定）' : '—')],
    ...(workspace?.available === false ? [['目录状态', '目录失效，仍可查看历史']] : []),
  ].flatMap(([key, value]) => [el('dt', {}, key), el('dd', {}, value)]));
  const precedence = $('workspace-precedence');
  if (precedence) {
    precedence.textContent = session.server
      ? '服务端已固定此会话的目录。默认工作区仅影响新会话。'
      : '旧标签历史仍可查看；它不会被隐式上传，也不会覆盖服务端记录。';
  }
}

function renderSessionDetail(session, detail = null) {
  if (!session) return;
  $('session-detail-content').hidden = false;
  $('session-empty').hidden = true;
  const chatLink = $('session-chat-link');
  if (chatLink) {
    chatLink.href = sessionUrl(session.id);
    chatLink.hidden = false;
  }
  const checkpointLink = $('session-checkpoint-link');
  checkpointLink.hidden = !session.server;
  if (session.server) checkpointLink.href = checkpointUrl(session.id);
  const turns = detail ? (detail.turns?.length ?? 0) : (session.turns?.length ?? 0);
  const state = detail?.session?.status ?? session.status;
  const status = session.server ? (operationStatusLabels[state] ?? state) : '浏览器本地历史';
  const recovery = !session.server ? '仅服务端会话可恢复'
    : !detail ? '恢复状态未加载'
      : detail.resumable ? '可继续未完成轮次'
        : detail.active ? '轮次运行中' : '没有可恢复的轮次';
  const approvals = detail?.resumable ? detail.approvals ?? [] : [];
  const approval = approvals.find((row) => row.resume_required && row.status === 'pending')
    ?? approvals.findLast((row) => row.resume_required && row.status === 'approved');
  const recoveryLink = approval && operationLink({ id: approval.call_id ?? approval.id,
    session_id: session.id, approvals: [approval], turn_id: approval.run_id });
  const context = detail?.project_context;
  const contextEmpty = detail ? '无记录' : '未加载';
  const skills = context?.selected_skills;
  const contextRows = [
    ['AGENTS.md 版本', context?.agents_md_version || contextEmpty],
    ['稳定前缀哈希', context?.prefix_hash || contextEmpty],
    ['技能所属轮次', context?.turn_id || contextEmpty],
    ['本轮技能', skills == null ? contextEmpty : (skills.join('、') || '未选择技能')],
  ];
  const usage = detail?.usage;
  const usageRows = !usage ? [['模型用量', '未加载']]
    : [
      ['模型调用', `${usage.call_count} 次（${usage.unknown_calls} 次未报告用量）`],
      ['已报告 Tokens', usage.known_calls > 0 ? usage.total_tokens : '—'],
    ];
  $('session-summary')?.replaceChildren(...[
    ['会话名称', session.title],
    ['名称来源', titleSourceLabel(session, detail)], ['消息轮次', turns], ['状态', status],
    ['恢复状态', recoveryLink ? el('span', {}, recovery, ' · ',
      el('a', { href: recoveryLink }, '查看审批并继续')) : recovery],
    ...(session.server ? [contextRows.at(-1), ...usageRows] : []),
    ['最近更新', new Date(session.updated_at || Date.now()).toLocaleString()],
  ].flatMap(([key, value]) => [el('dt', {}, key), el('dd', {}, value)]));
  const technical = [['会话 ID', session.id], ...(session.server ? contextRows.slice(0, -1) : [])];
  const snapshot = detail?.latest_context;
  if (snapshot) {
    technical.push(['最近请求预算', `${snapshot.estimated_tokens ?? '未估算'} / ${snapshot.token_budget} tokens`],
      ['需求版本', String(snapshot.requirements_version)],
      ['需求检查', snapshot.blocked_reason === 'budget_exceeded' ? '超出预算，未发送'
        : snapshot.coverage_passed ? '通过' : '缺少有效要求，未发送'] );
  }
  $('session-summary').append(el('div', { class: 'technical' },
    el('dt', { class: 'sr-only' }, '技术信息'),
    el('dd', {}, el('details', {}, el('summary', {}, '上下文与版本信息'), kv(technical)))));
  const form = $('session-rename-form');
  if (form) {
    form.elements.name.value = session.title;
    form.elements.name.disabled = false;
    form.querySelector('button').disabled = false;
  }
  renderSessionWorkspace(session, detail);
}

async function initSessionPage() {
  await initWorkspaceManager();
  const chatLink = $('session-chat-link');
  if (!currentSessionId) {
    $('session-detail-content')?.setAttribute('hidden', '');
    $('session-empty')?.removeAttribute('hidden');
    if (chatLink) chatLink.hidden = true;
    return;
  }
  const base = sessions.find((row) => row.id === currentSessionId) ?? null;
  if (!base) {
    $('session-detail-content')?.setAttribute('hidden', '');
    $('session-empty')?.removeAttribute('hidden');
    if (chatLink) chatLink.hidden = true;
    return;
  }
  let session;
  try {
    session = await hydratedSession(base);
  } catch (error) {
    report(`无法加载服务端会话历史：${error.message}`);
    session = base;
  }
  renderSessionDetail(session, session.detail ?? null);
  $('session-rename-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const status = $('session-rename-status');
    const name = event.currentTarget.elements.name.value;
    try {
      if (session.server) {
        // The server owns a new session's name; the tab cache follows it.
        await service.renameSession(session.id, name);
        const record = localSessions.find((row) => row.id === session.id);
        if (record) {
          renameBrowserSession(record, name);
          record.keep_title = false;
        }
        saveLocalSessions();
        detailCache.delete(session.id);
        await refreshServerHistory();
        const fresh = sessions.find((row) => row.id === session.id) ?? session;
        const refreshed = await hydratedSession(fresh);
        renderNavigation();
        renderSessionDetail(refreshed, refreshed.detail ?? null);
      } else {
        const record = session.local ?? localSessions.find((row) => row.id === session.id);
        if (!record) throw new Error('找不到该标签页的历史会话。');
        renameBrowserSession(record, name);
        record.keep_title = false;
        saveLocalSessions();
        session = { ...session, title: record.title, title_source: record.title_source,
          updated_at: record.updated_at, local: record };
        renderNavigation();
        renderSessionDetail(session);
      }
      if (status) status.textContent = '已保存会话名称。';
    } catch (error) {
      if (status) status.textContent = error.message;
    }
  });
}

/**
 * Server workspace registry controls on the session detail page.
 *
 * Registering, renaming and choosing the default all go through the same SQLite
 * registry the Web API uses for new sessions, so the default really decides the
 * directory of the next session.  The page never invents a browser-only
 * preference.
 */
async function initWorkspaceManager() {
  const registerForm = $('workspace-register-form');
  if (!registerForm) return;
  const root = serverWorkspaces.find((workspace) => workspace.root);
  $('workspace-root-hint').textContent = root
    ? `新建时只需填写文件夹名，位置为 ${root.path}`
    : '新建时只需填写文件夹名，目录将创建在启动根目录内。';
  const pathInput = $('workspace-path');
  const nameInput = $('workspace-name');
  const select = $('workspace-select');
  const renameInput = $('workspace-rename');
  const renameForm = $('workspace-rename-form');
  const setDefault = $('workspace-set-default');
  const clearDefault = $('workspace-clear-default');
  const list = $('workspace-list');
  const status = $('workspace-status');
  const say = (message) => { if (status) status.textContent = message; };

  const render = (selectedId = null) => {
    const options = serverWorkspaces.map((workspace) =>
      new Option(workspace.name, workspace.id));
    select.replaceChildren(...(options.length ? options : [new Option('尚未登记工作区', '')]));
    select.value = options.some((option) => option.value === selectedId)
      ? selectedId : (serverWorkspaces[0]?.id ?? '');
    select.disabled = serverWorkspaces.length === 0;
    renameInput.disabled = serverWorkspaces.length === 0;
    renameForm.querySelector('button').disabled = serverWorkspaces.length === 0;
    setDefault.disabled = serverWorkspaces.length === 0;
    const current = serverWorkspaces.find((workspace) => workspace.id === select.value);
    renameInput.value = current?.name ?? '';
    clearDefault.disabled = !serverWorkspaces.some((workspace) => workspace.default);
    list.replaceChildren(...(serverWorkspaces.length ? serverWorkspaces.map((workspace) => el('li', {
      class: 'workspace-item', 'data-workspace-id': workspace.id,
      'data-default': workspace.default ? 'true' : 'false',
    },
      el('div', { class: 'row-head' },
        el('strong', {}, workspace.name),
        el('span', { class: `badge ${workspace.available === false ? 'failed' : ''}` },
          workspace.available === false ? '不可用' : '可用'),
        workspace.default && el('span', { class: 'badge default-badge' }, '默认')),
      el('details', { class: 'workspace-path' }, el('summary', {}, '目录'), code(workspace.path)),
      el('p', { class: 'meta' },
        `${(workspace.sessions ?? []).length} 个会话 · ${workspace.available === false
          ? '目录不可用：历史仍可查看，新轮次会被拒绝' : '新会话可使用此目录'}`))) : [
      el('li', { class: 'empty' }, '尚未登记工作区；服务端启动根目录会自动登记。')]));
    if (!$('session-detail-content').hidden) {
      const active = sessions.find((row) => row.id === currentSessionId);
      if (active) renderSessionWorkspace(active);
    } else {
      $('workspace-source-badge').textContent = '新会话';
      $('workspace-runtime').replaceChildren(...kv([
        ['默认工作区', serverWorkspaces.find((row) => row.default)?.name ?? '启动根目录'],
      ]).childNodes);
    }
  };

  const sync = async (selectedId = null) => {
    await refreshServerHistory();
    render(selectedId);
    // A rename/default change must immediately update the grouped sidebar.
    renderNavigation();
  };
  select.onchange = () => {
    const current = serverWorkspaces.find((workspace) => workspace.id === select.value);
    renameInput.value = current?.name ?? '';
  };
  registerForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const path = pathInput.value.trim();
    const create = event.submitter?.id === 'workspace-create';
    if (!path || (create && (/[\\/:]/.test(path) || path === '.' || path === '..'))) {
      say(create ? '只需输入文件夹名，例如 Project，无需填写完整路径。' : '请输入已有目录。');
      pathInput.focus();
      return;
    }
    try {
      const workspace = await service.registerWorkspace({
        path, create, name: nameInput.value.trim() || undefined,
      });
      pathInput.value = '';
      nameInput.value = '';
      await sync(workspace.id);
      say(`已${create ? '新建' : '添加'}工作区「${workspace.name}」，新会话可选择使用。`);
    } catch (error) { say(error.message); }
  });
  renameForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const workspace = serverWorkspaces.find((row) => row.id === select.value);
    const name = renameInput.value.trim();
    if (!workspace) { say('请选择已登记工作区。'); return; }
    if (!name) { say('工作区名称不能为空。'); renameInput.focus(); return; }
    try {
      const renamed = await service.renameWorkspace(workspace.id, name);
      await sync(renamed.id);
      say(`已把工作区重命名为「${renamed.name}」。`);
    } catch (error) { say(error.message); }
  });
  setDefault?.addEventListener('click', async () => {
    const workspace = serverWorkspaces.find((row) => row.id === select.value);
    if (!workspace) { say('请选择已登记工作区。'); return; }
    try {
      const updated = await service.setDefaultWorkspace(workspace.id);
      await sync(updated.id);
      say(`默认工作区已设为「${updated.name}」；新会话将使用该目录。`);
    } catch (error) { say(error.message); }
  });
  clearDefault?.addEventListener('click', async () => {
    const workspace = serverWorkspaces.find((row) => row.default);
    if (!workspace) { say('当前没有默认工作区。'); return; }
    try {
      const result = await service.clearDefaultWorkspace(workspace.id);
      await sync(serverWorkspaces.find((row) => row.id === select.value)?.id ?? null);
      say(result.cleared ? '已清除默认工作区；新会话回退到服务端启动根目录。'
        : '该工作区已不是默认工作区。');
    } catch (error) { say(error.message); }
  });
  await sync();
}

function sortToolsByName(tools) {
  return tools.map((tool, index) => ({ tool, index })).sort((a, b) => {
    const left = a.tool.schema.function.name;
    const right = b.tool.schema.function.name;
    return left < right ? -1 : left > right ? 1 : a.index - b.index;
  }).map(({ tool }) => tool);
}

function initChrome() {
  document.body.dataset.mode = 'web';
  mountSelectControls();
  mode.textContent = 'Web 模式';


  footer.hidden = true;
  $('loading').textContent = '正在加载 Web 页面…';
  $('skip').onclick = (event) => { event.preventDefault(); $('main').focus(); };
}

function initSidebar(sidebar) {
  const chat = sidebar.querySelector('.new-link');
  chat.href = 'index.html?mode=web#new-session';
  chat.textContent = '＋ 新建会话';
  for (const link of sidebar.querySelectorAll('a')) {
    const url = new URL(link.href);
    url.searchParams.set('mode', 'web');
    if (link !== chat && currentSessionId) url.searchParams.set('session', currentSessionId);
    link.href = url.href;
  }
  sidebar.querySelector('.nav-label').textContent = '工作区';
  const history = $('session-history');
  history.setAttribute('aria-label', '按工作区列出的会话');
  $('global-search').oninput = () => renderSearch($('global-search-results'), searchRows($('global-search').value));
  const settings = sidebar.querySelector('.sidebar-foot');
  settings.setAttribute('aria-label', 'Web 设置');
  settings.querySelector('strong').textContent = 'Web 设置';
  settings.querySelector('small').textContent = '模型与运行环境';
}

async function initChat(runtimeInfo) {
  heading.textContent = '聊天';
  intro.hidden = true;
  const draft = location.hash === '#new-session';
  const initial = draft ? null : sessions.find((s) => s.id === currentSessionId) ?? null;
  let session = initial;
  if (initial?.server) {
    try { session = await hydratedSession(initial); }
    catch (error) { report(`无法加载服务端会话历史：${error.message}`); }
  }
  $('chat-session').textContent = session ? `会话 · ${session.title}` : '尚未创建会话';
  $('operations-title').textContent = '本轮操作';
  document.querySelector('.event-panel .meta').textContent = '工具调用、审批和子代理进度';
  const input = $('message');
  const send = $('send');
  const messages = $('chat-stream');
  const operations = $('operation-stream');
  const operationSearch = $('operation-search');
  input.removeAttribute('maxlength'); // The API limits Unicode code points, not UTF-16 units.
  input.placeholder = '输入任务，Enter 发送，Shift + Enter 换行';
  messages.setAttribute('aria-label', '当前页面的聊天记录');
  const attachButton = $('attach');
  const fileInput = $('attachment-input');
  const attachmentList = $('attachment-list');
  const attachmentHint = $('attachment-hint');
  const modelSelect = $('model-select');
  const permissionSelect = $('permission-select');
  const permissionNote = $('permission-note');
  const workspaceSelect = $('workspace-select');
  const workspaceNote = $('workspace-note');
  const workspaceRows = serverWorkspaces;
  const defaultWorkspace = workspaceRows.find((workspace) => workspace.default) ?? null;
  const rootWorkspace = workspaceRows.find((workspace) => workspace.root) ?? null;
  // The empty option always omits workspace_id from the request.  With a
  // server default that means "use the default"; without one it falls back to
  // the launch root.  An explicitly selectable launch root uses its real
  // registered id so choosing it is not mistaken for the server default.
  workspaceSelect.replaceChildren(
    new Option(defaultWorkspace
      ? `使用服务端默认工作区（${defaultWorkspace.name}）`
      : '启动根目录（未指定工作区）', ''),
    ...workspaceRows.map((workspace) => {
      const suffix = workspace.default ? '（默认）' : '';
      const label = workspace.root
        ? `启动根目录（${workspace.name}${suffix}） · ${workspace.path}`
        : `${workspace.name}${suffix} · ${workspace.path}`;
      return new Option(label, workspace.id);
    }));
  // Only a real server default preselects a registered directory for a new
  // session; an existing server session keeps its own fixed workspace.
  const defaultWorkspaceId = defaultWorkspace?.id ?? '';
  const initialWorkspaceId = session?.server
    ? (session.workspace_id ?? rootWorkspace?.id ?? '')
    : defaultWorkspaceId;
  workspaceSelect.value = [...workspaceSelect.options].some((option) => option.value === initialWorkspaceId)
    ? initialWorkspaceId : '';
  // A created session's directory is fixed by the server; only a new (or
  // tab-local legacy) session may choose its workspace for the first server run.
  workspaceSelect.disabled = Boolean(session?.server) || workspaceRows.length === 0;
  workspaceSelect.closest('label').hidden = Boolean(session?.server);
  if (workspaceNote) {
    workspaceNote.textContent = session?.server
      ? '此会话的实际目录已由服务端固定，默认工作区只影响新会话。'
      : '首轮发送会在所选工作区创建服务端会话；旧标签历史不会上传。';
  }
  const currentWorkspaceId = () => workspaceSelect.value || undefined;
  const capabilities = runtimeInfo?.capabilities ?? {};
  const authorization = capabilities.authorization ?? {};
  const permissionRows = Array.isArray(capabilities.permissions) && capabilities.permissions.length
    ? capabilities.permissions
    : Object.entries(PERMISSION_LABELS).map(([id, label]) => ({ id, label }));
  permissionSelect.replaceChildren(...permissionRows.map((row) =>
    new Option(row.label ?? PERMISSION_LABELS[row.id] ?? row.id, row.id)));
  permissionSelect.value = 'read_only';
  let profiles = [];
  try {
    profiles = (await service.listModelProfiles()).profiles ?? [];
  } catch (error) {
    report(`无法加载模型配置：${error.message}`);
  }
  if (!profiles.length) {
    profiles = [{ id: 'default', label: '默认模型配置', model: '默认模型', default: true }];
  }
  let savedProfile = null;
  try { savedProfile = localStorage.getItem(MODEL_PROFILE_PREF); }
  catch { $('storage-warning').hidden = false; }
  modelSelect.replaceChildren(...profiles.map((profile) =>
    new Option(profile.default ? profile.model : profile.label, profile.id)));
  modelSelect.value = profiles.some((profile) => profile.id === savedProfile) ? savedProfile
    : (profiles.find((profile) => profile.default)?.id ?? profiles[0].id);
  modelSelect.disabled = profiles.length === 0;
  const currentProfile = () => profiles.find((profile) => profile.id === modelSelect.value) ?? null;
  const renderSelection = () => {
    const profile = currentProfile();
    $('chat-model').textContent = profile ? `模型：${profile.label} · ${profile.model}` : '模型：未配置';
    const row = permissionRows.find((item) => item.id === permissionSelect.value);
    const description = row?.description ?? '只读：读取直接执行，写入等操作需要审批。';
    const extra = authorization.note ?? '当前服务仅授权启动时的工作区根目录，区外路径始终拒绝。';
    permissionNote.textContent = `${description} ${extra}`;
  };
  modelSelect.onchange = () => {
    try { localStorage.setItem(MODEL_PROFILE_PREF, modelSelect.value); }
    catch { $('storage-warning').hidden = false; }
    renderSelection();
  };
  permissionSelect.onchange = renderSelection;
  renderSelection();
  let attachments = [];
  // Picks are read asynchronously, so one batch is atomic: the composer refuses
  // to start a round until every file in it has been validated and enqueued.
  // That keeps the frozen per-round snapshot identical to what the user sees,
  // instead of letting a submit race the read and silently drop the file.
  // Batches are serialized because two quick picks would otherwise both pass the
  // per-round limits against the same pre-read array.
  let pendingAttachmentReads = 0;
  let attachmentReadChain = Promise.resolve();
  const attachmentSummary = () => pendingAttachmentReads > 0 ? '正在读取附件…'
    : `文本/代码 · ${attachments.length}/${ATTACHMENT_LIMITS.files} · 每个 ≤ 32 KB`;
  const formatSize = (bytes) => bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB`;
  const renderAttachments = () => {
    attachmentList.replaceChildren(...attachments.map((item) => {
      const remove = el('button', { type: 'button', class: 'icon-button', 'aria-label': `移除附件 ${item.name}` }, '×');
      remove.onclick = () => { attachments = attachments.filter((row) => row.id !== item.id); renderAttachments(); };
      return el('li', { class: 'attachment-chip', 'data-attachment-id': item.id, 'data-status': item.status },
        el('span', { class: 'attachment-name', title: item.name }, item.name),
        el('span', { class: 'meta' }, `${formatSize(item.size)} · ${item.status === 'sending' ? '发送中' : '待发送'}`),
        remove);
    }));
    attachmentList.hidden = attachments.length === 0;
    attachmentHint.textContent = attachmentSummary();
  };
  renderAttachments();
  const attachmentError = (name, reason) => report(`未添加 ${name}：${reason}`);
  const readFiles = async (files) => {
    // Validate the whole pick before touching the visible list: a rejected file
    // must not leave half a batch behind, and the size limits count this batch's
    // accepted files even before they are enqueued.
    const accepted = [];
    for (const file of files) {
      if (attachments.length + accepted.length >= ATTACHMENT_LIMITS.files) {
        report(`最多添加 ${ATTACHMENT_LIMITS.files} 个附件。`); break;
      }
      if (!file.name || file.name.length > 160 || /[\\/\r\n]/.test(file.name)) {
        attachmentError(file.name || '未命名文件', '名称无效或超过 160 个字符。');
        continue;
      }
      const media = (file.type || '').toLowerCase();
      const suffix = file.name.includes('.') ? file.name.split('.').pop().toLowerCase() : '';
      if (!media.startsWith('text/') && !TEXT_ATTACHMENT_MEDIA.has(media)
          && !TEXT_ATTACHMENT_EXTENSIONS.has(suffix)) {
        attachmentError(file.name, '当前 Provider 不支持该类型（仅文本/代码，媒体不会外连）。');
        continue;
      }
      if (file.size > ATTACHMENT_LIMITS.file) { attachmentError(file.name, '单个附件超过 32 KB。'); continue; }
      let content;
      try { content = await file.text(); }
      catch { attachmentError(file.name, '无法读取文本内容。'); continue; }
      if (!content || content.includes('\0')) { attachmentError(file.name, '内容为空或不是可发送的文本。'); continue; }
      const size = new TextEncoder().encode(content).length;
      if (size > ATTACHMENT_LIMITS.file) { attachmentError(file.name, '单个附件超过 32 KB。'); continue; }
      const total = attachments.concat(accepted).reduce((sum, item) => sum + item.size, 0) + size;
      if (total > ATTACHMENT_LIMITS.total) { attachmentError(file.name, '附件总大小超过 128 KB。'); continue; }
      accepted.push({
        id: globalThis.crypto?.randomUUID?.() ?? `a-${Date.now()}-${attachments.length + accepted.length}`,
        name: file.name, media_type: media || 'text/plain', size, content, status: 'ready',
      });
    }
    if (accepted.length) {
      attachments = attachments.concat(accepted);
      renderAttachments();
    }
  };
  const addFiles = async (files) => {
    report();
    pendingAttachmentReads += 1;
    syncComposer();
    // The returned promise settles only after this batch has been fully read,
    // validated and enqueued, and the reading state is released in `finally`
    // even when a read throws.  Chaining keeps two quick picks from racing.
    const run = attachmentReadChain.then(() => readFiles(files));
    attachmentReadChain = run.catch(() => {});
    try {
      await run;
    } finally {
      pendingAttachmentReads = Math.max(0, pendingAttachmentReads - 1);
      syncComposer();
    }
  };
  attachButton.onclick = () => fileInput.click();
  fileInput.onchange = async () => {
    try { await addFiles([...(fileInput.files ?? [])]); }
    finally { fileInput.value = ''; }
  };
  const emptyChat = el('p', { class: 'empty' }, '还没有发送问题。');
  messages.append(emptyChat);
  // Web renders each event incrementally as it arrives. Keep the legacy
  // stream node only for transport/empty-state notices; actual events are
  // rendered inside their owning operation below.
  const eventStream = $('event-stream');
  const eventNote = (text) => eventStream?.replaceChildren(el('p', { class: 'empty' }, text));
  const renderOperations = (rows) => {
    const term = operationSearch.value.trim().toLowerCase();
    const visible = rows.filter((row) => `${operationTitle(row)} ${row.label} ${row.kind} ${row.status} ${operationStatusLabels[row.status] ?? ''} ${row.id} ${row.subagent_summary?.summary ?? ''}`.toLowerCase().includes(term));
    $('operation-results').textContent = `${visible.length} 个操作`;
    const items = visible.map((row) => {
      const displayStatus = operationStatus(row);
      const eventItems = row.events.map((event) => {
        const success = event.success ?? event.payload?.success;
        return el('div', { class: 'event', 'data-event': event.kind ?? event.type },
          el('strong', {}, event.kind ?? event.type),
          el('span', { class: 'meta' }, ` · ${event.timestamp ?? event.created_at ?? ''}`),
          typeof success === 'boolean' && el('span', { class: 'meta' }, ` · 成功：${success ? '是' : '否'}`),
          code(event.payload ?? event));
      });
      const href = operationLink(row);
      const approvalId = operationApprovalId(row);
      return el('article', {
        class: 'operation-item', 'data-operation-id': row.id, 'data-session-id': row.session_id ?? '',
        'data-turn-id': row.turn_id ?? '', 'data-approval-id': approvalId ?? '',
      },
        el('div', { class: 'row-head' }, href ? el('a', { class: 'operation-link row-target', href }, operationTitle(row))
          : el('strong', {}, operationTitle(row)), el('span', { class: `badge ${displayStatus}` }, operationStatusLabels[displayStatus] ?? displayStatus)),
        decisionNote(row),
        operationFailure(row),
        row.subagent_summary?.summary && el('div', { class: 'agent-report' }, el('strong', {}, '子代理'), markdownBody(row.subagent_summary.summary)),
        el('details', {}, el('summary', {}, `过程记录 · ${row.events.length}`), code(row.label), eventItems));
    });
    operations.replaceChildren(...(items.length ? items : [el('p', { class: 'empty' }, '暂无操作。')]));
  };
  const latestOperations = () => {
    for (let i = (session?.turns?.length ?? 0) - 1; i >= 0; i--) {
      const turn = session.turns[i];
      if (turn.events?.length) return projectTurnOperations(session, turn, { index: i });
    }
    return [];
  };
  let currentOperations = latestOperations();
  operationSearch.oninput = () => renderOperations(currentOperations);
  renderOperations(currentOperations);
  // Rounds that are no longer live stay reachable: they are projected from the
  // same persisted payload as the queues, so a history link focuses the exact
  // session/turn/operation instead of the latest round's first row.
  const operationHistory = $('operation-history');
  const recoveryRows = await loadRecoveryOperations(initial).catch(() => []);
  const renderOperationHistory = () => {
    if (!operationHistory) return;
    const rows = session ? [...recoveryRows, ...projectArchivedOperations(session)
      .filter((row) => row.turn_id !== currentOperations[0]?.turn_id)
      .filter((row) => !recoveryRows.some((item) => item.id === row.id))] : [];
    if (!rows.length) {
      operationHistory.replaceChildren(el('p', { class: 'empty' }, session
        ? '还没有历史操作。'
        : '还没有会话操作。'));
      return;
    }
    const groups = []; const byTurn = new Map();
    for (const row of rows) {
      let group = byTurn.get(row.turn_id);
      if (!group) {
        group = { turn_id: row.turn_id, prompt: row.turn_prompt, rows: [] };
        byTurn.set(row.turn_id, group); groups.push(group);
      }
      group.rows.push(row);
    }
    operationHistory.replaceChildren(...groups.map((group) => el('section', {
      class: 'operation-turn', 'data-turn-id': group.turn_id,
      'data-session-id': session.id, 'aria-label': group.turn_id ? `历史轮次 ${group.turn_id}` : '会话检查点与回滚',
    },
      el('p', { class: 'meta turn-label' },
        group.prompt ? `轮次 · ${String(group.prompt).slice(0, 60)}` : (group.turn_id ? `轮次 ${group.turn_id}` : '会话检查点与回滚')),
      el('div', { class: 'operation-links' }, ...group.rows.map((row) => {
        const href = operationLink(row);
        const queue = operationRoute(row);
        return href ? el('a', {
          class: 'operation-link', href, 'data-operation-id': row.id,
          'data-session-id': row.session_id ?? '', 'data-turn-id': row.turn_id,
          'data-approval-id': operationApprovalId(row) ?? '', 'data-queue': queue,
        }, operationTitle(row), el('span', { class: 'meta' }, queue === 'approval' ? '审批' : '操作'), el('span', { class: 'sr-only' }, row.label))
          : el('span', { class: 'meta' }, `${row.label} · 无可用链接`);
      })))));
  };
  renderOperationHistory();
  const conversationSearch = $('conversation-search');
  const conversationResults = $('conversation-results');
  const turnNodes = (turn, region) => {
    const attributes = { 'data-turn-id': turn.id, 'data-turn-region': region, tabindex: '-1' };
    const nodes = [el('article', { ...attributes, class: 'message', id: turnAnchor(session.id, turn) },
      el('strong', {}, '你'), markdownBody(turn.prompt, 'message-text'),
      turn.attachments?.length > 0 && el('p', { class: 'meta turn-attachments' },
        `附件：${turn.attachments.map((item) => `${item.name}（${item.size} B）`).join('、')}`),
      (turn.model || turn.permission) && el('p', { class: 'meta turn-selection' },
        [turn.model && `模型：${turn.model.label ?? turn.model.profile_id} · ${turn.model.model ?? ''}`,
          turn.permission && `权限：${PERMISSION_LABELS[turn.permission] ?? turn.permission}`]
          .filter(Boolean).join(' · ')))];
    for (const reply of [...(turn.earlierResponses ?? []), turn.response]) {
      if (!reply) continue;
      const article = el('article', { ...attributes, class: 'message update' }, el('strong', {}, 'Harness'));
      const body = markdownBody(reply, 'message-text');
      article.append(body); nodes.push(article);
    }
    if (turn.failure) nodes.push(el('p', { class: 'operation-failure' }, turn.failure));
    return nodes;
  };
  const renderHistory = (follow = false) => {
    const oldTop = messages.scrollTop;
    const nearBottom = messages.scrollHeight - messages.clientHeight - oldTop < 40;
    if (!session) {
      messages.replaceChildren(el('p', { class: 'empty' }, '还没有发送问题。'));
      return;
    }
    const query = conversationSearch?.value.trim() ?? '';
    const turns = (session.turns ?? []).filter((turn) => sessionTurnMatches(turn, query));
    const latest = latestTurn(session);
    const current = turns.filter((turn) => turn === latest);
    const previous = turns.filter((turn) => turn !== latest);
    if (conversationResults) {
      conversationResults.replaceChildren();
      if (query) conversationResults.textContent = turns.length ? `${turns.length} 个匹配轮次` : '没有匹配轮次。';
    }
    const blocks = [];
    if (previous.length) blocks.push(el('div', {
      class: 'turn-history', 'data-turn-history': '',
    }, ...previous.flatMap((turn) => turnNodes(turn, 'history'))));
    if (current.length) blocks.push(el('div', {
      class: 'turn-current', 'data-turn-region': 'current',
    }, ...current.flatMap((turn) => turnNodes(turn, 'current'))));
    messages.replaceChildren(...(blocks.length ? blocks
      : [el('p', { class: 'empty' }, query ? '没有匹配轮次。' : '还没有发送问题。')]));
    messages.scrollTop = query ? 0 : (follow || nearBottom ? messages.scrollHeight : oldTop);
  };
  conversationSearch?.addEventListener('input', () => renderHistory(true));
  renderHistory();

  const renderEvents = (rows, runId = '') => {
    events.replaceChildren(el('p', { class: 'meta' }, runId ? `运行 ID：${runId}` : '本轮事件'),
      ...(rows.length ? rows.map(({ seq, kind, name, status, approved, success }) =>
        el('article', { class: 'event', 'data-event': kind }, el('h3', {}, `#${seq} ${kind}`),
          el('p', { class: 'meta' }, [name, status, typeof approved === 'boolean' && `策略允许：${approved ? '是' : '否'}`,
            typeof success === 'boolean' && `成功：${success ? '是' : '否'}`].filter(Boolean).join(' · ')))) :
        [el('p', { class: 'empty' }, '本轮没有返回事件。')]));
    events.scrollTop = 0;
  };
  let busy = false;
  // One place decides what the composer allows: a running round, a pick still
  // being read, both, or neither.  The button label doubles as the visible
  // feedback while files are read, so a click or Enter cannot start a round
  // whose snapshot is missing the chosen file.
  const syncComposer = () => {
    const reading = pendingAttachmentReads > 0;
    send.disabled = busy || reading;
    input.readOnly = busy;
    attachButton.disabled = busy || reading;
    permissionSelect.disabled = busy;
    modelSelect.disabled = busy || profiles.length === 0;
    workspaceSelect.disabled = busy || Boolean(session?.server) || workspaceRows.length === 0;
    send.textContent = busy ? '等待结果…' : reading ? '正在读取附件…' : '发送';
    attachmentHint.textContent = attachmentSummary();
  };
  const setBusy = (state) => { busy = state; syncComposer(); };
  syncComposer();
  $('composer').onsubmit = async (event) => {
    event.preventDefault();
    if (busy) return;
    if (pendingAttachmentReads > 0) {
      // A pick is still being read: starting now would freeze a snapshot without
      // that file and then clear the chip the user is looking at.
      report('附件正在读取，读取完成后才能发送。');
      announced('附件正在读取，请稍候。');
      return;
    }
    const prompt = input.value.trim();
    const selection = currentProfile();
    const profileId = modelSelect.value || undefined;
    const permission = permissionSelect.value;
    const selectedWorkspace = session?.server ? undefined : currentWorkspaceId();
    // The explicit per-round snapshot: only these attachments travel with this
    // request.  Filenames stay display labels; nothing is written to disk.
    const sendingIds = attachments.map((item) => item.id);
    const sending = attachments.map((item) => ({
      name: item.name, media_type: item.media_type, size: item.size, content: item.content,
    }));
    report();
    if (!prompt || Array.from(prompt).length > 8192) {
      report('请输入 1–8192 个字符。');
      input.focus();
      return;
    }
    setBusy(true);
    attachments = attachments.map((item) => ({ ...item, status: 'sending' }));
    renderAttachments();
    announced('正在运行本轮。');
    eventNote('正在运行，等待本轮事件…');
    const wasServerSession = Boolean(session?.server);
    const priorTurnCount = session?.turns?.length ?? 0;
    if (!session) {
      session = createSession();
      currentSessionId = session.id;
      history.replaceState(null, '', sessionUrl(session.id));
      $('chat-session').textContent = `会话 · ${session.title}`;
    }
    // The server names every new session from the first prompt.  The tab cache
    // mirrors that only for a local-only record; a server-backed title stays
    // authoritative and is refreshed after the round.
    if (!session.server) autoNameBrowserSession(session, prompt);
    renderNavigation();
    $('chat-session').textContent = `会话 · ${session.title}`;
    const ownerId = currentSessionId;
    const turn = {
      id: stableTurnId(), prompt, response: '', events: [], created_at: Date.now(), status: 'running',
      attachments: sending.map(({ name, media_type, size }) => ({ name, media_type, size })),
      model: selection ? { profile_id: selection.id, label: selection.label, model: selection.model }
        : { profile_id: profileId },
      permission,
    };
    const record = ensureLocalRecord(session);
    // A legacy tab transcript keeps its local title when its first server run
    // creates a same-id session; nothing from the local turns is uploaded.
    if (!wasServerSession && priorTurnCount > 0) record.keep_title = true;
    session.turns.push(turn);
    if (record.turns !== session.turns) record.turns.push(turn);
    session.updated_at = Date.now();
    record.updated_at = session.updated_at;
    saveLocalSessions();
    renderHistory(true);
    renderOperationHistory();
    const streamEvents = [];
    const owner = { id: ownerId, title: session.title };
    const projectLive = (runId) => projectTurnOperations(owner,
      { ...turn, run_id: turn.run_id ?? runId ?? null, events: streamEvents }, { turnId: turn.id });
    let streamResult;
    try {
      await service.runStream(prompt, {
        onEvent: (event) => {
          streamEvents.push(event);
          if (event.run_id && !turn.run_id) {
            turn.run_id = event.run_id;
            turn.id = event.run_id;
            saveLocalSessions();
          }
          currentOperations = projectLive(event.run_id);
          renderOperations(currentOperations);
          if (streamEvents.length === 1) renderOperationHistory();
        },
        onResult: (result, rows) => {
          streamResult = result;
          if (Array.isArray(rows) && rows.length) streamEvents.splice(0, streamEvents.length, ...rows);
        },
      }, requestTools(), { sessionId: ownerId, profileId, permission,
        workspaceId: selectedWorkspace,
        attachments: sending.map(({ name, media_type, content }) => ({ name, media_type, content })) });
      const result = streamResult;
      if (!result) throw new Error('未收到本轮结果。');
      const rows = streamEvents;
      const waiting = result.error === 'approval_required';
      const error = waiting ? null : result.error
        ? (result.error === 'tool_denied' ? '工具被服务端拒绝，本轮已结束。' : 'Agent 未能完成本轮。') : null;
      turn.run_id = result.run_id;
      // Adopting the durable run id as the turn id keeps chat anchors and
      // operation links stable across a reload and a second tab.
      if (result.run_id) turn.id = result.run_id;
      turn.status = waiting ? 'waiting_approval' : result.success ? 'completed' : 'failed';
      if (result.success) turn.response = result.response || '（本轮无文本答复）';
      else if (waiting) {
        turn.approval_id = rows.find((event) => event.kind === 'approval_required')?.approval_id ?? null;
        turn.response = '本轮已暂停，等待审批。请到审批队列批准或拒绝后继续。';
        report();
      } else {
        turn.response = error;
        report(error);
      }
      turn.events = rows; session.updated_at = Date.now(); record.updated_at = session.updated_at;
      saveLocalSessions();
      // The accepted prompt created/located the real SQLite session.  Reloading
      // the registry makes the sidebar group it under its fixed workspace and
      // adopts the server title (which the local cache may only mirror).
      try {
        await refreshServerHistory();
        const fresh = sessions.find((row) => row.id === ownerId);
        if (fresh) {
          const next = {
            title: fresh.title, title_source: fresh.title_source,
            server: fresh.server, workspace_id: fresh.workspace_id, cwd: fresh.cwd,
            status: fresh.status, created_at: fresh.created_at, updated_at: fresh.updated_at,
          };
          // A chat view of a tab-origin record is the record itself; storing a
          // `local` self-reference would make the cache circular.
          if (fresh.local && fresh.local !== session) next.local = fresh.local;
          if (record.keep_title) {
            next.title = record.title;
            next.title_source = record.title_source;
          }
          Object.assign(session, next);
        }
      } catch (refreshError) {
        announced(`本轮状态已更新，但无法刷新服务端会话列表：${refreshError.message}`);
      }
      if (session.server) {
        workspaceSelect.disabled = true;
        workspaceSelect.closest('label').hidden = true;
        if (workspaceNote) workspaceNote.textContent = '此会话的实际目录已由服务端固定，默认工作区只影响新会话。';
      }
      $('chat-session').textContent = `会话 · ${session.title}`;
      renderNavigation();
      // Only a completed round or an approval pause consumes the explicit
      // attachment snapshot and the draft.  A failed terminal frame keeps both,
      // with the attachments back in the ready state, so the user can correct
      // and submit the same round again; the failed turn keeps its error/events.
      if (result.success || waiting) {
        input.value = '';
        // Consume exactly the frozen snapshot; anything picked after this round
        // started (and therefore not sent) stays in the draft.
        const sent = new Set(sendingIds);
        attachments = attachments.filter((item) => !sent.has(item.id));
        renderAttachments();
      } else {
        attachments = attachments.map((item) => ({ ...item, status: 'ready' }));
        renderAttachments();
      }
      // The terminal frame carries only the last answer. Read the same ordered
      // messages used on reload when a turn includes multiple model calls.
      if (turn.run_id && (result.iterations > 1 || turn.status !== 'completed' ||
          rows.some(row => ['tool_requested', 'tool_failed', 'subagent_started'].includes(row.kind) || row.name === 'write_file' || row.status === 'error'))) {
        try {
          const durable = turnForRun({ turns: turnsFromServerDetail(await service.getSession(ownerId)) }, turn.run_id);
          if (durable) {
            turn.calls = durable.calls;
            turn.failure = durable.failure;
            turn.earlierResponses = durable.earlierResponses;
            if (durable.response || durable.failure) turn.response = durable.response;
            if (durable.failure) report();
          }
        } catch { /* The stream remains available if history cannot be read. */ }
      }
      if (turn.events.length) currentOperations = projectTurnOperations(owner, turn, { turnId: turn.id });
      renderOperations(currentOperations);
      renderOperationHistory();
      eventStream.replaceChildren();
      if (ownerId === currentSessionId) renderHistory();
      announced(result.success ? '已收到本轮答复和事件。'
        : waiting ? '本轮已暂停，等待审批。' : '本轮失败；草稿和附件已保留。');
    } catch (cause) {
      // A rejected or interrupted request keeps the draft and the unsent
      // attachments so the user can correct and send again.
      attachments = attachments.map((item) => ({ ...item, status: 'ready' }));
      renderAttachments();
      turn.events = streamEvents;
      turn.run_id = streamEvents[0]?.run_id ?? turn.run_id ?? null;
      if (turn.run_id) turn.id = turn.run_id;
      turn.status = 'failed';
      if (streamEvents.length) {
        currentOperations = projectTurnOperations(owner, turn, { turnId: turn.id });
        renderOperations(currentOperations);
        eventNote('本轮连接中断；已保留收到的事件。');
      } else {
        eventNote('未收到新操作，保留上次记录。');
      }
      turn.response = cause.message;
      session.updated_at = Date.now();
      record.updated_at = session.updated_at;
      saveLocalSessions();
      if (ownerId === currentSessionId) renderHistory();
      report(cause.message);
      announced('未收到本轮结果；草稿和附件已保留。');
    } finally {
      setBusy(false);
    }
  };
  bindChatInput(input, $('composer'));
}

const sessionName = (id) => sessions.find((row) => row.id === id)?.title || id || '未命名会话';
function operationStatus(row) {
  if (row.status === 'error' || row.call?.status === 'failed') return 'failed';
  if (row.status === 'running') {
    const terminal = row.events?.findLast((event) => ['tool_completed', 'tool_failed', 'tool_denied'].includes(event.kind));
    if (terminal) return { tool_completed: 'completed', tool_failed: 'failed', tool_denied: 'denied' }[terminal.kind];
  }
  if (row.status === 'running' && row.turn_status === 'waiting_approval'
      && (row.label === 'turn_started' || operationApprovalId(row))) return 'waiting_approval';
  return row.status;
}

function markdownBody(value, className = '') {
  return el('div', { class: `markdown ${className}`.trim() }, renderMarkdown(value, document));
}

function operationFailure(row) {
  if (!['failed', 'error', 'denied'].includes(operationStatus(row)) && row.call?.status !== 'failed') return null;
  const file = row.call?.arguments?.file_path;
  const read = row.label === 'read_file' || row.call?.tool_name === 'read_file';
  const hint = read && /[.](docx|xlsx|pptx|pdf|zip|png|jpg)$/i.test(file ?? '')
    ? '此工具仅读取 UTF-8 文本，请先将文档导出为文本。'
    : read ? '无法读取文件，请检查路径、访问权限和 UTF-8 编码。'
      : row.status === 'denied' ? '审批未通过。' : '执行失败，未记录具体原因。';
  return el('p', { class: 'operation-failure' }, row.failure || [file, hint].filter(Boolean).join(' · '));
}

function approvalOrigin(status) {
  return ({ approved: '人工已批准', denied: '人工已拒绝', automatic: '自动放行' })[status];
}

function childForWrite(row) {
  return detailCache.get(row.session_id)?.subagents?.find(agent =>
    agent.parent_run_id === row.turn_id && row.call_id?.startsWith(agent.id + ':'));
}

function decisionNote(row) {
  const label = row.call?.automatic ? '自动放行' : approvalOrigin(row.call?.decision ?? row.approval_status);
  if (label) return el('span', { class: 'meta decision-note' }, label);
  if (row.call?.tool_name === 'write_file' && ['success', 'completed'].includes(row.call.status)) {
    return el('span', { class: 'meta decision-note' }, '审批来源未知');
  }
  return null;
}

function operationTitle(row) {
  if (row.kind === 'checkpoint' && row.checkpoint?.kind === 'write' && row.checkpoint.target) {
    return pointTitle(row.checkpoint);
  }
  if (row.kind === 'checkpoint' && row.label?.startsWith('before write ')) return `写入 ${row.label.slice(13)} 前`;
  if (row.kind === 'checkpoint' && row.label === row.id) {
    const phase = row.events?.find((event) => event.kind === 'checkpoint_created')?.phase;
    return phase ? '保存会话进度' : '创建检查点';
  }
  if (Object.hasOwn(toolLabels, row.label)) return toolLabels[row.label][0];
  const events = { user_query: '处理请求', turn_started: '本轮对话', turn_completed: '完成对话', model_call: '请求模型',
    turn_finished: '完成对话', tool_started: '调用工具', approval_requested: '请求审批' };
  return Object.hasOwn(events, row.label) ? events[row.label] : row.label;
}

const approvalLabels = {
  pending: '待决定', approved: '已批准', denied: '已拒绝', expired: '已过期', cancelled: '已取消',
};
const operationStatusLabels = {
  open: '进行中', idle: '空闲', active: '使用中', pending: '待处理', pending_approval: '待审批', waiting_approval: '等待审批', running: '运行中',
  completed: '已完成', success: '成功', failed: '失败', approved: '已批准', denied: '已拒绝',
  partial: '部分失败', expired: '已过期', cancelled: '已取消', created: '已创建', dispatched: '已派发', unknown: '未知',
};
const auditLabels = { approval_decided: '审批决定', rollback_performed: '检查点回滚' };

async function loadRecoveryOperations(session) {
  if (!session?.server) return [];
  const [points, audits] = await Promise.all([
    service.listCheckpoints(session.id), service.listAudits({ session_id: session.id, limit: 1000 }),
  ]);
  return projectRecoveryOperations(session, points.filter(point => !point.archived), audits);
}
const stamp = (value) => value ? new Date(value).toLocaleString('zh-CN') : '—';
const detailOf = (value) => {
  try { return typeof value === 'string' ? JSON.parse(value) : (value ?? {}); }
  catch { return {}; }
};

function leaveQueueFocus(select) {
  const url = new URL(location.href);
  for (const key of ['operation', 'approval', 'turn', 'rollback', 'session']) url.searchParams.delete(key);
  if (select.value !== 'all') url.searchParams.set('session', select.value === 'current' ? currentSessionId : select.value.slice(3));
  url.searchParams.set('scope', select.value === 'all' ? 'all' : 'current');
  location.assign(url.href);
}

function queueScope(id) {
  const select = $(id);
  select.dataset.sessionSearch = 'true';
  select.replaceChildren(el('option', { value: 'all' }, '全部会话'),
    ...sessions.map(session => el('option', { value: session.id === currentSessionId ? 'current' : 'id:' + session.id },
      [sessionWorkspace(session)?.name, session.title].filter(Boolean).join(' / '))));
  select.disabled = !sessions.length;
  const params = new URLSearchParams(location.search);
  if (params.get('scope') === 'current' && currentSessionId) select.value = 'current';
  return select;
}

function matchesScope(select, row) {
  return select.value === 'all' || row.session_id === (select.value === 'current' ? currentSessionId : select.value.slice(3));
}

function auditSource(row) {
  const data = detailOf(row.detail);
  const snapshot = detailCache.get(row.session_id);
  const approval = snapshot?.approvals?.find(item => item.id === data.approval_id);
  const checkpoint = snapshot?.events?.find(event => data.checkpoint_id && event.checkpoint_id === data.checkpoint_id);
  return { ...row, run_id: approval?.run_id ?? data.run_id ?? checkpoint?.run_id };
}

function sourceOf(row) {
  const session = sessions.find(item => item.id === row.session_id);
  const detail = detailCache.get(row.session_id);
  const workspace = session && sessionWorkspace(session, detail);
  const agent = detail?.subagents?.find(item => item.id === row.run_id);
  const id = row.turn_id || row.parent_run_id || agent?.parent_run_id || row.run_id;
  const turn = turnForRun(session, id);
  return {
    workspace: workspace?.name || (session && !session.server ? '本标签页' : '未关联工作区'),
    workspaceId: workspace?.id ?? session?.workspace_id,
    session: sessionName(row.session_id), id,
    prompt: turn?.prompt || row.turn_prompt, index: turn ? session.turns.indexOf(turn) : row.turn_index,
    time: turn?.created_at ?? row.created_at, agent,
  };
}

function queueGroups(rows, renderItem) {
  const spaces = new Map();
  for (const row of rows) {
    const origin = sourceOf(row);
    const key = origin.workspaceId ?? origin.workspace;
    if (!spaces.has(key)) spaces.set(key, { name: origin.workspace, sessions: new Map() });
    const grouped = spaces.get(key).sessions;
    if (!grouped.has(row.session_id)) grouped.set(row.session_id, { title: origin.session, groups: new Map() });
    const groups = grouped.get(row.session_id).groups;
    if (!groups.has(origin.id)) groups.set(origin.id, { origin, items: [] });
    groups.get(origin.id).items.push(row);
  }
  return [...spaces.values()].map(space => el('section', { class: 'queue-workspace' },
    el('h3', { class: 'workspace-heading' }, space.name),
    ...[...space.sessions.values()].map(({ title, groups }) => el('section', { class: 'queue-session' },
      el('h4', { class: 'session-heading' }, title),
      ...turnGroups(groups, renderItem)))));
}

function turnGroups(groups, renderItem) {
  return [...groups.values()].map(({ origin, items }) => {
    const turn = origin.id;
    const first = items[0];
    const prompt = String(origin.prompt ?? '').replace(/\s+/g, ' ').trim();
    const chars = Array.from(prompt);
    const summary = chars.length > 76 ? chars.slice(0, 76).join('') + '…' : prompt;
    const round = Number.isInteger(origin.index) ? `第 ${origin.index + 1} 轮` : '';
    const meta = [stamp(origin.time), `${items.length} 项`];
    return el('section', { class: 'queue-group' },
      el('header', { class: 'queue-heading' },
        el('div', {}, el('div', { class: 'queue-meta' },
          round && el('span', { class: 'queue-round' }, round),
          el('span', { class: 'meta' }, meta.filter(Boolean).join(' · '))),
          el('h3', {}, summary || (turn ? '未找到原消息' : '会话检查点与回滚'))),
        route !== 'audit' && turn && summary && el('a', { class: 'secondary-link',
          href: searchHref({ session_id: first.session_id, anchor: turnAnchor(first.session_id, turn) }, location),
        }, '查看对话')),
      ...items.map(renderItem));
  });
}

async function initTasks() {
  heading.textContent = '操作队列';
  intro.textContent = '按会话查看执行进度和历史记录。';
  const params = new URLSearchParams(location.search);
  const requestedOperation = params.get('operation');
  const requestedApproval = params.get('approval');
  const requestedTurn = params.get('turn');
  const requestedSession = params.get('session');
  const focusRequested = Boolean(requestedOperation || requestedApproval || requestedTurn);
  const search = $('operation-search');
  const scopeFilter = queueScope('operation-scope');
  const statusFilter = $('operation-status');
  const notice = $('operation-notice');
  // A queue link owns the initial view: stale filters must not hide its target.
  if (focusRequested) {
    search.value = ''; scopeFilter.value = sessions.some(s => s.id === requestedSession) ? 'current' : 'all'; statusFilter.value = '';
  }
  const recoverySessions = sessions.filter(session => session.server);
  const [recoveryRows] = await Promise.all([
    Promise.all(recoverySessions.map((session) => loadRecoveryOperations(session).catch(() => []))),
    hydrateServerSessionViews(),
  ]);
  // Only ordinary operations belong here.  A call with a real approval id is
  // routed to the approval queue by operationLink, so rendering it here too
  // would show the same call in both queues.
  const recovered = recoveryRows.flat();
  const ordinary = projectHistoryOperations(sessions).filter((row) => operationRoute(row) === 'operation');
  const byCheckpoint = new Map(ordinary.filter(row => row.kind === 'checkpoint' && row.turn_id)
    .map(row => [JSON.stringify([row.session_id, row.id]), row]));
  for (const row of recovered) {
    const source = byCheckpoint.get(JSON.stringify([row.session_id, row.id]));
    if (source && row.kind === 'checkpoint') {
      row.turn_id = source.turn_id;
      row.turn_prompt = source.turn_prompt;
      row.turn_index = source.turn_index;
    }
  }
  const recoveryKeys = new Set(recovered.map((row) => JSON.stringify([row.session_id, row.id])));
  const allRows = [...recovered, ...ordinary.filter((row) => !recoveryKeys.has(JSON.stringify([row.session_id, row.id])))]
    .sort((a, b) => (Number(b.created_at) || 0) - (Number(a.created_at) || 0));
  const statuses = [...new Set(allRows.map(operationStatus).filter(Boolean))];
  statusFilter.replaceChildren(el('option', { value: '' }, '全部状态'),
    ...statuses.map((status) => el('option', { value: status }, operationStatusLabels[status] ?? status)));
  const resolved = focusRequested ? resolveOperationTarget(allRows,
    { session_id: requestedSession, operation_id: requestedOperation, approval_id: requestedApproval, turn_id: requestedTurn }) : null;
  // An explicit operation/approval id must resolve to itself.  Falling back to
  // any row of the same turn would silently focus a different operation (or the
  // other session's reused call id) and report success for a stale link.
  const target = resolved ?? (focusRequested && requestedTurn && !requestedOperation && !requestedApproval
    ? allRows.find((row) => row.turn_id === requestedTurn
      && (requestedSession == null || row.session_id === requestedSession)) ?? null
    : null);
  let focused = false;
  const updateNotice = () => {
    if (!notice) return;
    notice.replaceChildren();
    if (!focusRequested) { notice.hidden = true; return; }
    notice.hidden = false;
    if (target) {
      notice.append(operationTitle(target), el('details', {}, el('summary', {}, '记录编号'), code([target.turn_id, target.id].filter(Boolean))));
    } else {
      notice.append('找不到该历史操作；它可能来自已清理的旧会话、已过期的审批，或在另一个标签页中创建。');
    }
    const clear = el('button', { type: 'button', class: 'button' }, '显示全部操作');
    clear.onclick = () => {
      const url = new URL(location.href);
      for (const key of ['operation', 'approval', 'turn']) url.searchParams.delete(key);
      location.assign(url.href);
    };
    notice.append(' ', clear);
  };
  const visible = () => {
    if (target) return [target];
    const term = search.value.trim().toLowerCase();
    return allRows.filter((row) => {
      if (!matchesScope(scopeFilter, row)) return false;
      if (statusFilter.value && operationStatus(row) !== statusFilter.value) return false;
      if (!term) return true;
      // Concatenate every searchable field first: including a per-field
      // `includes` call inside the template would turn the predicate into a
      // non-empty string and keep every row for any keyword.
      const text = `${row.id} ${operationTitle(row)} ${row.label} ${row.kind} ${row.status} ${operationStatusLabels[row.status] ?? ''} ${row.session_id} ${row.session_title ?? ''} ` +
        `${row.turn_prompt ?? ''} ${row.turn_id ?? ''} ${row.progress ?? ''} ` +
        `${(row.tool_calls ?? []).map(({ tool_name, name }) => tool_name ?? name).join(' ')}`;
      return text.toLowerCase().includes(term);
    });
  };
  const render = () => {
    updateNotice();
    const rows = visible();
    $('operation-list').replaceChildren(...(rows.length ? queueGroups(rows, (row) => {
      const displayStatus = operationStatus(row);
      const href = operationLink(row);
      const approvalId = operationApprovalId(row);
      // Same classification as the generated link: an operation that has an
      // approval record is labelled and routed as an approval, never repeated
      // as an ordinary operation.
      const needsApproval = operationRoute(row) === 'approval';
      const eventItems = (row.events ?? []).map((event) => el('div', {
        class: 'event', 'data-event': event.kind ?? event.type,
      }, el('strong', {}, event.kind ?? event.type),
        el('span', { class: 'meta' }, ` · ${event.timestamp ?? event.created_at ?? ''}`),
        code(event)));
      return el('article', {
        class: 'item stack operation-item', 'data-operation-id': row.id, 'data-session-id': row.session_id,
        'data-turn-id': row.turn_id ?? '', 'data-status': displayStatus,
        'data-approval-id': approvalId ?? '', 'data-requires-approval': needsApproval ? 'true' : 'false',
        tabindex: '-1',
      },
        el('div', { class: 'row-head' },
          href ? el('a', { class: 'operation-link row-target', href }, operationTitle(row)) : el('strong', {}, operationTitle(row)),
          el('span', { class: `badge ${displayStatus}` }, operationStatusLabels[displayStatus] ?? displayStatus)),
        el('div', { class: 'operation-context' }, operationFailure(row), decisionNote(row),
          row.progress != null && el('span', { class: 'meta' }, `进度：${row.progress}`),
          row.subagent_summary?.prompt && el('span', { class: 'meta' }, agentSummary(row.subagent_summary.prompt)),
          row.call?.arguments?.file_path && !row.failure && el('span', { class: 'meta' }, row.call.arguments.file_path)),
        el('time', { class: 'meta operation-time', title: preciseStamp(row.created_at) },
          row.created_at ? preciseStamp(row.created_at).split(' ').at(-1) : '—'),
        (row.checkpoint_id || row.recovery) && el('div', { class: 'actions' },
          row.checkpoint_id && el('a', { href: checkpointUrl(row.session_id, row.checkpoint_id, row.recovery && row.id) },
            row.recovery ? '查看回滚结果' : '预览检查点'),
          row.recovery && el('a', { href: rollbackAuditUrl(row.session_id, row.id) }, '查看回滚审计')),
        row.recovery && el('p', { class: 'meta' }, recoveryCounts(row.recovery.counts)),
        (eventItems.length > 0 || row.subagent_summary?.summary) && el('details', {},
          el('summary', {}, `过程记录 · ${eventItems.length}`),
          row.subagent_summary?.summary && el('div', { class: 'agent-report' }, markdownBody(row.subagent_summary.summary)),
          ...eventItems));
    }) : [el('p', { class: 'empty' }, focusRequested && !target
      ? '没有可定位的操作；可清除链接筛选后查看全部历史。' : '没有符合筛选条件的操作。')]));
    const results = $('operation-results');
    if (results) results.textContent = `${rows.length} 个操作`;
    announced(`共 ${rows.length} 条操作记录。`);
    // The page shell becomes visible after the route init returns; focusing a
    // hidden node would leave activeElement on body and lose the deep-link cue.
    setTimeout(focusRow, 0);
  };
  const focusRow = () => {
    if (!target || focused) return;
    const node = [...$('operation-list').querySelectorAll('[data-operation-id]')]
      .find((item) => item.dataset.operationId === String(target.id));
    if (!node) return;
    focused = true;
    node.dataset.focused = 'true';
    node.setAttribute('aria-current', 'true');
    node.scrollIntoView({ block: 'center' });
    node.focus({ preventScroll: true });
  };
  search.oninput = render;
  scopeFilter.onchange = () => {
    if (!focusRequested) return render();
    leaveQueueFocus(scopeFilter);
  };
  statusFilter.onchange = render;
  render();
}

async function initApprovals() {
  heading.textContent = '审批队列';
  intro.textContent = '核对目标和操作内容，再决定是否允许执行。';
  const params = new URLSearchParams(location.search);
  const requestedApproval = params.get('approval');
  const requestedOperation = params.get('operation');
  const requestedSession = params.get('session');
  const focusRequested = Boolean(requestedApproval || requestedOperation);
  const search = $('approval-search');
  const scopeFilter = queueScope('approval-scope');
  const statusFilter = $('approval-filter');
  const operationFilter = $('approval-operation');
  const notice = $('approval-notice');
  // Queue links must not be hidden by a filter left over from another visit.
  if (focusRequested) {
    search.value = ''; scopeFilter.value = sessions.some(s => s.id === requestedSession) ? 'current' : 'all'; statusFilter.value = ''; operationFilter.value = '';
  }
  let approvals = [];
  let automatic = [];
  let audits = [];

  const renderAudits = () => {
    const target = $('approval-audit');
    if (!target) return;
    const decisions = audits.filter((row) => matchesScope(scopeFilter, row) && row.action === 'approval_decided').slice().reverse();
    target.replaceChildren(...(decisions.length ? queueGroups(decisions.map(auditSource), (row) => {
      const detail = detailOf(row.detail);
      return el('article', { class: 'item stack', 'data-audit-id': row.id, 'data-session-id': row.session_id ?? '' },
        el('div', { class: 'row-head' }, el('strong', {}, auditLabels[row.action] ?? row.action),
          el('span', { class: `badge ${detail.decision ?? ''}` }, approvalOrigin(detail.decision) ?? approvalLabels[detail.decision] ?? detail.decision ?? '—')),
        el('p', { class: 'meta' }, `${row.actor} · ${stamp(row.created_at)} · ${detail.tool_name ?? '工具'}`),
        el('details', {}, el('summary', {}, '审计详情'), code(row.detail)));
    }) : [el('p', { class: 'empty' }, '没有审批审计记录。')]));
  };

  // One resolution result drives the visible rows, the notice and the focus so
  // a deep link can never claim a target it did not isolate.  The approval id is
  // authoritative; an older link only carries the operation (call) id, which
  // the offline demo reuses in every round, so a bare call id stays ambiguous.
  const resolveRequested = () => {
    if (!focusRequested) return { candidates: [], target: null };
    const scoped = requestedSession != null
      ? approvals.filter((row) => row.session_id === requestedSession) : approvals;
    let candidates;
    if (requestedApproval) {
      candidates = scoped.filter((row) => row.id === requestedApproval);
    } else {
      // Prefer a real approval id stored in the operation slot and fall back to
      // the call/run ids only when no approval id matches.
      const byApproval = scoped.filter((row) => row.id === requestedOperation);
      candidates = byApproval.length ? byApproval
        : scoped.filter((row) => row.call_id === requestedOperation || row.run_id === requestedOperation);
    }
    return { candidates, target: candidates.length === 1 ? candidates[0] : null };
  };

  const matchesFilters = () => [...approvals, ...automatic].sort((a, b) => b.created_at - a.created_at).filter((row) => {
    if (!matchesScope(scopeFilter, row)) return false;
    if (statusFilter.value && row.status !== statusFilter.value) return false;
    if (operationFilter.value.trim() && !`${row.id} ${row.call_id}`.includes(operationFilter.value.trim())) return false;
    const term = search.value.trim().toLowerCase();
    return !term || `${row.turn_prompt ?? ''} ${toolLabels[row.tool_name]?.[0] ?? ''} ${sessionName(row.session_id)} ${row.tool_name} ${row.session_id} ${row.run_id} ${row.id} ${row.call_id} ${row.description ?? ''} ${row.status}`
      .toLowerCase().includes(term);
  });

  const commitOutcome = async (row, outcome) => {
    const history = loadSessionHistory();
    const target = history.find((session) => session.id === row.session_id);
    // A refreshed tab only has the persisted turn.  Prefer the saved run id and
    // fall back to a run id found in the redacted events of an older record.
    const turn = turnForRun(target, row.run_id)
      ?? target?.turns?.find((item) => (item.events ?? []).some((event) => event?.run_id === row.run_id));
    if (!turn) {
      if (sessions.some((session) => session.id === row.session_id && session.server)) {
        // The server already persisted this decision and its turn; a tab
        // without the old local record just reloads the durable list.
        detailCache.delete(row.session_id);
        await refreshServerHistory();
        renderNavigation();
        announced('审批已记录；聊天历史将从服务端重新读取。');
        return;
      }
      report('审批已记录，但本标签页找不到对应的原始轮次；操作历史仍保留在操作队列。');
      return;
    }
    turn.run_id = row.run_id;
    turn.status = outcome.error === 'approval_required' ? 'waiting_approval'
      : outcome.result.success ? 'completed' : 'failed';
    turn.approval_id = outcome.error === 'approval_required'
      ? (outcome.pending_approval?.id ?? turn.approval_id ?? row.id) : (turn.approval_id ?? row.id);
    if (Array.isArray(outcome.events)) turn.events = outcome.events;
    if (outcome.error === 'approval_required') turn.response = '本轮已暂停，等待审批。请到审批队列批准或拒绝后继续。';
    else if (outcome.result.success) turn.response = outcome.result.response || '（本轮无文本答复）';
    else turn.response = row.status === 'denied' || outcome.error ? '审批未通过，本轮已结束且工具未执行。' : 'Agent 未能完成本轮。';
    target.updated_at = Date.now();
    localSessions = history;
    saveLocalSessions();
    renderNavigation();
  };

  let focused = false;
  const focusTargetRow = (target) => {
    if (!target || focused) return;
    const node = [...$('approval-list').querySelectorAll('[data-approval-id]')]
      .find((item) => item.dataset.approvalId === target.id);
    if (!node) return;
    focused = true;
    node.dataset.focused = 'true';
    node.setAttribute('aria-current', 'true');
    node.querySelector('details')?.setAttribute('open', '');
    node.scrollIntoView({ block: 'center' });
    node.focus({ preventScroll: true });
  };
  const updateNotice = ({ candidates, target: match }) => {
    if (!notice) return;
    notice.replaceChildren();
    if (!focusRequested) { notice.hidden = true; return; }
    notice.hidden = false;
    if (match) {
      notice.append('审批详情', el('details', {}, el('summary', {}, '审批编号'), code(match.id)));
    } else if (candidates.length) {
      // An old operation-only link can match the same reused call id in several
      // rounds.  Keep every candidate so the user can tell them apart and never
      // mark an arbitrary row as located.
      notice.append(`旧链接匹配多个轮次（${candidates.map((row) => row.id).join('、')}）；` +
        '请从下列候选中选择，或改用包含真实审批 ID 的链接。');
    } else {
      notice.append('找不到该审批记录；它可能已过期、已清理，或来自另一个 Web 服务进程。操作历史仍保留在操作队列。');
    }
    const clear = el('button', { type: 'button', class: 'button' }, '显示全部审批');
    clear.onclick = () => {
      const url = new URL(location.href);
      for (const key of ['operation', 'approval', 'turn']) url.searchParams.delete(key);
      location.assign(url.href);
    };
    notice.append(' ', clear);
  };

  const resume = async (row, decision) => {
    await service.decideApproval(row.id, decision, { session_id: row.session_id });
    if (row.resume_required === false) {
      // Subagent approvals are released by their background gate; there is no
      // parent turn to resume, so re-query the process-local records instead.
      announced(decision === 'denied' ? '已拒绝；子代理未执行该工具。' : '已批准；子代理将继续执行。');
      await refresh();
      return;
    }
    const outcome = await service.resumeRun(row.run_id, row.id);
    await commitOutcome(row, outcome);
    if (decision === 'denied') {
      announced('已拒绝；本轮未执行该工具。');
      return;
    }
    if (outcome.error === 'approval_required') announced('已批准；本轮产生新的待审批操作。');
    else if (outcome.result.success) announced('已批准并继续执行原轮。');
    else announced('已批准，但本轮未成功完成。');
  };

  const render = () => {
    const resolution = resolveRequested();
    updateNotice(resolution);
    const rows = focusRequested ? resolution.candidates : matchesFilters();
    $('approval-list').replaceChildren(...(rows.length ? queueGroups(rows, (row) => {
      const actions = el('div', { class: 'actions' });
      if (row.status === 'pending') {
        const approve = el('button', { type: 'button', class: 'primary', 'data-decision': 'approved' }, '批准并继续');
        const deny = el('button', { type: 'button', class: 'danger', 'data-decision': 'denied' }, '拒绝');
        approve.onclick = async () => {
          approve.disabled = deny.disabled = true;
          try { await resume(row, 'approved'); await refresh(); }
          catch (error) { report(error.message); approve.disabled = deny.disabled = false; }
        };
        deny.onclick = async () => {
          approve.disabled = deny.disabled = true;
          try { await resume(row, 'denied'); await refresh(); }
          catch (error) { report(error.message); approve.disabled = deny.disabled = false; }
        };
        actions.append(approve, deny);
      } else if (row.status === 'approved' && row.resume_required !== false) {
        const continueButton = el('button', { type: 'button', class: 'primary', 'data-action': 'resume' }, '继续执行');
        continueButton.onclick = async () => {
          continueButton.disabled = true;
          try {
            const outcome = await service.resumeRun(row.run_id, row.id);
            await commitOutcome(row, outcome);
            announced(outcome.error === 'approval_required' ? '本轮产生新的待审批操作。'
              : outcome.result.success ? '本轮已继续完成。' : '本轮未成功完成。');
            await refresh();
          } catch (error) { report(error.message); continueButton.disabled = false; }
        };
        actions.append(continueButton);
      }
      const href = resolution.target || row.automatic
        ? searchHref({ session_id: row.session_id, anchor: turnAnchor(row.session_id, sourceOf(row).id) }, location)
        : operationLink({ id: row.call_id ?? row.id, session_id: row.session_id, turn_id: row.run_id, approvals: [row] });
      const title = Object.hasOwn(toolLabels, row.tool_name) ? toolLabels[row.tool_name][0] : row.tool_name;
      return el('article', {
        class: 'item stack', ...(row.automatic ? { 'data-auto-write': row.id } : { 'data-approval-id': row.id }), 'data-status': row.status,
        'data-session-id': row.session_id, 'data-run-id': row.run_id, 'data-call-id': row.call_id,
        tabindex: '-1',
      }, el('div', { class: 'row-head' }, el('a', { href, class: 'row-target', title: resolution.target || row.automatic ? '查看关联对话' : '查看审批详情' }, title),
          el('span', { class: `badge ${row.automatic ? 'mode' : row.status}` }, approvalOrigin(row.status) || approvalLabels[row.status] || row.status)),
        el('p', { class: 'meta' }, [stamp(row.created_at), row.automatic && PERMISSION_LABELS[row.permission],
          (sourceOf(row).agent || childForWrite(row)) && '子代理'].filter(Boolean).join(' · ')),
        markdownBody(row.description?.replace(row.tool_name + ': ', '') ?? '—'),
        row.decided_by && el('p', { class: 'meta' }, `决定人 ${row.decided_by} · ${stamp(row.decided_at)}`),
        !row.automatic && el('details', {}, el('summary', {}, '调用参数'), code(row.tool_name), code(row.arguments)),
        actions);
    }) : [el('p', { class: 'empty' }, focusRequested
      ? '没有符合链接条件的审批记录；可清除链接筛选后查看全部审批。' : '没有符合筛选条件的审批记录。')]));
    announced(`共 ${rows.length} 条审批记录。`);
    // initApprovals is awaited while the page shell is still hidden; defer the
    // deep-link focus until start() has made the route visible.  Only a unique
    // resolution hands a row to the focus step.
    setTimeout(() => focusTargetRow(resolution.target), 0);
  };

  const refresh = async () => {
    [approvals, audits] = await Promise.all([
      service.listApprovals(),
      service.listAudits({ limit: 200 }),
    ]);
    await hydrateServerSessionViews();
    automatic = sessions.flatMap(session => (detailCache.get(session.id)?.automatic_writes ?? []).map(write => ({
      ...write, id: write.checkpoint_id, session_id: session.id, run_id: write.turn_id, automatic: true,
      status: 'automatic', tool_name: 'write_file', description: write.target,
      turn_prompt: turnForRun(session, write.turn_id)?.prompt,
    })));
    const sources = new Map(sessions.map(session => [session.id, session]));
    approvals = approvals.filter(row => row.status !== 'approved' || !detailCache.get(row.session_id)?.tool_calls?.some(call =>
      call.reverted && call.turn_id === row.run_id && call.id === row.call_id));
    for (const row of approvals) {
      const session = sources.get(row.session_id);
      const turn = turnForRun(session, sourceOf(row).id);
      if (!turn) continue;
      row.turn_prompt = turn.prompt;
      row.turn_index = session.turns.indexOf(turn);
    }
    render();
    renderAudits();
  };

  search.oninput = render;
  scopeFilter.onchange = () => {
    if (focusRequested) return leaveQueueFocus(scopeFilter);
    render();
    renderAudits();
  };
  statusFilter.onchange = render;
  operationFilter.oninput = render;
  await refresh();
}

const recoveryLabels = {
  ready: '可回滚', conflict: '冲突', unknown: '状态未确认', not_applied: '未写入',
  skipped: '已跳过', failed: '失败', unavailable: '不可用', reverted: '已回滚',
};
const pointKind = (point) => ({ write: '自动检查点', manual: '手动检查点' }[point.kind] ?? '检查点');
const preciseStamp = value => value ? `${stamp(value)}.${String(new Date(value).getMilliseconds()).padStart(3, '0')}` : '—';
function pointTitle(point) {
  if (point.kind !== 'write' || !point.target) return point.description || pointKind(point);
  const action = point.before_exists === false ? '新建前' : point.before_exists === true ? '覆盖前' : '写入前';
  return `${action} · ${point.target}`;
}
const recoveryCounts = (counts) => Object.entries(counts ?? {}).filter(([, count]) => count > 0)
  .map(([status, count]) => `${recoveryLabels[status] ?? status} ${count}`).join(' · ') || '无文件变更';
function compensationItems(items, sessionId) {
  return items.length ? el('ol', { class: 'stack compensation-list' }, ...items.map((item) => {
    const status = item.code === 'rollback_conflict' ? 'conflict' : item.status;
    return el('li', { class: 'item stack', 'data-compensation-status': status },
      el('div', { class: 'row-head' }, el('strong', {}, item.file_path ?? '目标未公开'),
        el('span', { class: `badge ${status === 'reverted' ? 'success' : status}` }, recoveryLabels[status] ?? status)),
      el('p', { class: 'meta' }, [item.tool_name === 'write_file' ? '' : item.tool_name, { restore: '恢复原内容', remove: '移除新建文件' }[item.action], item.code === 'already_reverted' ? '此前已回滚' : item.code]
        .filter(Boolean).join(' · ')),
      ...(item.has_file_change ? [el('a', {
        href: `/api/sessions/${encodeURIComponent(sessionId)}/file-changes/${encodeURIComponent(item.compensation_id)}?view=html`,
        target: '_blank', rel: 'noopener',
      }, '查看写入差异')] : []));
  })) : el('p', { class: 'empty' }, '没有需要撤销的写入。');
}

async function initCheckpoints() {
  intro.textContent = '回滚会撤销选定检查点之后的可恢复写入，聊天记录保留。';
  const session = sessions.find((row) => row.id === currentSessionId);
  $('checkpoint-empty').hidden = Boolean(session?.server);
  $('checkpoint-content').hidden = !session?.server;
  if (!session?.server) {
    $('checkpoint-empty').textContent = session ? '仅本标签页的旧会话没有服务端检查点。' : '请选择一个服务端会话以查看检查点。';
    return;
  }
  const id = session.id;
  const form = $('checkpoint-form');
  const input = $('checkpoint-description');
  const create = form.querySelector('button');
  const list = $('checkpoint-list');
  const previewPanel = $('rollback-preview');
  const resultPanel = $('rollback-result');
  const review = $('rollback-review');
  const params = new URLSearchParams(location.search);
  let selection = 0;
  let selectedId = params.get('checkpoint');
  let preview = null;
  let busy = false;
  let points = (await service.listCheckpoints(id)).filter(isRecoveryCheckpoint);
  const message = (text, type = 'notice') => el('p', { class: type, role: type.includes('error') ? 'alert' : 'status' }, text);
  $('checkpoint-session').textContent = session.title;
  $('checkpoint-detail-link').href = detailUrl(id);
  $('checkpoint-chat-link').href = sessionUrl(id);
  const controls = () => {
    review.disabled = busy || !preview?.can_execute;
    create.disabled = busy;
    for (const button of list.querySelectorAll('button')) {
      button.disabled = busy;
      button.setAttribute('aria-pressed', String(button.dataset.checkpointId === selectedId));
    }
  };
  const renderPoints = () => {
    const active = points.filter(point => !point.archived);
    $('checkpoint-count').textContent = `${active.length} 个`;
    list.replaceChildren(...active.reverse().sort((a, b) => Number(b.created_at) - Number(a.created_at))
      .map((point) => el('article', { class: 'item stack' },
        el('div', { class: 'row-head' }, el('h3', {}, pointTitle(point)),
          el('span', { class: 'badge' }, pointKind(point))),
        el('p', { class: 'meta' }, preciseStamp(point.created_at)),
        el('button', { type: 'button', 'data-checkpoint-id': point.id, 'data-checkpoint-kind': point.kind,
          'aria-label': `预览回滚：${pointTitle(point)}，消息序号 ${point.seq}`,
          onclick: () => void selectPoint(point.id, { focus: true }) }, '预览回滚'))));
    if (!active.length && points.length) list.append(message('已完成回滚，没有待处理的检查点。', 'empty'));
    if (!points.length) list.append(message('这个会话还没有检查点。可以手动创建；可逆写入前也会自动创建。', 'empty'));
    controls();
  };
  function renderResult(result) {
    const title = result.ok ? (result.counts.reverted ? '回滚成功' : '回滚完成：没有文件需要恢复')
      : result.counts.reverted ? '回滚部分失败：已恢复的文件保持当前状态' : '回滚失败';
    resultPanel.replaceChildren(el('h3', {}, title), el('p', {}, recoveryCounts(result.counts)),
      compensationItems(result.results ?? [], id), el('div', { class: 'actions' },
        el('a', { href: rollbackAuditUrl(id, result.rollback_id) }, '查看本次回滚审计'),
        el('a', { href: operationLink({ id: result.rollback_id, session_id: id }) }, '定位操作历史')));
    resultPanel.hidden = false;
    announced(title);
  }
  async function selectPoint(pointId, { focus = false, keepResult = false, writeUrl = true } = {}) {
    const token = ++selection;
    selectedId = pointId;
    preview = null;
    controls();
    if (!keepResult) resultPanel.hidden = true;
    const archived = points.some(point => point.id === pointId && point.archived);
    review.hidden = archived;
    previewPanel.hidden = archived;
    $('restore-title').hidden = archived;
    if (archived) {
      if (!keepResult) {
        resultPanel.replaceChildren(message('该检查点已完成回滚。'));
        resultPanel.hidden = false;
      }
      return;
    }
    if (writeUrl) history.replaceState(null, '', checkpointUrl(id, pointId));
    if (focus) $('restore-title').focus();
    previewPanel.replaceChildren(message('正在检查文件变更…'));
    try {
      const data = await service.previewRollback(id, pointId);
      if (token !== selection) return;
      preview = data;
      const point = data.checkpoint;
      previewPanel.replaceChildren(el('p', {}, `目标：${pointTitle(point)}`),
        el('p', { class: 'meta' }, stamp(point.created_at)),
        el('p', {}, recoveryCounts(data.counts)), compensationItems(data.items, id),
        ...(data.can_execute ? [] : [message('当前没有可以回滚的文件。')]));
      announced(`回滚预览：${recoveryCounts(data.counts)}`);
    } catch (error) {
      if (token === selection) previewPanel.replaceChildren(message(`无法预览回滚：${error.message}`, 'notice error'));
    } finally {
      if (token === selection) controls();
    }
  }
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (busy) return;
    busy = true;
    controls();
    report();
    try {
      const point = await service.createCheckpoint(id, input.value.trim() || null);
      points.push(point);
      input.value = '';
      renderPoints();
      await selectPoint(point.id, { focus: true });
    } catch (error) { report(`无法创建检查点：${error.message}`); }
    finally { busy = false; controls(); }
  };
  const dialog = $('dialog');
  const close = $('dialog-close');
  const dialogError = $('dialog-error');
  close.onclick = () => dialog.close();
  dialog.oncancel = (event) => { if (busy) event.preventDefault(); };
  dialog.onclose = () => {
    if (!review.disabled) review.focus();
    else if (!busy && !preview && selectedId) void selectPoint(selectedId, { focus: true });
  };
  review.onclick = () => {
    if (!preview?.can_execute || busy) return;
    const plan = preview;
    const point = plan.checkpoint;
    $('dialog-title').textContent = '确认回滚';
    $('dialog-description').textContent = '将按写入顺序从后往前撤销以下变更。保留聊天记录，跳过有冲突的文件。';
    $('dialog-body').replaceChildren(el('p', {}, `${pointTitle(point)}`),
      el('p', {}, recoveryCounts(plan.counts)), compensationItems(plan.items));
    dialogError.hidden = true;
    const cancel = el('button', { type: 'button', onclick: () => dialog.close() }, '取消');
    const confirm = el('button', { type: 'button', class: 'primary', onclick: async () => {
      if (busy || preview !== plan) return;
      busy = true;
      close.disabled = cancel.disabled = confirm.disabled = true;
      controls();
      try {
        const result = await service.executeRollback(id, point.id, plan.plan_id);
        dialog.close();
        history.replaceState(null, '', checkpointUrl(id, point.id, result.rollback_id));
        renderResult(result);
        resultPanel.focus();
        try {
          points = (await service.listCheckpoints(id)).filter(isRecoveryCheckpoint);
          renderPoints();
          await selectPoint(point.id, { keepResult: true, writeUrl: false });
        } catch {
          preview = null;
          previewPanel.replaceChildren(message('检查点列表刷新失败，请刷新页面。'));
        }
      } catch (error) {
        if (error.status === 409 && error.code === 'rollback_plan_changed') {
          dialog.close();
          await selectPoint(point.id, { focus: true });
          previewPanel.prepend(message('回滚范围或状态已变更，未执行回滚。请查看最新预览；如要执行，请再次确认。', 'notice error'));
        } else {
          dialogError.textContent = `未能确认回滚结果：${error.message} 请关闭弹窗后重新预览，或检查操作历史和审计。`;
          dialogError.hidden = false;
          preview = null;
        }
      } finally {
        busy = close.disabled = cancel.disabled = false;
        if (dialog.open) cancel.focus();
        controls();
      }
    } }, '确认执行回滚');
    $('dialog-actions').replaceChildren(cancel, confirm);
    dialog.showModal();
    cancel.focus();
  };
  renderPoints();
  if (selectedId && points.some((point) => point.id === selectedId)) {
    await selectPoint(selectedId, { writeUrl: false });
    if (params.has('rollback')) {
      const checkpointId = selectedId;
      const token = selection;
      try {
        const audits = await service.listAudits({ session_id: id, limit: 1000 });
        if (token !== selection) return;
        const result = projectRecoveryOperations(session, [], audits)
          .find((row) => row.id === params.get('rollback') && row.checkpoint_id === checkpointId)?.recovery;
        if (!result) throw new Error('找不到该次回滚的审计记录。');
        // Older audits contain the compensation ID. Read diff availability from
        // the checkpoint so those historical results can also link to the diff.
        const plan = preview ?? await service.previewRollback(id, checkpointId).catch(() => null);
        if (token !== selection) return;
        const changes = new Set((plan?.items ?? [])
          .filter(item => item.has_file_change).map(item => item.compensation_id));
        const results = (result.results ?? []).map(item => changes.has(item.compensation_id)
          ? { ...item, has_file_change: true } : item);
        renderResult({ ...result, results });
        setTimeout(() => resultPanel.focus(), 0);
      } catch (error) { report(`无法加载回滚结果：${error.message}`); }
    }
  } else if (selectedId) {
    previewPanel.replaceChildren(message('所选会话中找不到链接指向的检查点。', 'notice error'));
  }
}

async function initAudit() {
  heading.textContent = '审计日志';
  intro.textContent = '按会话追溯审批决定和回滚结果。';
  const params = new URLSearchParams(location.search);
  const rollback = params.get('rollback');
  const sessionId = params.get('session');
  const search = $('audit-search');
  const scopeFilter = queueScope('audit-scope');
  const actionFilter = $('audit-action');
  let audits = [];
  const render = () => {
    const term = search.value.trim().toLowerCase();
    const rows = audits.filter((row) => {
      if (!matchesScope(scopeFilter, row)) return false;
      if (actionFilter.value && row.action !== actionFilter.value) return false;
      const detail = detailOf(row.detail);
      return !term || [row.actor, row.action, auditLabels[row.action], sessionName(row.session_id), row.session_id, detail.tool_name, detail.decision,
        detail.rollback_id, detail.checkpoint_id].join(' ').toLowerCase().includes(term);
    }).slice().reverse().map(auditSource);
    $('audit-list').replaceChildren(...(rows.length ? queueGroups(rows, row => {
      const detail = detailOf(row.detail);
      const recovery = row.action === 'rollback_performed' && detail.rollback_id;
      const status = recovery ? (detail.ok ? 'completed' : detail.counts?.reverted ? 'partial' : 'failed') : detail.decision;
      return el('article', { class: 'item stack' },
        el('strong', {}, auditLabels[row.action] ?? row.action),
        el('span', { class: 'meta' }, [row.actor, stamp(row.created_at)].filter(Boolean).join(' · ')),
        recovery && el('a', { href: checkpointUrl(row.session_id, detail.checkpoint_id, detail.rollback_id) }, '查看回滚结果'),
        el('details', {}, el('summary', {}, '记录编号'), code([row.session_id, detail.approval_id, detail.rollback_id].filter(Boolean))),
        el('span', { class: `badge ${status ?? ''}` }, recovery ? operationStatusLabels[status]
          : approvalOrigin(status) ?? approvalLabels[status] ?? status ?? '—'),
        recovery && el('p', { class: 'meta' }, recoveryCounts(detail.counts)));
    }) : [el('p', { class: 'empty' }, '没有符合筛选条件的审计记录。')]));
    announced(`共 ${rows.length} 条审计记录。`);
  };
  search.oninput = render;
  scopeFilter.onchange = render;
  actionFilter.onchange = render;
  actionFilter.replaceChildren(el('option', { value: '' }, '全部动作'),
    ...Object.entries(auditLabels).map(([value, label]) => el('option', { value }, label)));
  audits = await service.listAudits(rollback && sessionId ? { session_id: sessionId, limit: 1000 } : { limit: 500 });
  await hydrateServerSessionViews(audits.map(row => row.session_id));
  if (rollback) {
    // Resolve an exact id before setting the searchable deep-link filter.
    const exact = audits.find((row) => row.action === 'rollback_performed' && detailOf(row.detail).rollback_id === rollback);
    actionFilter.value = 'rollback_performed';
    search.value = rollback;
    if (!exact) report('未找到链接指向的回滚审计记录。');
  }
  render();
}

async function initSettings(runtimeInfo) {
  const provider = runtimeInfo?.provider_mode ?? null;
  const capabilities = runtimeInfo?.capabilities ?? {};
  const authorization = capabilities.authorization ?? {};
  const attachments = capabilities.attachments ?? {};
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  const activate = (index, focus = false) => {
    tabs.forEach((tab, i) => {
      tab.setAttribute('aria-selected', String(i === index));
      tab.tabIndex = i === index ? 0 : -1;
      $(tab.getAttribute('aria-controls')).hidden = i !== index;
    });
    if (focus) tabs[index].focus();
  };
  tabs.forEach((tab, index) => {
    tab.onclick = () => activate(index, true);
    tab.onkeydown = (event) => {
      const next = { ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1 };
      if (next[event.key] === undefined) return;
      event.preventDefault();
      activate(next[event.key], true);
    };
  });
  $('runtime-config').replaceChildren(...kv([
    ['Provider 模式', provider === 'offline' ? '离线 FakeProvider（脚本化回放）' : '服务端配置的 Provider'],
    ['默认工具策略', '只读'], ['发送时可选择', '只读 / 工作区内放权 / 完全权限'],
    ['路径授权', authorization.note ?? '仅服务端启动参数指定的工作区根目录；区外路径始终拒绝。'],
    ['附件', `${attachments.note ?? '仅文本/代码附件。'} 上限 ${attachments.max_files ?? 5} 个、单个 ${attachments.max_file_bytes ?? 32768} 字节。`],
    ['事件返回', '增量事件与最终结果'], ['审批续跑', '批准后继续原轮次'],
  ]).childNodes);
  const current = () => sessions.find((row) => row.id === currentSessionId) ?? null;
  const renderCurrent = async () => {
    const session = current();
    let detail = null;
    if (session?.server) {
      try { detail = await loadSessionDetail(session); } catch { detail = null; }
    }
    const turns = detail ? (detail.turns?.length ?? 0) : (session?.turns?.length ?? 0);
    $('current-session-summary')?.replaceChildren(...(session ? [
      ...[['消息轮次', turns],
        ['状态', session.server ? (operationStatusLabels[detail?.session?.status ?? session.status] ?? '未知') : '浏览器本地历史'],
      ]
        .flatMap(([key, value]) => [el('dt', {}, key), el('dd', {}, value)]),
    ] : [el('p', { class: 'empty' }, '尚未创建会话；发送首条非空消息后才会创建。')]));
    const form = $('current-session-form');
    if (!form) return;
    form.elements.name.value = session?.title ?? '';
    form.elements.name.disabled = !session;
    form.querySelector('button').disabled = !session;
  };
  $('current-session-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const session = current();
    if (!session) return;
    const status = $('current-session-status');
    const name = event.currentTarget.elements.name.value;
    try {
      if (session.server) {
        await service.renameSession(session.id, name);
        const record = localSessions.find((row) => row.id === session.id);
        if (record) {
          renameBrowserSession(record, name);
          record.keep_title = false;
        }
        saveLocalSessions();
        detailCache.delete(session.id);
        await refreshServerHistory();
        renderNavigation();
      } else {
        const record = session.local ?? localSessions.find((row) => row.id === session.id);
        if (!record) throw new Error('找不到该标签页的历史会话。');
        renameBrowserSession(record, name);
        record.keep_title = false;
        saveLocalSessions();
        renderNavigation();
      }
      await renderCurrent();
      if (status) status.textContent = '已保存会话名称。';
    } catch (error) { if (status) status.textContent = error.message; }
  });
  await renderCurrent();
  let profiles;
  const editor = mountProviderSettings({
    get: service.getProviderSettings,
    save: service.saveProviderSettings,
    report,
    onSaved: () => profiles?.load(),
  });
  void editor.load().catch((error) => report(`无法加载 Provider 设置：${error.message}`));
  profiles = mountModelProfiles({
    list: service.listModelProfiles,
    create: service.createModelProfile,
    update: service.updateModelProfile,
    remove: service.deleteModelProfile,
    report,
    offline: provider === 'offline',
    onChanged: () => editor.load(),
  });
  void profiles.load().catch((error) => report(`无法加载模型配置：${error.message}`));
}
const subagentStatusLabels = {
  running: '运行中', waiting_approval: '等待审批', success: '成功', failed: '失败',
  cancelled: '已取消', unknown: '未知',
};
const subagentApprovalLabels = {
  pending: '等待审批', approved: '已批准', denied: '已拒绝', timeout: '审批超时',
  expired: '已过期', cancelled: '已取消',
};
const approvalLabel = (status) => subagentApprovalLabels[status] ?? (status || '无');

function agentSummary(prompt) {
  const text = markdownBody(prompt || '委派任务').textContent.replace(/\s+/g, ' ').trim();
  const chars = Array.from(text);
  return chars.length > 68 ? chars.slice(0, 68).join('') + '…' : text;
}

function agentDecision(row) {
  const auto = detailCache.get(row.session_id)?.automatic_writes?.filter(write =>
    write.turn_id === row.parent_run_id && write.call_id.startsWith(row.id + ':')) ?? [];
  const manual = approvalOrigin(row.approval_status) || (row.approval_status && approvalLabel(row.approval_status));
  return [manual, auto.length && `自动放行 ${auto.length} 次`].filter(Boolean).join(' · ')
    || (row.tools?.some(tool => tool.name === 'write_file') ? '审批来源未知' : '无需审批');
}

async function initSubagents() {
  heading.textContent = '子代理';
  intro.textContent = '查看后台任务进度、授权工具和结果。';
  const scopeFilter = queueScope('subagent-scope');
  const list = $('subagent-list');
  const detail = $('subagent-detail');
  const results = $('subagent-results');
  let runs = [];
  let selectedId = null;
  const visible = () => runs.filter((row) => matchesScope(scopeFilter, row));
  const renderDetail = (row) => {
    if (!row) {
      detail.replaceChildren(el('p', { class: 'empty' }, '选择一条子代理运行查看详情。'));
      return;
    }
    const origin = sourceOf(row);
    detail.replaceChildren(
      el('div', { class: 'row-head' }, el('strong', {}, agentSummary(row.prompt)),
        el('span', { class: `badge ${row.status}` }, subagentStatusLabels[row.status] ?? row.status)),
      kv([
        ['所属对话', [origin.workspace, origin.session, Number.isInteger(origin.index) && `第 ${origin.index + 1} 轮`].filter(Boolean).join(' / ')],
        ['授权工具', (row.allowed_tools ?? []).join('、') || '无'],
        ['审批状态', agentDecision(row)],
        ['真实用量', `${row.tokens} tokens · ${row.steps} 步`], ['创建时间', stamp(row.created_at)],
      ]),
      el('details', {}, el('summary', {}, '完整任务指令'), markdownBody(row.prompt || '—')),
      el('details', {}, el('summary', {}, '运行详情'), kv([['运行 ID', row.id], ['会话 ID', row.session_id],
        ['父运行', row.parent_run_id ?? '—'], ['父调用', row.parent_call_id ?? '—'], ['深度', row.depth], ['审批 ID', row.approval_id ?? '—']]), code(row.tools ?? [])),
    );
  };
  const render = () => {
    const rows = visible();
    // 列表、结果与详情共用同一份 visible() 行：切换会话范围、点击或刷新后，
    // 其他会话的运行不能继续留在详情区。
    if (!rows.some((row) => row.id === selectedId)) selectedId = rows[0]?.id ?? null;
    $('subagent-count').textContent = `${rows.length} 条`;
    list.replaceChildren(...(rows.length ? queueGroups(rows, (row) => {
      const open = el('button', { type: 'button', class: 'row-target', 'aria-pressed': String(row.id === selectedId), 'data-open-subagent': row.id }, agentSummary(row.prompt));
      open.onclick = () => { selectedId = row.id; render(); list.querySelector('[aria-pressed=true]')?.focus(); };
      return el('article', {
        class: 'item stack', 'data-subagent-run-id': row.id, 'data-status': row.status,
        'data-session-id': row.session_id,
      }, el('div', { class: 'row-head' },
          open,
          el('span', { class: `badge ${row.status}` }, subagentStatusLabels[row.status] ?? row.status)),
        el('div', { class: 'agent-meta meta' },
          el('span', {}, `${row.tokens} tokens · ${row.steps} 步`),
          el('span', {}, agentDecision(row))));
    }) : [el('p', { class: 'empty' }, '在工具目录启用“委派任务”后，可在聊天中让子代理处理任务。')]));
    const selected = rows.find(row => row.id === selectedId);
    results.replaceChildren(selected ? el('article', { 'data-subagent-result': selected.id },
      markdownBody(selected.summary || (selected.status === 'running' ? '任务运行中…' : '暂无结果摘要。')))
      : el('p', { class: 'empty' }, '没有结果摘要。'));
    renderDetail(selected);
    results.closest('section').hidden = !selected;
    results.closest('.side-panels').scrollTop = 0;
    announced(`共 ${rows.length} 条子代理运行。`);
  };
  scopeFilter.onchange = render;
  const refresh = async () => {
    runs = await service.listSubagents();
    await hydrateServerSessionViews(runs.map(row => row.session_id));
    render();
  };
  await refresh();
}



const APPROVAL_TOOL = new Set(['write_file']);
const DELEGATION_TOOL = new Set(['delegate_task']);
const defaultToolSelection = () => ['read_file', 'list_files'];

const toolLabels = Object.assign(Object.create(null), {
  read_file: ['读取文件', '查看工作区内的文件内容'],
  list_files: ['浏览目录', '列出目录下的文件和文件夹'],
  search_files: ['搜索文件', '在工作区内查找文件'],
  write_file: ['写入文件', '新建或覆盖工作区内的文件'],
  delegate_task: ['委派任务', '把独立任务交给子代理执行'],
  execute_command: ['运行命令', '运行允许清单中的本机程序'],
  run_python: ['运行 Python', '使用获准的解释器执行 Python 代码'],
  http_get: ['读取网页', '向允许的地址发送 HTTP GET 请求'],
});

function restriction(name, managed) {
  if (name === 'execute_command' || name === 'run_python') {
    if (managed.shell?.configured === false) return '服务端已关闭本机命令执行';
    return name === 'run_python' ? '当前 Python 解释器未获授权或无法运行' : '没有可运行的已授权程序';
  }
  if (name === 'http_get' && managed.http?.configured === false) return '服务端已关闭网络访问';
  if (name === 'search_files' && managed.search?.configured === false) return '服务端已关闭文件搜索';
  return '服务端未开放此工具';
}

function initTools(tools, managed = {}) {
  $('tools-title').textContent = '聊天工具';
  page.querySelector('.meta').textContent = '打开后下一轮即可使用，子代理沿用相同的工具和审批规则。';
  page.querySelector('.panel-foot').replaceChildren(el('details', {},
    el('summary', {}, '如何启用命令、Python 和网页读取？'),
    el('p', {}, '在本机 JSON 配置文件中指定允许的程序或网站，启动服务时用 --tool-config 指向该文件。'),
    el('p', {}, '命令和 Python 使用 shell.enabled 和 shell.allowed_commands。运行 Python 需列出启动服务的解释器绝对路径。'),
    el('p', {}, '网页读取使用 http.enabled 和 http.allowed_hosts，仅填写允许访问的主机名。重启后仍需逐次审批。')));
  page.querySelector('thead tr').deleteCell(2);
  const input = $('tool-search');
  const sortedTools = sortToolsByName(tools);
  const available = tool => tool.selectable && tool.server_enabled !== false;
  const selectableNames = new Set(tools
    .filter(available)
    .map(({ schema }) => schema?.function?.name)
    .filter(Boolean));
  const render = () => {
    const term = input.value.trim().toLowerCase();
    const matches = sortedTools.filter(({ schema: { function: { name, description } } }) =>
      `${name} ${toolLabels[name]?.join(' ') ?? ''} ${description ?? ''}`.toLowerCase().includes(term));
    const unavailable = matches.filter(tool => !available(tool));
    $('unavailable-tools').hidden = !unavailable.length;
    $('unavailable-list').replaceChildren(...unavailable.map(({ schema }) => {
      const name = schema.function.name;
      return el('li', {}, el('strong', {}, toolLabels[name]?.[0] ?? name), ' · ', restriction(name, managed));
    }));
    if (term && unavailable.length) $('unavailable-tools').open = true;
    const rows = matches.filter(available)
       .map(({ schema: { function: { name, description, parameters } }, delegatable,
                approval_required: approvalRequired, kind }) => {
         const checked = selectedTools().includes(name);
         const needsApproval = approvalRequired ?? APPROVAL_TOOL.has(name);
         const label = (on) => {
           const state = on ? '已启用' : '未启用';
           if (DELEGATION_TOOL.has(name) || kind === 'delegation') return state + ' · 委派（仅父轮）';
           const approval = name === 'write_file' ? '按权限审批' : needsApproval ? '需审批' : '';
           return [state, approval, delegatable ? '可委派' : ''].filter(Boolean).join(' · ');
         };
         const toggle = el('label', { class: 'tool-toggle' },
           el('input', { type: 'checkbox', checked,
             'aria-label': `${name} 工具开关` }));
          const status = el('span', { class: 'badge' },
            label(checked));
          toggle.querySelector('input').onchange = (event) => {
           const current = new Set(selectedTools().filter(item => selectableNames.has(item)));
           if (event.target.checked) current.add(name); else current.delete(name);
           const reset = !current.size;
           if (reset) defaultToolSelection().forEach((item) => current.add(item));
           writeToolPrefs([...current].filter((item) => selectableNames.has(item)));
           if (reset) render();
           else status.textContent = label(event.target.checked);
         };
         const [title, purpose] = Object.hasOwn(toolLabels, name) ? toolLabels[name] : [name, description];
         const scope = name === 'execute_command' ? managed.shell?.allowed_commands
           : name === 'http_get' ? managed.http?.allowed_hosts : null;
         const usage = scope?.length ? el('div', {}, purpose, el('details', {},
           el('summary', {}, name === 'http_get' ? '可访问网站' : '可运行程序'),
           el('ul', {}, scope.map(value => el('li', {}, value))))) : purpose;
         return [el('div', {}, title, title !== name && el('div', { class: 'meta' }, name)), usage ?? '—',
            el('span', { class: 'tool-state' }, toggle, status),
         el('details', {}, el('summary', {}, '调用参数'), description, code(parameters))];
        });
    table('tool-list', rows, '没有匹配的工具。');
  };
  input.oninput = render;
  render();
}

let sidebar;
async function start() {
  report();
  $('retry').hidden = true;
  $('loading').hidden = false;
  page.setAttribute('aria-busy', 'true');
  try {
    localSessions = loadSessionHistory();
    // The server registry is the source for new sessions; the tab cache is
    // merged only for display and never uploaded.
    await refreshServerHistory();
    const requested = new URLSearchParams(location.search).get('session');
    if (requested && requested !== NO_SESSION) {
      // Resolve a server session that the first 50-row page no longer lists.
      await ensureSessionRow(requested);
    }
    // Queues are history views, not chat entry points.  A link may point at a
    // session that this tab no longer has (an old tab, cleared storage, or a
    // server-side approval), so a stale id must not fail the whole page.
    if (route === 'tasks' || route === 'approvals') currentSessionId = requested ?? undefined;
    else {
      currentSessionId = location.hash === '#new-session' || (['settings', 'checkpoints'].includes(route) && requested === NO_SESSION)
        ? undefined
        : (route === 'sessions' ? requestedSession() : currentSession())?.id;
    }
    if (route === 'context') {
      // Context is not exposed in Web; preserve old bookmarks as detail links.
      const target = new URL('sessions.html', location.href);
      target.searchParams.set('mode', 'web');
      if (currentSessionId) target.searchParams.set('session', currentSessionId);
      location.replace(target.href);
      return;
    }
    if (!sidebar) {
      sidebar = await mountSidebar($('sidebar-slot'));
      initSidebar(sidebar);
    }
    renderNavigation();
    const runtimeInfo = route === 'sessions' ? null : await service.getRuntimeInfo();
    const provider = runtimeInfo?.provider_mode ?? null;
    if (provider) mode.textContent = provider === 'offline' ? 'Web 模式 · 离线' : 'Web 模式 · 已配置 Provider';
    if (route === 'chat') await initChat(runtimeInfo);
    else if (route === 'sessions') await initSessionPage();
    else if (route === 'checkpoints') await initCheckpoints();
    else if (route === 'tasks') await initTasks();
    else if (route === 'approvals') await initApprovals();
    else if (route === 'audit') await initAudit();
    else if (route === 'subagents') await initSubagents();
    else if (route === 'tools') initTools(await service.listTools(), runtimeInfo.capabilities.managed_tools);
    else if (route === 'settings') await initSettings(runtimeInfo);
    page.hidden = false;
    if (route === 'chat') {
      const stream = $('chat-stream');
      const anchor = new URLSearchParams(location.search).get('message');
      const target = anchor && document.getElementById(anchor);
      if (target && stream.contains(target)) {
        target.scrollIntoView({ block: 'center' });
        target.focus({ preventScroll: true });
      } else stream.scrollTop = stream.scrollHeight;
    }
  } catch (cause) {
    report(`无法加载 Web 页面：${cause.message}`);
    $('retry').hidden = false;
  } finally {
    page.setAttribute('aria-busy', 'false');
    $('loading').hidden = true;
  }
}

initChrome();
// Do not restore a cached page's in-memory transcript on back/forward navigation.
window.addEventListener('pageshow', (event) => { if (event.persisted) location.reload(); });
$('retry').onclick = start;
void start();
