const STORAGE_KEY = 'toy-harness-web-sessions-v1';

const now = () => Date.now();

export function loadSessionHistory() {
  try {
    const value = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}');
    return Array.isArray(value.web) ? value.web : [];
  } catch {
    return [];
  }
}

export function saveSessionHistory(sessions) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify({ web: sessions }));
}

export function createBrowserSession(title = '新会话') {
  const id = `web-${crypto.randomUUID?.() || `${now()}-${Math.random()}`}`;
  return { id, title: title.trim() || '新会话', created_at: now(), updated_at: now(), turns: [] };
}

export function findBrowserSession(sessions, requested) {
  return sessions.find((session) => session.id === requested) || sessions[0] || null;
}

export function stableTurnId() {
  return `turn-${now()}-${Math.random().toString(16).slice(2)}`;
}

export function turnAnchor(sessionId, turnId) {
  return `turn-${sessionId}-${turnId}`;
}