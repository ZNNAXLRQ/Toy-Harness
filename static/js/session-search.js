import { turnAnchor } from './session-history.js';

export function searchBrowserSessions(sessions, query, { scope = 'workspace', sessionId = null } = {}) {
  const term = String(query || '').trim().toLocaleLowerCase();
  if (!term) return [];
  return sessions.filter((session) => scope !== 'session' || session.id === sessionId).flatMap((session) => {
    const rows = [];
    if (scope === 'workspace' && `${session.title} ${session.id}`.toLocaleLowerCase().includes(term)) {
      rows.push({ type: 'session', session_id: session.id, session_title: session.title, status: '本地历史', label: session.title, anchor: null });
    }
    for (const turn of session.turns || []) {
      // Search the complete persisted Q&A body, but navigate to one stable
      // turn anchor rather than to an ephemeral message node.
      const body = `${turn.prompt || ''} ${turn.response || ''} ${(turn.events || []).map((event) => `${event.kind || ''} ${event.name || ''}`).join(' ')}`.toLocaleLowerCase();
      if (body.includes(term)) rows.push({ type: 'message', session_id: session.id,
        session_title: session.title, status: '已记录', label: turn.prompt || turn.response, id: turn.id, anchor: turnAnchor(session.id, turn.id),
        created_at: turn.created_at || session.updated_at });
    }
    return rows;
  });
}

export function searchHref(result, location = globalThis.location) {
  const url = new URL('index.html', location.href);
  url.searchParams.set('mode', 'web');
  url.searchParams.set('session', result.session_id);
  if (result.anchor) url.searchParams.set('message', result.anchor);
  return `${url.pathname}${url.search}`;
}