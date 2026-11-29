import { mountSidebar } from './sidebar.js';
import { code, el, kv, table } from './views.js';
import { createWebService } from './web-service.js';
import { createBrowserSession, findBrowserSession, loadSessionHistory, saveSessionHistory, stableTurnId } from './session-history.js';
import { searchBrowserSessions, searchHref } from './session-search.js';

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
const descriptions = {
  approvals: 'Web 不提供审批队列或人工审批操作；不允许的工具由服务端直接拒绝。',
  tasks: 'Web 不提供操作队列或服务端会话状态；请在聊天页查看本轮事件。',
  sessions: 'Web 详情使用浏览器本地历史；服务端未提供恢复、检查点或回滚能力。',
  checkpoints: 'Web 不提供检查点或回滚操作。',
  subagents: 'Web 不提供子代理任务或结果查询。',
  audit: 'Web 不提供审计日志；只在聊天页显示最近一次请求随结果返回的事件摘要。',
  context: 'Web 不提供模型上下文查看或轮次恢复；每次请求只发送当前问题。',
};

function report(message = '') {
  $('error').textContent = message;
  $('error').hidden = !message;
}

function announced(message) { $('status').textContent = message; }

function createSession(title = '新会话') {
  const row = createBrowserSession(title); sessions.unshift(row); saveSessionHistory(sessions); return row;
}
function currentSession() {
  const requested = new URLSearchParams(location.search).get('session');
  const found = findBrowserSession(sessions, requested);
  // A stale/deep-linked id must never silently open another session.  This is
  // important for isolation when a tab is refreshed after its sessionStorage
  // has been cleared or when a link came from a different tab.
  if (requested && !found) throw new Error('此标签页找不到链接中的会话；请从工作区历史打开可用会话。');
  return found || createSession();
}
function sessionUrl(id, anchor = '') { return searchHref({ session_id: id, anchor }, location); }
function searchRows(query, scope = 'workspace') {
  return searchBrowserSessions(sessions, query, { scope, sessionId: currentSessionId });
}
function renderSearch(target, rows) { target.replaceChildren(...(rows.length ? rows.map((r) => el('a', { class: 'search-result', href: searchHref(r) }, el('strong', {}, r.label), el('span', { class: 'meta' }, `${r.type} · ${r.session_id}${r.anchor ? ` · ${r.anchor}` : ''}`))) : [el('p', { class: 'empty' }, '没有匹配结果。')])); }

function sortToolsByName(tools) {
  return tools.map((tool, index) => ({ tool, index })).sort((a, b) => {
    const left = a.tool.schema.function.name;
    const right = b.tool.schema.function.name;
    return left < right ? -1 : left > right ? 1 : a.index - b.index;
  }).map(({ tool }) => tool);
}

function initChrome() {
  document.body.dataset.mode = 'web';
  mode.textContent = 'Web 模式';
  document.querySelector('.header-tools .workspace').hidden = true;
  intro.textContent = '通过同源 HTTP 连接本机 Harness；不是静态演示。';
  footer.textContent = '本机 Harness Web · 不使用演示数据';
  $('loading').textContent = '正在加载 Web 页面…';
  $('skip').onclick = (event) => { event.preventDefault(); $('main').focus(); };
}

function initSidebar(sidebar) {
  const chat = sidebar.querySelector('.new-link');
  chat.href = 'index.html';
  chat.textContent = '返回聊天';
  if (route === 'chat') chat.setAttribute('aria-current', 'page');
  for (const link of sidebar.querySelectorAll('a')) {
    const url = new URL(link.href);
    url.searchParams.set('mode', 'web');
    link.href = url.href;
  }
  sidebar.querySelector('.nav-label').textContent = '本机 Web';
  const history = $('session-history');
  history.setAttribute('aria-label', 'Web 会话历史');
  history.replaceChildren(...sessions.map((s) => el('a', { href: sessionUrl(s.id), 'data-session-id': s.id, 'aria-current': s.id === currentSessionId ? 'page' : null }, s.title)));
  $('global-search').oninput = () => renderSearch($('global-search-results'), searchRows($('global-search').value));
  const settings = sidebar.querySelector('.sidebar-foot');
  settings.setAttribute('aria-label', 'Web 设置');
  settings.querySelector('strong').textContent = 'Web 设置';
  settings.querySelector('small').textContent = '运行能力';
}

