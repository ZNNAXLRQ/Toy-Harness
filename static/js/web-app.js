import { mountSidebar } from './sidebar.js';
import { mountSelectControls } from './select-control.js';
import { code, el, kv, table } from './views.js';
import { createWebService } from './web-service.js';
import { operationApprovalId, operationLink, operationRoute, projectArchivedOperations, projectHistoryOperations, projectTurnOperations, resolveOperationTarget } from './operation-model.js';
import { mountProviderSettings, mountModelProfiles } from './settings-provider.js';
import { autoNameBrowserSession, createBrowserSession, findBrowserSession, latestTurn, loadSessionHistory, renameBrowserSession, saveSessionHistory, stableTurnId, turnAnchor, turnForRun } from './session-history.js';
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
let currentSessionId;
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
const WORKSPACE_PREFS = 'toy-harness.web.workspace.v1';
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

function createSession() {
  const row = createBrowserSession(); sessions.unshift(row); saveSessionHistory(sessions); return row;
}
function currentSession() {
  const requested = new URLSearchParams(location.search).get('session');
  const found = findBrowserSession(sessions, requested);
  // A stale/deep-linked id must never silently open another session.  This is
  // important for isolation when a tab is refreshed after its sessionStorage
  // has been cleared or when a link came from a different tab.
  if (requested && !found) throw new Error('此标签页找不到链接中的会话；请从工作区历史打开可用会话。');
  return found || null;
}
function requestedSession() {
  const requested = new URLSearchParams(location.search).get('session');
  if (!requested) return null;
  const found = findBrowserSession(sessions, requested);
  if (requested && !found) throw new Error('此标签页找不到链接中的会话；请从工作区历史打开可用会话。');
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
  return route === 'sessions' ? detailUrl(id, anchor) : sessionUrl(id, anchor);
}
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

function renderNavigation() {
  document.querySelector('.header-tools .workspace')?.toggleAttribute('hidden', route === 'sessions');
  const selector = $('session-select');
  if (selector) {
    selector.replaceChildren(...(sessions.length ? sessions.map((session) => el('option', { value: session.id }, session.title)) :
      [el('option', {}, '尚未创建会话')]));
    selector.value = currentSessionId ?? '';
    selector.disabled = sessions.length === 0;
    selector.onchange = () => location.assign(sessionUrl(selector.value));
  }
  const history = $('session-history');
  // The detail page keeps the shared history column: it is the only way to jump
  // between sessions without leaving the detail view.
  history.hidden = false;
  history.replaceChildren(...sessions.map((session) => el('a', {
    href: sessionHref(session.id), 'data-session-id': session.id,
    'aria-current': session.id === currentSessionId ? 'page' : null,
  }, session.title)));
  const settings = sidebar?.querySelector('.sidebar-foot');
  if (settings) settings.href = settingsUrl(currentSessionId);
}

function renderSessionDetail() {
  const session = sessions.find((row) => row.id === currentSessionId);
  if (!session) return;
  const chatLink = $('session-chat-link');
  if (chatLink) {
    chatLink.href = sessionUrl(session.id);
    chatLink.hidden = false;
  }
  const nameSource = session.title_source === 'manual' ? '手动重命名'
    : session.title_source === 'auto' ? '首条消息自动概括' : '默认名称';
  $('session-summary')?.replaceChildren(...[['会话 ID', session.id], ['会话名称', session.title],
    ['名称来源', nameSource], ['消息轮次', session.turns.length], ['状态', '浏览器本地历史'],
    ['最近更新', new Date(session.updated_at).toLocaleString()]]
    .flatMap(([key, value]) => [el('dt', {}, key), el('dd', {}, value)]));
  const form = $('session-rename-form');
  if (form) {
    form.elements.name.value = session.title;
    form.elements.name.disabled = false;
    form.querySelector('button').disabled = false;
  }
}

function initSessionPage() {
  // Workspace preferences are browser-only and exist independently of any
  // selected session, so mount them before the empty-state early return.
  initWorkspacePreferences();
  const chatLink = $('session-chat-link');
  if (!currentSessionId) {
    $('session-detail-content')?.setAttribute('hidden', '');
    $('session-empty')?.removeAttribute('hidden');
    if (chatLink) chatLink.hidden = true;
    return;
  }
  renderSessionDetail();
  $('session-rename-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    const session = sessions.find((row) => row.id === currentSessionId);
    if (!session) return;
    try {
      renameBrowserSession(session, event.currentTarget.elements.name.value);
      saveSessionHistory(sessions);
      renderNavigation();
      renderSessionDetail();
      $('session-rename-status').textContent = '已保存会话名称。';
    } catch (error) { $('session-rename-status').textContent = error.message; }
  });
}

// Browser-only workspace preferences.  The server always reads the directory it
// was started with (`--workspace`); these values are persisted for the browser
// UI only and are never attached to run or resume requests.
function readWorkspacePrefs() {
  try {
    const value = JSON.parse(localStorage.getItem(WORKSPACE_PREFS) || '{}');
    const overrides = value?.sessions && typeof value.sessions === 'object' && !Array.isArray(value.sessions)
      ? Object.fromEntries(Object.entries(value.sessions).filter(([, item]) => typeof item === 'string'))
      : {};
    return { default: typeof value?.default === 'string' ? value.default : '', sessions: overrides };
  } catch {
    $('storage-warning').hidden = false;
    return { default: '', sessions: {} };
  }
}

