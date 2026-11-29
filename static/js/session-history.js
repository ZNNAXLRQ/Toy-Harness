const STORAGE_KEY = 'toy-harness-web-sessions-v2';
const LEGACY_STORAGE_KEY = 'toy-harness-web-sessions-v1';

const now = () => Date.now();

export function loadSessionHistory() {
  try {
    // Web sessions belong to one browser tab.  Using sessionStorage prevents a
    // second tab from observing or overwriting the first tab's transcript.
    const storage = globalThis.sessionStorage;
    const value = JSON.parse(storage.getItem(STORAGE_KEY) || storage.getItem(LEGACY_STORAGE_KEY) || '{}');
    return Array.isArray(value.web) ? value.web : [];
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

export function findBrowserSession(sessions, requested) {
  if (requested) return sessions.find((session) => session.id === requested) || null;
  return sessions[0] || null;
}

export function stableTurnId() {
  return `turn-${now()}-${Math.random().toString(16).slice(2)}`;
}

export function turnAnchor(sessionId, turnId) {
  return `turn-${sessionId}-${turnId}`;
}