function initChat() {
  heading.textContent = '聊天与本轮事件';
  intro.textContent = '聊天按 Web 模式保存在本浏览器；每次请求仍只发送当前问题。';
  const session = sessions.find((s) => s.id === currentSessionId);
  $('chat-session').textContent = `会话 · ${session.title}`;
  $('events-title').textContent = '本轮事件';
  document.querySelector('.event-panel .meta').textContent = '随结果返回 · 非实时推送';
  $('event-filter').closest('label').hidden = true;
  $('write').remove();
  const input = $('message');
  const send = $('send');
  const messages = $('chat-stream');
  const events = $('event-stream');
  const conversationSearch = $('conversation-search');
  const conversationResults = $('conversation-results');
  input.removeAttribute('maxlength'); // The API limits Unicode code points, not UTF-16 units.
  input.placeholder = '输入单轮问题…';
  messages.setAttribute('aria-label', '当前页面的聊天记录');
  events.setAttribute('aria-label', '本轮事件摘要');
  const renderHistory = () => {
    const query = conversationSearch?.value.trim().toLocaleLowerCase() ?? '';
    const turns = session.turns.filter((turn) => !query || `${turn.prompt} ${turn.response}`.toLocaleLowerCase().includes(query));
    if (conversationResults) conversationResults.textContent = query ? `${turns.length} 个匹配轮次` : '';
    messages.replaceChildren(...(turns.length ? turns.flatMap((turn) => [
      el('article', { class: 'message', id: `turn-${session.id}-${turn.id}` }, el('strong', {}, '你'), el('p', { class: 'message-text' }, turn.prompt)),
      turn.response ? el('article', { class: 'message update' }, el('strong', {}, 'Harness'), el('p', { class: 'message-text' }, turn.response)) : null,
    ].filter(Boolean)) : [el('p', { class: 'empty' }, query ? '没有匹配轮次。' : '还没有发送问题。')]));
  };
  conversationSearch?.addEventListener('input', renderHistory);
  renderHistory();
  const messageQuery = new URLSearchParams(location.search).get('message');
  if (messageQuery) queueMicrotask(() => document.getElementById(messageQuery)?.scrollIntoView({ block: 'center' }));
  const eventNote = (text) => events.replaceChildren(el('p', { class: 'empty' }, text));
  eventNote('暂无本轮事件。');

  const addMessage = (role, text) => {
    messages.append(el('article', { class: 'message' }, el('strong', {}, role),
      el('p', { class: 'message-text' }, text)));
    messages.scrollTop = messages.scrollHeight;
  };
  let busy = false;
  $('composer').onsubmit = async (event) => {
    event.preventDefault();
    if (busy) return;
    const prompt = input.value.trim();
    report();
    if (!prompt || Array.from(prompt).length > 8192) {
      report('请输入 1–8192 个字符。');
      input.focus();
      return;
    }
    busy = send.disabled = input.readOnly = true;
    send.textContent = '等待结果…';
    announced('正在运行本轮。');
    eventNote('正在运行；事件将在本轮结束后显示。');
    const ownerId = currentSessionId;
    const turn = { id: stableTurnId(), prompt, response: '', events: [] };
    session.turns.push(turn); session.updated_at = Date.now(); saveSessionHistory(sessions); renderHistory();
    input.value = '';
    try {
      const { result, events: rows, error } = await service.run(prompt);
      if (result.success) turn.response = result.response || '（本轮无文本答复）';
      else {
        turn.response = error;
        report(error);
      }
      turn.events = rows; session.updated_at = Date.now(); saveSessionHistory(sessions);
      if (ownerId === currentSessionId) renderHistory();
      events.replaceChildren(el('p', { class: 'meta' }, `运行 ID：${result.run_id}`),
        ...(rows.length ? rows.map(({ seq, kind, name, status, approved, success }) =>
          el('article', { class: 'event', 'data-event': kind }, el('h3', {}, `#${seq} ${kind}`),
            el('p', { class: 'meta' }, [name, status, typeof approved === 'boolean' && `策略允许：${approved ? '是' : '否'}`,
              typeof success === 'boolean' && `成功：${success ? '是' : '否'}`].filter(Boolean).join(' · ')))) :
          [el('p', { class: 'empty' }, '本轮没有返回事件。')]));
      events.scrollTop = 0;
      announced(result.success ? '已收到本轮答复和事件。' : '本轮失败，已显示服务端返回的事件。');
    } catch (cause) {
      turn.response = cause.message;
      turn.events = [];
      saveSessionHistory(sessions);
      if (ownerId === currentSessionId) renderHistory();
      report(cause.message);
      eventNote('未收到本轮事件。');
      announced('未收到本轮结果。');
    } finally {
      busy = send.disabled = input.readOnly = false;
      send.textContent = '发送消息';
    }
  };
}