function writeWorkspacePrefs(prefs) {
  localStorage.setItem(WORKSPACE_PREFS, JSON.stringify(prefs));
}

function initWorkspacePreferences() {
  const form = $('workspace-form');
  if (!form) return;
  const defaultInput = $('workspace-default');
  const sessionInput = $('workspace-session');
  const status = $('workspace-status');
  const clearDefault = $('workspace-clear-default');
  const clearSession = $('workspace-clear-session');
  const render = () => {
    const prefs = readWorkspacePrefs();
    const override = currentSessionId ? prefs.sessions[currentSessionId] ?? '' : '';
    defaultInput.value = prefs.default;
    sessionInput.value = override;
    sessionInput.disabled = !currentSessionId;
    if (clearSession) clearSession.disabled = !currentSessionId || !override;
    if (clearDefault) clearDefault.disabled = !prefs.default;
    const source = override ? '当前会话覆盖' : prefs.default ? '默认工作区' : '未设置';
    const effective = override || prefs.default;
    $('workspace-precedence')?.replaceChildren(...[
      ['生效顺序', '当前会话覆盖 → 默认工作区'],
      ['当前生效偏好', effective || '未设置'],
      ['偏好来源', source],
      ['是否已生效', '否：浏览器偏好不会提交到运行请求'],
    ].flatMap(([key, value]) => [el('dt', {}, key), el('dd', {}, value)]));
  };
  const save = (prefs, message) => {
    try {
      writeWorkspacePrefs(prefs);
      render();
      status.textContent = message;
    } catch { status.textContent = '无法保存浏览器偏好；请检查浏览器存储权限。'; }
  };
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const prefs = readWorkspacePrefs();
    prefs.default = defaultInput.value.trim();
    if (currentSessionId) {
      const override = sessionInput.value.trim();
      if (override) prefs.sessions[currentSessionId] = override;
      else delete prefs.sessions[currentSessionId];
    }
    save(prefs, '已保存浏览器工作区偏好；实际运行目录不变。');
  });
  clearSession?.addEventListener('click', () => {
    if (!currentSessionId) return;
    const prefs = readWorkspacePrefs();
    delete prefs.sessions[currentSessionId];
    save(prefs, '已清除当前会话覆盖，回退到默认工作区偏好。');
  });
  clearDefault?.addEventListener('click', () => {
    const prefs = readWorkspacePrefs();
    prefs.default = '';
    save(prefs, '已清除默认工作区偏好。');
  });
  render();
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
  document.querySelector('.header-tools .workspace').hidden = true;
  intro.textContent = '通过同源 HTTP 连接本机 Harness。';
  footer.textContent = '本机 Harness Web · 通过同源服务运行';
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
  sidebar.querySelector('.nav-label').textContent = '本机 Web';
  const history = $('session-history');
  history.setAttribute('aria-label', 'Web 会话历史');
  history.replaceChildren(...sessions.map((s) => el('a', { href: sessionHref(s.id), 'data-session-id': s.id, 'aria-current': s.id === currentSessionId ? 'page' : null }, s.title)));
  $('global-search').oninput = () => renderSearch($('global-search-results'), searchRows($('global-search').value));
  const settings = sidebar.querySelector('.sidebar-foot');
  settings.setAttribute('aria-label', 'Web 设置');
  settings.querySelector('strong').textContent = 'Web 设置';
  settings.querySelector('small').textContent = '运行能力';
}

