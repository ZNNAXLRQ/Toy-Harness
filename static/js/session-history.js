// Web sessions use a tab-local namespace.
const STORAGE_KEY = 'toy-harness.web.sessions.v3';
const LEGACY_STORAGE_KEYS = ['toy-harness-web-sessions-v2', 'toy-harness-web-sessions-v1'];

const now = () => Date.now();

// Mirrors the DSH first-prompt fallback: a deterministic, model-free summary
// limited to a short prefix of the first human message.
const TITLE_MAX_CHARS = 24;
const TITLE_ELLIPSIS = '…';

// Terminal and markdown noise must not leak into a title, and a leading list or
// heading marker would make an otherwise useful message look like punctuation.
const TITLE_OSC = /(?:\u001B\]|\u009D)(?:(?!\u0007|\u001B\\)[\s\S])*(?:\u0007|\u001B\\|$)/gu;
const TITLE_CSI = /(?:\u001B\[|\u009B)[0-?]*[ -/]*[@-~]/gu;
const TITLE_ESC = /\u001B[@-_]/gu;
const TITLE_CONTROL = /[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F-\u009F]/gu;
const TITLE_INVISIBLE = /[\u200B\u200E\u200F\u202A-\u202E\u2060-\u2064\u2066-\u206F\uFEFF]/gu;
const TITLE_PREFIX = /^(?:#{1,6}\s+|>+\s*|[-*+]\s+|\d+[.)]\s+)+/u;

/**
 * Build the deterministic first-message title.  The first non-empty line is
 * normalized to one space-separated line, decorative leading markers are
 * dropped, and a long line is cut on a character boundary with an ellipsis.
 * The same input always yields the same title, so a reload cannot rename a
 * session differently.
 */
export function summarizePrompt(input, maxChars = TITLE_MAX_CHARS) {
  const limit = Number.isInteger(maxChars) && maxChars > 0 ? maxChars : TITLE_MAX_CHARS;
  const line = String(input ?? '')
    .replace(TITLE_OSC, '')
    .replace(TITLE_CSI, '')
    .replace(TITLE_ESC, '')
    .replace(TITLE_CONTROL, '')
    .replace(TITLE_INVISIBLE, '')
    .split(/\r?\n/u)
    .map((value) => value.trim())
    .find(Boolean) ?? '';
  const text = line.replace(TITLE_PREFIX, '').replace(/\s+/gu, ' ').trim();
  if (!text) return '';
  const characters = Array.from(text);
  if (characters.length <= limit) return text;
  const clipped = characters.slice(0, limit).join('');
  const boundary = clipped.lastIndexOf(' ');
  const head = (boundary >= Math.ceil(limit / 2) ? clipped.slice(0, boundary) : clipped).trimEnd();
  return `${head || clipped.trimEnd()}${TITLE_ELLIPSIS}`;
}

function normalizeTurn(turn, session, index) {
  if (turn == null || typeof turn !== 'object') return turn;
  if (typeof turn.id !== 'string' || !turn.id) {
    // Legacy rows only stored the run id or the creation time.  Derive one
    // deterministic id so the chat anchor and the queue target agree after a
    // reload, even before this normalized payload is saved again.
    turn.id = typeof turn.run_id === 'string' && turn.run_id
      ? `run-${turn.run_id}`
      : `turn-${Number(turn.created_at) || Number(session?.updated_at) || 0}-${index}`;
  }
  if (!Array.isArray(turn.events)) turn.events = [];
  if (turn.status == null) {
    // Old records only persisted the redacted events.  A pending approval is
    // still open unless the same call (or approval id) has a decision event.
    const events = Array.isArray(turn.events) ? turn.events : [];
    const openApproval = events.some((event) => event?.kind === 'approval_required'
      && !events.some((candidate) => candidate?.kind === 'approval_decided'
        && ((candidate.call_id != null && candidate.call_id === event.call_id)
          || (candidate.approval_id != null && candidate.approval_id === event.approval_id))));
    turn.status = openApproval ? 'waiting_approval' : (turn.response ? 'completed' : 'running');
  }
  return turn;
}

function normalizeSessions(value) {
  const rows = Array.isArray(value?.web) ? value.web : Array.isArray(value) ? value : [];
  return rows.filter((session) => session != null && typeof session === 'object').map((session) => {
    if (!Array.isArray(session.turns)) session.turns = [];
    session.turns.forEach((turn, index) => normalizeTurn(turn, session, index));
    // A title the user typed must never be replaced by the first-message
    // summary; legacy records predate the source flag, so a non-default title
    // counts as manual.  Untouched records keep the plain default title.
    if (session.title_source !== 'manual' && session.title_source !== 'auto' && session.title_source !== 'default') {
      session.title_source = typeof session.title === 'string' && session.title.trim() && session.title !== '新会话'
        ? 'manual' : 'default';
    }
    // A tab upgraded from a build without first-prompt titles already holds a
    // transcript under the plain default name.  Adopt the title the first
    // non-empty user message would have produced, in history order, so the
    // detail card and the history column agree with the naming rule.  This is a
    // display migration: `created_at`/`updated_at` stay as saved, later rounds
    // never become the title, and a manual or already summarized name is kept.
    if (session.title_source === 'default' && session.turns.length > 0) {
      const summary = session.turns.reduce((found, turn) => found || summarizePrompt(turn?.prompt), '');
      if (summary) {
        session.title = summary;
        session.title_source = 'auto';
      }
    }
    return session;
  });
}

export function loadSessionHistory() {
  try {
    // Web sessions belong to one browser tab.  Using sessionStorage prevents a
    // second tab from observing or overwriting the first tab's transcript.
    const storage = globalThis.sessionStorage;
    const legacy = LEGACY_STORAGE_KEYS.map((key) => storage.getItem(key)).find(Boolean);
    const value = JSON.parse(storage.getItem(STORAGE_KEY) || legacy || '{}');
    return normalizeSessions(value);
  } catch {
    return [];
  }
}

export function saveSessionHistory(sessions) {
  // Tab records never carry the merged view's back-pointers; dropping them here
  // keeps a display cache (or an accidental in-memory link) out of the stored
  // payload and avoids a circular JSON write.
  globalThis.sessionStorage.setItem(STORAGE_KEY, JSON.stringify({ web: sessions }, (key, value) =>
    key === 'local' || key === 'detail' ? undefined : value));
}

export function createBrowserSession(title = '新会话', { titleSource = 'default' } = {}) {
  const id = `web-${crypto.randomUUID?.() || `${now()}-${Math.random()}`}`;
  return { id, title: title.trim() || '新会话', title_source: titleSource, created_at: now(), updated_at: now(), turns: [] };
}

export function renameBrowserSession(session, title) {
  const value = title.trim();
  if (!value) throw new Error('会话名称不能为空。');
  session.title = value;
  // A user rename pins the title: the first-message summary may never replace it.
  session.title_source = 'manual';
  session.updated_at = now();
  return session;
}

// Name the session once, from the first non-empty user message, exactly like the
// DSH first-prompt fallback.  The browser generates this locally: no model call,
// no request, and no overwrite of a title the user typed.
export function autoNameBrowserSession(session, prompt) {
  if (!session || session.title_source === 'manual') return session;
  if ((session.turns ?? []).length > 0) return session;
  const title = summarizePrompt(prompt);
  if (!title) return session;
  session.title = title;
  session.title_source = 'auto';
  session.updated_at = now();
  return session;
}

export function findBrowserSession(sessions, requested) {
  if (requested) return sessions.find((session) => session.id === requested) || null;
  return sessions[0] || null;
}

export function stableTurnId() {
  return `turn-${now()}-${Math.random().toString(16).slice(2)}`;
}

export function latestTurn(session) {
  return Array.isArray(session?.turns) && session.turns.length ? session.turns[session.turns.length - 1] : null;
}

export function historicalTurns(session) {
  const turns = Array.isArray(session?.turns) ? session.turns : [];
  return turns.length > 1 ? turns.slice(0, -1) : [];
}

export function turnForRun(session, runId) {
  if (runId == null) return null;
  const wanted = String(runId);
  return (session?.turns ?? []).find((turn) => String(turn?.run_id ?? '') === wanted) ?? null;
}

export function turnAnchor(sessionId, turnId) {
  const id = turnId != null && typeof turnId === 'object'
    ? turnId.id ?? (turnId.run_id ? `run-${turnId.run_id}` : `turn-${Number(turnId.created_at) || 0}`)
    : turnId;
  return `turn-${sessionId}-${id}`;
}

// --- server-backed session views ---------------------------------------
//
// The SQLite history is the source for every session created through the Web
// API.  The browser keeps its old tab-local records as an independent, view-only
// group: they are never uploaded and never overwrite a server row.  These pure
// projections keep the merge rule testable without a DOM.

const SERVER_TITLE_FALLBACK = '未命名会话';

export function serverSessionView(row) {
  const title = typeof row?.title === 'string' && row.title.trim() ? row.title : SERVER_TITLE_FALLBACK;
  return {
    id: String(row?.id ?? ''),
    title,
    // The server does not persist a title source; the detail page can compare
    // the title with the first prompt to tell a manual name from the auto one.
    title_source: 'server',
    created_at: Number(row?.created_at) || 0,
    updated_at: Number(row?.updated_at) || Number(row?.created_at) || 0,
    turns: [],
    server: true,
    workspace_id: row?.workspace_id ?? null,
    cwd: row?.cwd ?? null,
    status: row?.status ?? 'unknown',
    resumable: Boolean(row?.resumable),
    active: Boolean(row?.active),
    local: null,
  };
}

/**
 * Merge server rows with the tab-local records.
 *
 * A server row always wins the identity, title and timestamps.  A local record
 * with the same id contributes only its display cache (`turns`, attachments,
 * model/permission choices); a local-only record stays visible in its own group
 * with `server: false`.  Nothing here writes to the server.
 */
export function mergeSessionViews(localSessions, serverRows) {
  const merged = new Map();
  for (const row of Array.isArray(serverRows) ? serverRows : []) {
    if (row == null || typeof row !== 'object' || typeof row.id !== 'string') continue;
    const view = serverSessionView(row);
    merged.set(view.id, view);
  }
  for (const record of Array.isArray(localSessions) ? localSessions : []) {
    if (record == null || typeof record !== 'object' || typeof record.id !== 'string') continue;
    const turns = Array.isArray(record.turns) ? record.turns : [];
    const existing = merged.get(record.id);
    if (existing) {
      // A continued legacy record keeps its un-uploaded title in this tab; the
      // server row still wins status, workspace, timestamps and history.
      const keepTitle = record.keep_title === true && typeof record.title === 'string' && record.title.trim();
      merged.set(record.id, { ...existing, local: record, turns,
        ...(keepTitle ? { title: record.title, title_source: record.title_source } : {}) });
    } else merged.set(record.id, {
      ...record, turns, server: false, workspace_id: null, cwd: null,
      status: 'local', resumable: false, active: false, local: record,
      title: typeof record.title === 'string' && record.title.trim() ? record.title : SERVER_TITLE_FALLBACK,
    });
  }
  return [...merged.values()].sort((left, right) =>
    (Number(right.updated_at) || 0) - (Number(left.updated_at) || 0));
}

/**
 * Project the durable session detail into chat turns.
 *
 * `detail.turns[].id` is the run id the SSE stream uses, so operation links and
 * chat anchors stay stable across a reload.  User and assistant messages are
 * grouped by `turn_id`; events keep their server sequence.
 */
export function turnsFromServerDetail(detail) {
  const messages = Array.isArray(detail?.messages) ? detail.messages : [];
  const events = Array.isArray(detail?.events) ? detail.events : [];
  return (Array.isArray(detail?.turns) ? detail.turns : []).map((turn) => {
    const id = String(turn?.id ?? '');
    const rows = messages.filter((message) => String(message?.turn_id ?? '') === id);
    const user = rows.find((message) => message?.role === 'user');
    const assistant = [...rows].reverse().find((message) => message?.role === 'assistant');
    const status = turn?.status ?? 'completed';
    let response = typeof assistant?.content === 'string' ? assistant.content : '';
    if (!response && status === 'waiting_approval') {
      response = '本轮已暂停，等待审批。请到审批队列批准或拒绝后继续。';
    } else if (!response && status === 'failed') {
      response = '本轮失败；服务端已记录该轮状态。';
    }
    return {
      id,
      run_id: id,
      prompt: typeof user?.content === 'string' ? user.content : '（历史轮次）',
      response,
      status,
      created_at: Number(turn?.started_at) || Number(turn?.finished_at) || 0,
      events: events.filter((event) => String(event?.run_id ?? '') === id),
      server: true,
    };
  });
}

/**
 * Merge the durable turns with the tab's display cache.
 *
 * The server keeps prompt/response/status/events; a matching local turn only
 * re-attaches display-only metadata (attachment labels, model and permission
 * snapshot) that the public history contract deliberately does not store.  A
 * local turn that the server has not persisted yet (the live round) is appended
 * so an in-flight request never disappears from the page.
 */
export function mergeTurnViews(serverTurns, localTurns) {
  const cached = Array.isArray(localTurns) ? localTurns : [];
  const byRun = new Map();
  for (const turn of cached) {
    for (const key of [turn?.run_id, turn?.id]) {
      if (key == null || key === '') continue;
      const text = String(key);
      if (!byRun.has(text)) byRun.set(text, turn);
    }
  }
  const merged = (Array.isArray(serverTurns) ? serverTurns : []).map((turn) => {
    const local = byRun.get(String(turn?.id ?? '')) ?? byRun.get(String(turn?.run_id ?? ''));
    if (!local) return turn;
    return {
      ...turn,
      ...(local.attachments?.length ? { attachments: local.attachments } : {}),
      ...(local.model ? { model: local.model } : {}),
      ...(local.permission ? { permission: local.permission } : {}),
    };
  });
  const known = new Set(merged.flatMap((turn) =>
    [turn?.id, turn?.run_id].filter((value) => value != null && value !== '').map(String)));
  for (const turn of cached) {
    const keys = [turn?.id, turn?.run_id]
      .filter((value) => value != null && value !== '').map(String);
    if (keys.some((key) => known.has(key))) continue;
    merged.push(turn);
  }
  return merged;
}

/** The title source shown on the detail page for one server session. */
export function serverTitleSource(title, detail) {
  const user = (Array.isArray(detail?.messages) ? detail.messages : [])
    .find((message) => message?.role === 'user');
  const summary = summarizePrompt(user?.content);
  return summary && summary === String(title ?? '').trim() ? 'auto' : 'manual';
}