function initTools(tools) {
  $('tools-title').textContent = '已注册的 Web 工具';
  page.querySelector('.meta').textContent = '来自实际工具注册表；只能通过聊天由 Agent 调用 Web 允许的工具。';
  page.querySelector('.panel-foot').textContent = '当前限制：只读。标为「未启用」的工具不可调用；此页不提供执行入口。';
  const columns = page.querySelector('thead tr');
  columns.deleteCell(2);
  const input = $('tool-search');
  const sortedTools = sortToolsByName(tools);
  const render = () => {
    const term = input.value.trim().toLowerCase();
    table('tool-list', sortedTools.filter(({ schema: { function: { name, description } } }) =>
      `${name} ${description ?? ''}`.toLowerCase().includes(term))
      .map(({ schema: { function: { name, description, parameters } }, enabled }) => [name, description ?? '—',
        el('span', { class: 'badge' }, enabled ? '已启用 · 只读' : '未启用'),
        el('details', {}, el('summary', {}, '参数 Schema'), code(parameters))]), '没有匹配的工具。');
  };
  input.oninput = render;
  render();
}

function initSettings(provider) {
  const section = el('section', { class: 'card panel stack' }, el('h2', {}, 'Web 运行能力'),
    kv([['Provider 模式', provider === 'offline' ? '离线 FakeProvider（脚本化回复）' : '服务端配置的 Provider'],
      ['聊天', '单轮'], ['工具策略', '只读'], ['事件返回', '随结果返回'], ['会话恢复', '不支持']]),
    el('p', { class: 'meta' }, '此页面不读取或修改模型配置，也不显示或接收密钥。'));
  page.replaceChildren(section);
}

let sidebar;
async function start() {
  report();
  $('retry').hidden = true;
  $('loading').hidden = false;
  page.setAttribute('aria-busy', 'true');
  try {
    sessions = loadSessionHistory();
    currentSessionId = currentSession().id;
    if (!sidebar) {
      sidebar = await mountSidebar($('sidebar-slot'));
      initSidebar(sidebar);
    }
    if (Object.hasOwn(descriptions, route) && !['sessions', 'context', 'checkpoints'].includes(route)) {
      page.replaceChildren(el('section', { class: 'card panel stack' }, el('h2', {}, 'Web 尚未接入'),
        el('p', { class: 'empty' }, descriptions[route])));
    } else {
      const provider = await service.getRuntime();
      mode.textContent = provider === 'offline' ? 'Web 模式 · 离线' : 'Web 模式 · 已配置 Provider';
      if (route === 'chat') initChat();
      else if (route === 'sessions') {
        const current = sessions.find((s) => s.id === currentSessionId);
        page.querySelector('#session-summary')?.replaceChildren(...[['会话 ID', current.id], ['消息轮次', current.turns.length], ['状态', '本地历史']].flatMap(([k, v]) => [el('dt', {}, k), el('dd', {}, v)]));
        page.querySelector('#recovery-action')?.replaceChildren(el('p', { class: 'meta' }, '真实 Web 服务未提供恢复 API；只能查看浏览器保存的历史。'));
        $('new-session-form').onsubmit = (event) => {
          event.preventDefault();
          const row = createSession($('new-session').value);
          location.assign(sessionUrl(row.id));
        };
        $('context-recovery-action')?.replaceChildren(el('p', { class: 'notice' }, 'Web 服务未提供恢复、检查点或回滚 API；以下上下文仅来自本浏览器保存的当前会话。'));
      } else if (route === 'context' || route === 'checkpoints') {
        const current = sessions.find((s) => s.id === currentSessionId);
        page.replaceChildren(el('section', { class: 'card panel stack' },
          el('h2', {}, route === 'context' ? '会话上下文' : '检查点与回滚'),
          el('p', { class: 'meta' }, `当前会话：${current.title} · ${current.turns.length} 个问答轮次`),
          el('p', { class: 'notice' }, route === 'context'
            ? 'Web 每轮只提交当前问题；服务端没有上下文读取或恢复接口。浏览器本地历史可在会话详情查看。'
            : 'Web 服务没有检查点或回滚接口；真实状态不会被模拟修改。'),
          el('a', { class: 'button', href: `sessions.html?mode=web&session=${current.id}#${route === 'context' ? 'context' : 'checkpoint-rollback'}` }, '打开会话详情')));
      }
      else if (route === 'tools') initTools(await service.listTools());
      else if (route === 'settings') initSettings(provider);
    }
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