async function initChat(runtimeInfo) {
  heading.textContent = '聊天与本轮事件';
  intro.textContent = '聊天按 Web 模式保存在本浏览器；每次请求仍只发送当前问题。';
  const draft = location.hash === '#new-session';
  let session = draft ? null : sessions.find((s) => s.id === currentSessionId) ?? null;
  $('chat-session').textContent = session ? `会话 · ${session.title}` : '尚未创建会话';
  $('operations-title').textContent = '本轮操作';
  document.querySelector('.event-panel .meta').textContent = '运行中增量显示事件，按操作归并';
  const input = $('message');
  const send = $('send');
  const messages = $('chat-stream');
  const operations = $('operation-stream');
  const operationSearch = $('operation-search');
  input.removeAttribute('maxlength'); // The API limits Unicode code points, not UTF-16 units.
  input.placeholder = '输入单轮问题…';
  messages.setAttribute('aria-label', '当前页面的聊天记录');
  const attachButton = $('attach');
  const fileInput = $('attachment-input');
  const attachmentList = $('attachment-list');
  const attachmentHint = $('attachment-hint');
  const modelSelect = $('model-select');
  const permissionSelect = $('permission-select');
  const permissionNote = $('permission-note');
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
    new Option(`${profile.label} · ${profile.model}`, profile.id)));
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
    permissionNote.textContent = `${description}${permissionSelect.value === 'full_access'
      ? ' 完全权限只作用于本轮已启用、服务端已授权范围内的工具，不会打开 execute_command / run_python。'
      : ''} ${extra}`;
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
  eventNote('暂无本轮操作。');
  const renderOperations = (rows) => {
    const term = operationSearch.value.trim().toLowerCase();
    const visible = rows.filter((row) => `${row.label} ${row.kind} ${row.status} ${row.id} ${row.subagent_summary?.summary ?? ''}`.toLowerCase().includes(term));
    $('operation-results').textContent = `${visible.length} 个操作`;
    const items = visible.map((row) => {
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
        el('div', { class: 'row-head' }, href ? el('a', { class: 'operation-link', href }, row.label)
          : el('strong', {}, row.label), el('span', { class: `badge ${row.status}` }, row.status)),
        el('p', { class: 'meta' }, `类型：${row.kind} · 事件：${row.events.length} · 审批：${row.approval_status ?? '无'} · 执行：${row.execution_status ?? '未开始'}`),
        row.subagent_summary?.summary && el('p', {}, `子代理：${row.subagent_summary.summary}`),
        el('details', {}, el('summary', {}, '展开过程事件'), eventItems));
    });
    operations.replaceChildren(...(items.length ? items : [el('p', { class: 'empty' }, '暂无操作。')]));
  };
  let currentOperations = session ? projectTurnOperations(session, latestTurn(session)) : [];
  operationSearch.oninput = () => renderOperations(currentOperations);
  renderOperations(currentOperations);
  // Rounds that are no longer live stay reachable: they are projected from the
  // same persisted payload as the queues, so a history link focuses the exact
  // session/turn/operation instead of the latest round's first row.
  const operationHistory = $('operation-history');
  const renderOperationHistory = () => {
    if (!operationHistory) return;
    const rows = session ? projectArchivedOperations(session) : [];
    if (!rows.length) {
      operationHistory.replaceChildren(el('p', { class: 'empty' }, session
        ? '还没有历史操作。开始下一轮后，上一轮的操作会归档到这里。'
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
      class: 'operation-turn', 'data-turn-id': group.turn_id ?? '',
      'data-session-id': session.id, 'aria-label': `历史轮次 ${group.turn_id ?? ''}`,
    },
      el('p', { class: 'meta turn-label' },
        group.prompt ? `轮次 · ${String(group.prompt).slice(0, 60)}` : `轮次 ${group.turn_id ?? '—'}`),
      el('div', { class: 'operation-links' }, ...group.rows.map((row) => {
        const href = operationLink(row);
        const queue = operationRoute(row);
        return href ? el('a', {
          class: 'operation-link', href, 'data-operation-id': row.id,
          'data-session-id': row.session_id ?? '', 'data-turn-id': row.turn_id ?? '',
          'data-approval-id': operationApprovalId(row) ?? '', 'data-queue': queue,
        }, row.label, el('span', { class: 'meta' }, queue === 'approval' ? ' · 审批队列' : ' · 操作队列'))
          : el('span', { class: 'meta' }, `${row.label} · 无可用链接`);
      })))));
  };
  renderOperationHistory();
  const conversationSearch = $('conversation-search');
  const conversationResults = $('conversation-results');
  const turnNodes = (turn, region) => {
    const attributes = { 'data-turn-id': turn.id, 'data-turn-region': region, tabindex: '-1' };
    const nodes = [el('article', { ...attributes, class: 'message', id: turnAnchor(session.id, turn) },
      el('strong', {}, '你'), el('p', { class: 'message-text' }, turn.prompt),
      turn.attachments?.length && el('p', { class: 'meta turn-attachments' },
        `附件：${turn.attachments.map((item) => `${item.name}（${item.size} B）`).join('、')}`),
      (turn.model || turn.permission) && el('p', { class: 'meta turn-selection' },
        [turn.model && `模型：${turn.model.label ?? turn.model.profile_id} · ${turn.model.model ?? ''}`,
          turn.permission && `权限：${PERMISSION_LABELS[turn.permission] ?? turn.permission}`]
          .filter(Boolean).join(' · ')))];
    if (turn.response) {
      const article = el('article', { ...attributes, class: 'message update' }, el('strong', {}, 'Harness'));
      const body = el('div', { class: 'message-text' });
      body.append(renderMarkdown(turn.response, document));
      article.append(body); nodes.push(article);
    }
    return nodes;
  };
  const renderHistory = () => {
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
    if (current.length) blocks.push(el('section', {
      class: 'turn-current', 'data-turn-region': 'current', 'aria-label': '本轮对话',
    }, el('h3', { class: 'turn-label' }, '本轮'), ...current.flatMap((turn) => turnNodes(turn, 'current'))));
    // Once another round starts, the previous round is no longer part of the
    // live stream.  It stays under the current round as an independent history
    // region with the same stable turn anchors.
    if (previous.length) blocks.push(el('section', {
      class: 'turn-history', 'data-turn-history': '', 'aria-label': '历史轮次',
    }, el('h3', { class: 'turn-label' }, '历史轮次'), ...previous.flatMap((turn) => turnNodes(turn, 'history'))));
    messages.replaceChildren(...(blocks.length ? blocks
      : [el('p', { class: 'empty' }, query ? '没有匹配轮次。' : '还没有发送问题。')]));
  };
  conversationSearch?.addEventListener('input', renderHistory);
  renderHistory();
  if (currentOperations.length) eventNote('已恢复最近一轮的操作与事件。');
  const messageQuery = new URLSearchParams(location.search).get('message');
  if (messageQuery) queueMicrotask(() => {
    const target = document.getElementById(messageQuery);
    if (!target) return;
    target.scrollIntoView({ block: 'center' });
    target.focus({ preventScroll: true });
  });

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
    send.textContent = busy ? '等待结果…' : reading ? '正在读取附件…' : '发送消息';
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
    currentOperations = [];
    renderOperations(currentOperations);
    eventNote('正在运行，等待本轮事件…');
    if (!session) {
      session = createSession();
      currentSessionId = session.id;
      history.replaceState(null, '', sessionUrl(session.id));
      $('chat-session').textContent = `会话 · ${session.title}`;
    }
    // DSH names a session at the first prompt.  The summary is generated in the
    // browser from the first non-empty user message only; later rounds keep the
    // established title and a manual rename always wins.
    autoNameBrowserSession(session, prompt);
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
    session.turns.push(turn); session.updated_at = Date.now(); saveSessionHistory(sessions); renderHistory();
    // A new round turns the previous one into archived history in both regions.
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
          currentOperations = projectLive(event.run_id);
          renderOperations(currentOperations);
        },
        onResult: (result, rows) => {
          streamResult = result;
          if (Array.isArray(rows) && rows.length) streamEvents.splice(0, streamEvents.length, ...rows);
        },
      }, requestTools(), { sessionId: ownerId, profileId, permission,
        attachments: sending.map(({ name, media_type, content }) => ({ name, media_type, content })) });
      const result = streamResult;
      if (!result) throw new Error('未收到本轮结果。');
      const rows = streamEvents;
      const waiting = result.error === 'approval_required';
      const error = waiting ? null : result.error
        ? (result.error === 'tool_denied' ? '工具被服务端拒绝，本轮已结束。' : 'Agent 未能完成本轮。') : null;
      turn.run_id = result.run_id;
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
      turn.events = rows; session.updated_at = Date.now(); saveSessionHistory(sessions);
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
      currentOperations = projectTurnOperations(owner, turn, { turnId: turn.id });
      renderOperations(currentOperations);
      eventNote(waiting ? '本轮已暂停，等待审批。' : '本轮事件已归入对应操作。');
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
      turn.status = 'failed';
      if (streamEvents.length) {
        currentOperations = projectTurnOperations(owner, turn, { turnId: turn.id });
        renderOperations(currentOperations);
        eventNote('本轮连接中断；已保留收到的事件。');
      } else {
        currentOperations = [];
        renderOperations(currentOperations);
        eventNote('未收到本轮事件；未收到本轮操作。');
      }
      turn.response = cause.message;
      saveSessionHistory(sessions);
      if (ownerId === currentSessionId) renderHistory();
      report(cause.message);
      announced('未收到本轮结果；草稿和附件已保留。');
    } finally {
      setBusy(false);
    }
  };
  bindChatInput(input, $('composer'));
}

