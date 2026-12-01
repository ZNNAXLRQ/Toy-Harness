// Web sessions use a tab-local namespace.
const STORAGE_KEY = 'toy-harness.web.sessions.v3';
const LEGACY_STORAGE_KEYS = ['toy-harness-web-sessions-v2', 'toy-harness-web-sessions-v1'];

const now = () => Date.now();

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

export function createBrowserSession(title = '新会话') {
  const id = `web-${crypto.randomUUID?.() || `${now()}-${Math.random()}`}`;
  return { id, title: title.trim() || '新会话', created_at: now(), updated_at: now(), turns: [] };
}

export function renameBrowserSession(session, title) {
  const value = title.trim();
  if (!value) throw new Error('会话名称不能为空。');
  session.title = value;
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