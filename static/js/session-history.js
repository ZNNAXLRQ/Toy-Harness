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
  globalThis.sessionStorage.setItem(STORAGE_KEY, JSON.stringify({ web: sessions }));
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