const approvalLabels = {
  pending: '待决定', approved: '已批准', denied: '已拒绝', expired: '已过期', cancelled: '已取消',
};
const operationStatusLabels = {
  pending: '待处理', pending_approval: '待审批', waiting_approval: '等待审批', running: '运行中',
  completed: '已完成', success: '成功', failed: '失败', approved: '已批准', denied: '已拒绝',
  expired: '已过期', cancelled: '已取消', created: '已创建', dispatched: '已派发', unknown: '未知',
};
const auditLabels = { approval_decided: '审批决定' };
const stamp = (value) => value ? new Date(value).toLocaleString('zh-CN') : '—';
const detailOf = (value) => {
  try { return typeof value === 'string' ? JSON.parse(value) : (value ?? {}); }
  catch { return {}; }
};

function initTasks() {
  heading.textContent = '操作队列';
  intro.textContent = '来自本标签页的脱敏操作历史；按会话、轮次和调用归并，需审批的操作会转到审批队列。';
  const params = new URLSearchParams(location.search);
  const requestedOperation = params.get('operation');
  const requestedApproval = params.get('approval');
  const requestedTurn = params.get('turn');
  const requestedSession = params.get('session');
  const focusRequested = Boolean(requestedOperation || requestedApproval || requestedTurn);
  const search = $('operation-search');
  const scopeFilter = $('operation-scope');
  const statusFilter = $('operation-status');
  const notice = $('operation-notice');
  // A queue link owns the initial view: stale filters must not hide its target.
  if (focusRequested) {
    search.value = ''; scopeFilter.value = 'all'; statusFilter.value = '';
  }
  // Only ordinary operations belong here.  A call with a real approval id is
  // routed to the approval queue by operationLink, so rendering it here too
  // would show the same call in both queues.
  const allRows = projectHistoryOperations(sessions).filter((row) => operationRoute(row) === 'operation');
  const statuses = [...new Set(allRows.map((row) => row.status).filter(Boolean))];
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
      notice.append(`已定位${target.turn_id ? `轮次 ${target.turn_id} 的` : ''}操作 ${target.id}。`);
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
      if (scopeFilter.value === 'current' && row.session_id !== currentSessionId) return false;
      if (statusFilter.value && row.status !== statusFilter.value) return false;
      if (!term) return true;
      // Concatenate every searchable field first: including a per-field
      // `includes` call inside the template would turn the predicate into a
      // non-empty string and keep every row for any keyword.
      const text = `${row.id} ${row.label} ${row.kind} ${row.status} ${row.session_id} ${row.session_title ?? ''} ` +
        `${row.turn_prompt ?? ''} ${row.turn_id ?? ''} ${row.progress ?? ''} ` +
        `${(row.tool_calls ?? []).map(({ tool_name, name }) => tool_name ?? name).join(' ')}`;
      return text.toLowerCase().includes(term);
    });
  };
  const render = () => {
    updateNotice();
    const rows = visible();
    $('operation-list').replaceChildren(...(rows.length ? rows.map((row) => {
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
        'data-turn-id': row.turn_id ?? '', 'data-status': row.status,
        'data-approval-id': approvalId ?? '', 'data-requires-approval': needsApproval ? 'true' : 'false',
        tabindex: '-1',
      },
        el('p', { class: 'meta' }, `会话 ${row.session_title ?? row.session_id} · 轮次 ${row.turn_id ?? '—'} · ${stamp(row.created_at)}`),
        el('div', { class: 'row-head' },
          href ? el('a', { class: 'operation-link', href }, row.label) : el('strong', {}, row.label),
          el('span', { class: `badge ${row.status}` }, operationStatusLabels[row.status] ?? row.status)),
        el('p', { class: 'meta' },
          `类型：${row.kind} · 事件：${(row.events ?? []).length} · 审批：${row.approval_status ? approvalLabels[row.approval_status] ?? row.approval_status : '无'} · 执行：${row.execution_status ?? '未开始'}`),
        row.progress != null && el('p', { class: 'meta' }, `进度：${row.progress}`),
        row.subagent_summary?.summary && el('p', {}, `子代理：${row.subagent_summary.summary}`),
        el('div', { class: 'actions' },
          row.turn_id && el('a', {
            class: 'button',
            href: searchHref({ session_id: row.session_id, anchor: turnAnchor(row.session_id, row.turn_id) }, location),
          }, '查看对话'),
          href && el('a', { class: 'button operation-link', href },
            needsApproval ? '打开审批' : '定位操作')),
        eventItems.length > 0 && el('details', {}, el('summary', {}, '展开过程事件'), ...eventItems));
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
  scopeFilter.onchange = render;
  statusFilter.onchange = render;
  render();
}

async function initApprovals() {
  heading.textContent = '审批队列';
  intro.textContent = '真实服务端审批；批准后继续原轮，拒绝则本轮不执行该工具。';
  const params = new URLSearchParams(location.search);
  const requestedApproval = params.get('approval');
  const requestedOperation = params.get('operation');
  const requestedSession = params.get('session');
  const focusRequested = Boolean(requestedApproval || requestedOperation);
  const search = $('approval-search');
  const scopeFilter = $('approval-scope');
  const statusFilter = $('approval-filter');
  const operationFilter = $('approval-operation');
  const notice = $('approval-notice');
  // Queue links must not be hidden by a filter left over from another visit.
  if (focusRequested) {
    search.value = ''; scopeFilter.value = 'all'; statusFilter.value = ''; operationFilter.value = '';
  }
  let approvals = [];
  let audits = [];

  const renderAudits = () => {
    const target = $('approval-audit');
    if (!target) return;
    const decisions = audits.filter((row) => row.action === 'approval_decided').slice().reverse();
    target.replaceChildren(...(decisions.length ? decisions.map((row) => {
      const detail = detailOf(row.detail);
      return el('article', { class: 'item stack', 'data-audit-id': row.id, 'data-session-id': row.session_id ?? '' },
        el('div', { class: 'row-head' }, el('strong', {}, auditLabels[row.action] ?? row.action),
          el('span', { class: `badge ${detail.decision ?? ''}` }, approvalLabels[detail.decision] ?? detail.decision ?? '—')),
        el('p', { class: 'meta' }, `${row.actor} · ${stamp(row.created_at)} · ${detail.tool_name ?? '工具'}`),
        el('p', { class: 'meta' }, `会话 ${row.session_id ?? '—'} · 审批 ${detail.approval_id ?? row.id}`),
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

  const matchesFilters = () => approvals.filter((row) => {
    if (scopeFilter.value === 'current' && row.session_id !== currentSessionId) return false;
    if (statusFilter.value && row.status !== statusFilter.value) return false;
    if (operationFilter.value.trim() && !`${row.id} ${row.call_id}`.includes(operationFilter.value.trim())) return false;
    const term = search.value.trim().toLowerCase();
    return !term || `${row.tool_name} ${row.session_id} ${row.run_id} ${row.id} ${row.call_id} ${row.description ?? ''} ${row.status}`
      .toLowerCase().includes(term);
  });

  const commitOutcome = (row, outcome) => {
    const history = loadSessionHistory();
    const target = history.find((session) => session.id === row.session_id);
    // A refreshed tab only has the persisted turn.  Prefer the saved run id and
    // fall back to a run id found in the redacted events of an older record.
    const turn = turnForRun(target, row.run_id)
      ?? target?.turns?.find((item) => (item.events ?? []).some((event) => event?.run_id === row.run_id));
    if (!turn) {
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
    saveSessionHistory(history);
    sessions = history;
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
      notice.append(`已定位审批 ${match.id}（${approvalLabels[match.status] ?? match.status}）。`);
    } else if (candidates.length) {
      // An old operation-only link can match the same reused call id in several
      // rounds.  Keep every candidate so the user can tell them apart and never
      // mark an arbitrary row as located.
      notice.append(`旧链接匹配多个轮次（${candidates.map((row) => row.id).join('、')}）；` +
        '请从下列候选中选择，或改用包含真实审批 ID 的链接。');
    } else {
      notice.append('找不到该审批记录；它可能已过期、已清理，或来自另一个 Web 服务进程。操作历史仍保留在操作队列。');
    }
    const target = new URL('tasks.html', location.href);
    target.searchParams.set('mode', 'web');
    if (requestedSession) target.searchParams.set('session', requestedSession);
    if (requestedOperation) target.searchParams.set('operation', requestedOperation);
    const clear = el('button', { type: 'button', class: 'button' }, '显示全部审批');
    clear.onclick = () => {
      const url = new URL(location.href);
      for (const key of ['operation', 'approval', 'turn']) url.searchParams.delete(key);
      location.assign(url.href);
    };
    notice.append(' ', el('a', { class: 'button', href: `${target.pathname}${target.search}` }, '查看操作队列'), ' ', clear);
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
    commitOutcome(row, outcome);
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
    $('approval-list').replaceChildren(...(rows.length ? rows.map((row) => {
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
            commitOutcome(row, outcome);
            announced(outcome.error === 'approval_required' ? '本轮产生新的待审批操作。'
              : outcome.result.success ? '本轮已继续完成。' : '本轮未成功完成。');
            await refresh();
          } catch (error) { report(error.message); continueButton.disabled = false; }
        };
        actions.append(continueButton);
      }
      const operationHref = new URL('tasks.html', location.href);
      operationHref.searchParams.set('mode', 'web');
      operationHref.searchParams.set('session', row.session_id);
      operationHref.searchParams.set('operation', row.call_id ?? row.id);
      operationHref.searchParams.set('approval', row.id);
      actions.append(el('a', { class: 'button', href: `${operationHref.pathname}${operationHref.search}` }, '查看操作'));
      return el('article', {
        class: 'item stack', 'data-approval-id': row.id, 'data-status': row.status,
        'data-session-id': row.session_id, 'data-run-id': row.run_id, 'data-call-id': row.call_id,
        tabindex: '-1',
      }, el('div', { class: 'row-head' }, el('strong', {}, row.tool_name),
          el('span', { class: `badge ${row.status}` }, approvalLabels[row.status] ?? row.status)),
        el('p', { class: 'meta' }, `会话 ${row.session_id} · 运行 ${row.run_id} · 调用 ${row.call_id} · ${stamp(row.created_at)}`),
        el('p', {}, row.description ?? '—'),
        row.decided_by && el('p', { class: 'meta' }, `决定人 ${row.decided_by} · ${stamp(row.decided_at)}`),
        el('details', {}, el('summary', {}, '调用参数'), code(row.arguments)),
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
    render();
    renderAudits();
  };

  search.oninput = render;
  scopeFilter.onchange = render;
  statusFilter.onchange = render;
  operationFilter.oninput = render;
  await refresh();
}

async function initAudit() {
  heading.textContent = '审计日志';
  intro.textContent = '来自当前 Web 进程的真实审批审计；最新记录在前。';
  const search = $('audit-search');
  const scopeFilter = $('audit-scope');
  const actionFilter = $('audit-action');
  let audits = [];
  const render = () => {
    const term = search.value.trim().toLowerCase();
    const rows = audits.filter((row) => {
      if (scopeFilter.value === 'current' && row.session_id !== currentSessionId) return false;
      if (actionFilter.value && row.action !== actionFilter.value) return false;
      const detail = detailOf(row.detail);
      return !term || `${row.actor} ${row.action} ${row.session_id ?? ''} ${detail.tool_name ?? ''} ${detail.decision ?? ''}`
        .toLowerCase().includes(term);
    }).slice().reverse().map((row) => {
      const detail = detailOf(row.detail);
      return [stamp(row.created_at), row.actor, auditLabels[row.action] ?? row.action,
        el('span', {}, row.session_id ?? '无关联会话', el('div', { class: 'meta' }, detail.approval_id ?? '')),
        el('span', { class: `badge ${detail.decision ?? ''}` }, approvalLabels[detail.decision] ?? detail.decision ?? '—')];
    });
    table('audit-list', rows, '没有符合筛选条件的审计记录。');
    announced(`共 ${rows.length} 条审计记录。`);
  };
  search.oninput = render;
  scopeFilter.onchange = render;
  actionFilter.onchange = render;
  audits = await service.listAudits({ limit: 500 });
  actionFilter.replaceChildren(el('option', { value: '' }, '全部动作'),
    el('option', { value: 'approval_decided' }, '审批决定'));
  render();
}

function initSettings(runtimeInfo) {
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
    ['聊天', '单轮'], ['默认工具策略', '只读'], ['发送时可选择', '只读 / 工作区内放权 / 完全权限'],
    ['路径授权', authorization.note ?? '仅服务端启动参数指定的工作区根目录；区外路径始终拒绝。'],
    ['附件', `${attachments.note ?? '仅文本/代码附件。'} 上限 ${attachments.max_files ?? 5} 个、单个 ${attachments.max_file_bytes ?? 32768} 字节。`],
    ['事件返回', '增量事件与最终结果'], ['会话恢复', '不支持'],
  ]).childNodes);
  const current = () => sessions.find((row) => row.id === currentSessionId) ?? null;
  const renderCurrent = () => {
    const session = current();
    $('current-session-summary')?.replaceChildren(...(session ? [
      ...[['会话 ID', session.id], ['会话名称', session.title],
        ['名称来源', session.title_source === 'manual' ? '手动重命名'
          : session.title_source === 'auto' ? '首条消息自动概括' : '默认名称'],
        ['消息轮次', session.turns.length]]
        .flatMap(([key, value]) => [el('dt', {}, key), el('dd', {}, value)]),
    ] : [el('p', { class: 'empty' }, '尚未创建会话；发送首条非空消息后才会创建。')]));
    const form = $('current-session-form');
    if (!form) return;
    form.elements.name.value = session?.title ?? '';
    form.elements.name.disabled = !session;
    form.querySelector('button').disabled = !session;
  };
  $('current-session-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    const session = current();
    if (!session) return;
    try {
      renameBrowserSession(session, event.currentTarget.elements.name.value);
      saveSessionHistory(sessions);
      renderNavigation();
      renderCurrent();
      $('current-session-status').textContent = '已保存会话名称。';
    } catch (error) { $('current-session-status').textContent = error.message; }
  });
  renderCurrent();
  initWorkspacePreferences();
  const editor = mountProviderSettings({ get: service.getProviderSettings,
    save: service.saveProviderSettings, report });
  void editor.load().catch((error) => report(`无法加载 Provider 设置：${error.message}`));
  const profiles = mountModelProfiles({
    list: service.listModelProfiles,
    create: service.createModelProfile,
    update: service.updateModelProfile,
    remove: service.deleteModelProfile,
    report,
    offline: provider === 'offline',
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

async function initSubagents() {
  heading.textContent = '子代理';
  intro.textContent = '来自当前 Web 进程的后台子代理运行；可使用父轮本次已启用且可委派的工具，写入仍需审批。刷新只重新查询记录，不会重复派发；服务重启后清空。';
  const scopeFilter = $('subagent-scope');
  const list = $('subagent-list');
  const detail = $('subagent-detail');
  const results = $('subagent-results');
  let runs = [];
  let selectedId = null;
  const visible = () => runs.filter((row) => scopeFilter.value !== 'current' || row.session_id === currentSessionId);
  const renderDetail = (row) => {
    if (!row) {
      detail.replaceChildren(el('p', { class: 'empty' }, '选择一条子代理运行查看详情。'));
      return;
    }
    detail.replaceChildren(
      el('div', { class: 'row-head' }, el('strong', {}, row.prompt || row.id),
        el('span', { class: `badge ${row.status}` }, subagentStatusLabels[row.status] ?? row.status)),
      kv([
        ['运行 ID', row.id], ['会话', row.session_id], ['父运行', row.parent_run_id ?? '—'],
        ['父调用', row.parent_call_id ?? '—'], ['深度', row.depth ?? '—'],
        ['授权工具', (row.allowed_tools ?? []).join('、') || '无'],
        ['审批状态', approvalLabel(row.approval_status)],
        ['审批 ID', row.approval_id ?? '—'],
        ['真实用量', `${row.tokens} tokens · ${row.steps} 步`], ['创建时间', stamp(row.created_at)],
      ]),
      el('p', {}, row.summary || '（无结果摘要）'),
      el('details', {}, el('summary', {}, '工具执行状态'), code(row.tools ?? [])),
    );
  };
  const render = () => {
    const rows = visible();
    // 列表、结果与详情共用同一份 visible() 行：切换会话范围、点击或刷新后，
    // 其他会话的运行不能继续留在详情区。
    if (!rows.some((row) => row.id === selectedId)) selectedId = rows[0]?.id ?? null;
    $('subagent-count').textContent = `${rows.length} 条`;
    list.replaceChildren(...(rows.length ? rows.map((row) => {
      const open = el('button', { type: 'button', class: 'button', 'data-open-subagent': row.id }, '查看结果');
      open.onclick = () => { selectedId = row.id; render(); };
      return el('article', {
        class: 'item stack', 'data-subagent-run-id': row.id, 'data-status': row.status,
        'data-session-id': row.session_id,
      }, el('div', { class: 'row-head' },
          el('strong', {}, row.prompt || row.id),
          el('span', { class: `badge ${row.status}` }, subagentStatusLabels[row.status] ?? row.status)),
        el('p', { class: 'meta' }, `会话 ${row.session_id} · 父运行 ${row.parent_run_id ?? '—'} · ${stamp(row.created_at)}`),
        el('p', { class: 'meta' }, `授权工具：${(row.allowed_tools ?? []).join('、') || '无'} · 审批：${approvalLabel(row.approval_status)}`),
        el('p', { class: 'meta' }, `${row.tokens} tokens · ${row.steps} 步`),
        el('div', { class: 'actions' }, open));
    }) : [el('p', { class: 'empty' }, '还没有子代理运行；在工具页启用 delegate_task 后由聊天发起委派。')]));
    results.replaceChildren(...(rows.length ? rows.map((row) => el('article', {
      class: 'item stack', 'data-subagent-result': row.id,
    }, el('div', { class: 'row-head' }, el('strong', {}, subagentStatusLabels[row.status] ?? row.status),
        el('span', { class: `badge ${row.status}` }, `${row.steps} 步`)),
      el('p', {}, row.summary || '（无结果摘要）'),
      el('p', { class: 'meta' }, `${row.tokens} tokens · ${(row.allowed_tools ?? []).length} 个授权工具 · 审批 ${approvalLabel(row.approval_status)}`)))
      : [el('p', { class: 'empty' }, '没有结果摘要。')]));
    renderDetail(rows.find((row) => row.id === selectedId) ?? null);
    announced(`共 ${rows.length} 条子代理运行。`);
  };
  scopeFilter.onchange = render;
  const refresh = async () => {
    runs = await service.listSubagents();
    render();
  };
  await refresh();
}



const SELECTABLE = new Set(['read_file', 'list_files', 'write_file', 'delegate_task']);
const APPROVAL_TOOL = new Set(['write_file']);
const DELEGATION_TOOL = new Set(['delegate_task']);
const defaultToolSelection = () => ['read_file', 'list_files'];

function initTools(tools) {
  $('tools-title').textContent = '已注册的 Web 工具';
  page.querySelector('.meta').textContent = '来自实际工具注册表；只能通过聊天由 Agent 调用 Web 允许的工具。';
  page.querySelector('.panel-foot').textContent = '默认只读；写入、进程、网络与敏感扩展只有显式启用并在服务端本机配置允许、且经 Web 审批队列批准后才会执行，拒绝则不执行。子代理只拿到父轮本次已启用且可委派的后台工具，写入仍需审批，且不能继续委派或获得进程/网络能力。';
  const columns = page.querySelector('thead tr');
  columns.deleteCell(2);
  const input = $('tool-search');
  const sortedTools = sortToolsByName(tools);
  const selectableNames = new Set(tools
    .filter((tool) => tool.selectable)
    .map(({ schema }) => schema?.function?.name)
    .filter(Boolean));
  const render = () => {
    const term = input.value.trim().toLowerCase();
    const rows = sortedTools.filter(({ schema: { function: { name, description } } }) =>
      `${name} ${description ?? ''}`.toLowerCase().includes(term))
       .map(({ schema: { function: { name, description, parameters } }, selectable, delegatable,
                approval_required: approvalRequired, server_enabled: serverEnabled, kind }) => {
         const canSelect = Boolean(selectable) && serverEnabled !== false;
         const checked = canSelect && selectedTools().includes(name);
         const needsApproval = approvalRequired ?? APPROVAL_TOOL.has(name);
         const label = (on) => DELEGATION_TOOL.has(name) || kind === 'delegation'
           ? (on ? '已启用 · 委派（仅父轮）' : '未启用 · 委派（仅父轮）')
           : kind === 'process' || name === 'execute_command' || name === 'run_python'
             ? (on ? '已启用 · 进程（需审批 · 不可委派）' : '未启用 · 进程（需审批）')
             : kind === 'network' || name === 'http_get'
               ? (on ? '已启用 · 网络（需审批 · 不可委派）' : '未启用 · 网络（需审批）')
               : needsApproval
                 ? (on ? '已启用 · 需审批' : '未启用 · 需审批')
                 : delegatable ? (on ? '已启用 · 可委派' : '未启用 · 可委派')
                   : (on ? '已启用 · 只读' : '未启用');
         const toggle = el('label', { class: 'tool-toggle' },
           el('input', { type: 'checkbox', checked, disabled: !canSelect,
             'aria-label': `${name} 工具开关` }));
          const status = el('span', { class: 'badge' },
            canSelect ? label(checked) : '受限 · 不可用');
          toggle.querySelector('input').onchange = (event) => {
           const current = new Set(selectedTools());
           if (event.target.checked) current.add(name); else current.delete(name);
           if (!current.size) defaultToolSelection().forEach((item) => current.add(item));
           writeToolPrefs([...current].filter((item) => selectableNames.has(item)));
            status.textContent = label(event.target.checked);
         };
         return [name, description ?? '—',
            el('span', {}, toggle, status),
         el('details', {}, el('summary', {}, '参数 Schema'), code(parameters))];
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
    sessions = loadSessionHistory();
    const requested = new URLSearchParams(location.search).get('session');
    // Queues are history views, not chat entry points.  A link may point at a
    // session that this tab no longer has (an old tab, cleared storage, or a
    // server-side approval), so a stale id must not fail the whole page.
    const requestedRow = requested ? findBrowserSession(sessions, requested) : null;
    if (route === 'tasks' || route === 'approvals') currentSessionId = requestedRow?.id;
    else {
      currentSessionId = location.hash === '#new-session' || (route === 'settings' && requested === NO_SESSION)
        ? undefined
        : (route === 'sessions' ? requestedSession() : currentSession())?.id;
    }
    if (route === 'context' || route === 'checkpoints') {
      // Both pages only described capabilities the Web service does not expose.
      // Their navigation entries are gone, so an old bookmark lands on the kept
      // session detail instead of a permanently disabled card.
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
    else if (route === 'sessions') initSessionPage();
    else if (route === 'tasks') initTasks();
    else if (route === 'approvals') await initApprovals();
    else if (route === 'audit') await initAudit();
    else if (route === 'subagents') await initSubagents();
    else if (route === 'tools') initTools(await service.listTools());
    else if (route === 'settings') initSettings(runtimeInfo);
    page.hidden = false;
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