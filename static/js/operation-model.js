// Pure operation read-model projection for demo snapshots and Web public events.

const asString = (value) => value == null ? null : String(value);
const payloadOf = (event) => event?.payload && typeof event.payload === 'object' ? event.payload : {};
const detailOf = (entry) => {
  if (typeof entry?.detail !== 'string') return entry?.detail ?? {};
  try { return JSON.parse(entry.detail); } catch { return {}; }
};
const timeOf = (value) => Number.isFinite(Number(value)) ? Number(value) : 0;
const eventKind = (event) => asString(event?.kind ?? event?.type) ?? 'event';
const eventTime = (event) => timeOf(event?.timestamp ?? event?.created_at);
const eventPayload = (event) => ({ ...payloadOf(event), ...event });

function sessionIdOf(snapshot, source = {}) {
  const session = snapshot?.session ?? source.session_id ?? source.parent_session_id;
  return asString(typeof session === 'object' ? session?.id : session);
}
// Subagent tool calls live under a run-scoped call id (``<run>:<call>``); the
// scheduler and the approval store both use that spelling.  Snapshots written
// before the scheduler published it only carry the bare call id, which would
// collide with a parent call reusing the same id in one turn.  Rebuild the
// scoped id from the event's subagent run so both rows stay addressable.
function scopedCallKey(source) {
  const payload = payloadOf(source);
  const callId = asString(source?.call_id ?? payload.call_id);
  const runId = asString(source?.subagent_run_id ?? payload.subagent_run_id);
  if (callId == null || runId == null) return null;
  return callId === runId || callId.startsWith(`${runId}:`) ? callId : `${runId}:${callId}`;
}
function keyOf(source) {
  const payload = payloadOf(source);
  return scopedCallKey(source) ?? asString(source?.operation_id ?? payload.operation_id
    ?? source?.call_id ?? payload.call_id
    ?? source?.tool_call_id ?? payload.tool_call_id ?? source?.approval_id ?? payload.approval_id
    ?? source?.run_id ?? payload.run_id ?? source?.checkpoint_id ?? payload.checkpoint_id
    ?? source?.id ?? payload.id);
}
function approvalStatus(snapshot, approval) {
  if (approval?.status) return String(approval.status).toLowerCase();
  if (approval?.decision) return String(approval.decision).toLowerCase();
  const id = asString(approval?.id);
  for (const entry of snapshot?.audit ?? []) {
    const detail = detailOf(entry);
    if (detail?.approval_id === id && entry.action === 'approval_expired') return 'expired';
  }
  for (const event of snapshot?.events ?? []) {
    const payload = payloadOf(event);
    if (['approval_cancelled', 'approval_canceled'].includes(eventKind(event))
      && asString(payload.approval_id ?? payload.id) === id) return 'cancelled';
  }
  return 'pending';
}
const executionStatus = (call) => call?.status ?? call?.execution_status ?? null;
const terminalKinds = new Set(['agent_end', 'turn_completed', 'turn_failed']);

// One stable turn identity is shared by the chat anchor and the operation
// projection.  Old browser records may only carry a run id (or nothing at all),
// so the fallback stays deterministic for the persisted payload.
export function turnKey(turn, index = 0) {
  const id = asString(turn?.id);
  if (id) return id;
  const run = asString(turn?.run_id);
  if (run) return `run-${run}`;
  return `turn-${timeOf(turn?.created_at)}-${index}`;
}

export function operationApprovalId(operation) {
  const approvals = Array.isArray(operation?.approvals) ? operation.approvals : [];
  const attached = [...approvals].reverse().find((item) => asString(item?.id) != null);
  if (attached) return asString(attached.id);
  const events = Array.isArray(operation?.events) ? operation.events : [];
  const event = [...events].reverse().find((item) => {
    const payload = payloadOf(item);
    return asString(item?.approval_id ?? payload.approval_id) != null;
  });
  return event == null ? null : asString(event.approval_id ?? payloadOf(event).approval_id);
}

function eventApprovalId(event) {
  const payload = payloadOf(event);
  return asString(event?.approval_id ?? payload.approval_id);
}

// Approvals are folded into their owning call/turn row whenever an alias
// exists.  Only an orphan approval keeps its own row, so the queue never shows
// the same approval twice as a plain operation.
function dedupeApprovalRows(rows) {
  const linked = new Set();
  for (const row of rows) {
    if (row.kind === 'approval') continue;
    for (const approval of row.approvals ?? []) if (approval?.id != null) linked.add(asString(approval.id));
    for (const event of row.events ?? []) {
      const id = eventApprovalId(event);
      if (id != null) linked.add(id);
    }
  }
  const seen = new Set(); const result = [];
  for (const row of rows) {
    if (row.kind === 'approval') {
      const ids = (row.approvals ?? []).map((approval) => asString(approval?.id)).filter(Boolean);
      if (linked.has(asString(row.id)) || ids.some((id) => linked.has(id))) continue;
    }
    if (seen.has(row.id)) continue;
    seen.add(row.id); result.push(row);
  }
  return result;
}

function normalizeTurnEvent(event, index, turn, turnId) {
  if (event == null || typeof event !== 'object') return event;
  const payload = payloadOf(event);
  const kind = eventKind(event);
  const run_id = asString(event.run_id ?? payload.run_id) ?? asString(turn?.run_id) ?? turnId;
  const seq = Number.isInteger(event.seq) ? event.seq
    : Number.isInteger(payload.seq) ? payload.seq : index + 1;
  const createdAt = event.created_at ?? event.timestamp ?? turn?.created_at;
  return { ...event, kind, run_id, seq,
    ...(createdAt == null ? {} : { timestamp: event.timestamp ?? createdAt, created_at: createdAt }) };
}

/**
 * Project one persisted browser turn.  Web events are already redacted; this
 * helper only adds the turn-level stable identity that the public event stream
 * does not carry, so a refresh can rebuild the same operation rows.
 */
export function projectTurnOperations(session, turn, { index = 0, turnId = turnKey(turn, index) } = {}) {
  if (!turn || typeof turn !== 'object') return [];
  const sessionId = asString(typeof session === 'object' ? session?.id : session);
  const events = (Array.isArray(turn.events) ? turn.events : [])
    .map((event, eventIndex) => normalizeTurnEvent(event, eventIndex, turn, turnId));
  const rows = projectOperations({
    session: { id: sessionId }, events,
    approvals: Array.isArray(turn.approvals) ? turn.approvals : [],
    tool_calls: Array.isArray(turn.tool_calls) ? turn.tool_calls : [],
  }, { descending: false });
  const calls = new Map((turn.calls ?? []).map(call => [call.id, call]));
  return dedupeApprovalRows(rows).filter(row => !calls.get(row.id)?.reverted).map((row) => {
    row.call = calls.get(row.id);
    const agent = turn.agents?.find(item => item.parent_call_id === row.id);
    if (agent?.summary) row.subagent_summary = agent;
    row.failure = row.call?.failure ?? (row.events.some(event => ['turn_failed', 'agent_end'].includes(event.kind)) ? turn.failure : null);
    row.turn_id = turnId;
    row.turn_index = index;
    row.turn_prompt = turn.prompt ?? null;
    row.turn_run_id = asString(turn.run_id) ?? null;
    row.turn_status = turn.status ?? null;
    row.session_title = session?.title ?? null;
    return row;
  });
}

// Internal phase snapshots are not user-created or write-before recovery points.
export const isRecoveryCheckpoint = (point) => point.kind === 'manual' || point.kind === 'write';

// Checkpoints and rollback attempts are session-level records, not chat turns.
export function projectRecoveryOperations(session, checkpoints = [], audits = []) {
  const org = { session_id: session.id, session_title: session.title, turn_id: null };
  return [
    ...checkpoints.filter((point) => point.session_id === session.id && isRecoveryCheckpoint(point)).map((point) => ({
      ...org, id: point.id, checkpoint_id: point.id, kind: 'checkpoint', status: 'created',
      checkpoint: point,
      label: point.description || (point.kind === 'write' ? '自动检查点' : '手动检查点'),
      created_at: point.created_at,
    })),
    ...audits.filter((audit) => audit.session_id === session.id && audit.action === 'rollback_performed')
      .flatMap((audit) => {
        const detail = detailOf(audit);
        if (!detail?.rollback_id || !detail?.checkpoint_id) return [];
        const status = detail.ok ? 'completed' : detail.counts?.reverted ? 'partial' : 'failed';
        return [{ ...org, id: detail.rollback_id, checkpoint_id: detail.checkpoint_id, kind: 'rollback',
          status, execution_status: status, label: '检查点回滚', created_at: audit.created_at, recovery: detail }];
      }),
  ].sort((a, b) => timeOf(b.created_at) - timeOf(a.created_at));
}

/** Rebuild the queue read-model from the browser's tab-local session history. */
export function projectHistoryOperations(sessions = []) {
  const merged = new Map();
  for (const session of Array.isArray(sessions) ? sessions : []) {
    const turns = Array.isArray(session?.turns) ? session.turns : [];
    turns.forEach((turn, index) => {
      // A tool call id is only unique inside its own run/turn.  The next round
      // of the same session may reuse the id, so the dedupe tuple has to carry
      // the stable turn identity; collapsing on session + bare call id would
      // drop the newer round from the queue and from every deep link.
      const turnId = turnKey(turn, index);
      for (const row of projectTurnOperations(session, turn, { index, turnId })) {
        const key = `${asString(row.session_id)}:${turnId}:${asString(row.id)}`;
        const existing = merged.get(key);
        if (!existing) merged.set(key, row);
        // Repeated snapshots of one turn (a legacy record written twice) still
        // merge into the richer row instead of showing the operation twice.
        else if ((row.events?.length ?? 0) > (existing.events?.length ?? 0)) merged.set(key, row);
      }
    });
  }
  return [...merged.values()]
    .sort((a, b) => (b.created_at - a.created_at) || String(a.id).localeCompare(String(b.id)));
}

/**
 * Operations of every persisted turn before the latest one.  The chat page
 * shows these under its current round, so a round that scrolled out of the live
 * stream stays reachable through its own operation links.
 */
export function projectArchivedOperations(session) {
  const turns = Array.isArray(session?.turns) ? session.turns : [];
  if (turns.length < 2) return [];
  const latestIndex = turns.length - 1;
  return projectHistoryOperations([session])
    .filter((row) => Number.isInteger(row.turn_index) && row.turn_index < latestIndex);
}

/** Convert one snapshot into stable operation rows, newest first by default. */
export function projectOperations(snapshot = {}, { descending = true } = {}) {
  snapshot ??= {};
  const rows = new Map(); const aliases = new Map();
  const session_id = sessionIdOf(snapshot);
  const sourceEvents = Array.isArray(snapshot.events) ? snapshot.events : [];
  const messages = Array.isArray(snapshot.messages) ? snapshot.messages : [];
  const hasDemoTurns = messages.some((message) => message?.role === 'user');
  const publicEvents = sourceEvents.some((event) => event?.kind != null || event?.timestamp != null);
  const eventRows = []; let current = null; let activeTurn = null;
  const resolve = (value) => { const key = asString(value); return key == null ? null : aliases.get(key) ?? key; };
  const ensure = (source, kind, status, label, createdAt, operationId = keyOf(source)) => {
    const raw = asString(operationId) ?? `${kind}:${timeOf(createdAt)}:${rows.size}`;
    const id = resolve(raw) ?? raw; let row = rows.get(id);
    if (!row) {
      row = { id, operation_key: id, session_id, kind, label: label ?? id,
        status: status ?? 'unknown', approval_status: null, execution_status: null,
        created_at: timeOf(createdAt), detail: source ?? null, events: [], approvals: [],
        tool_calls: [], checkpoints: [], subagents: [], subagent_summary: null,
        progress: null, last_event: null }; rows.set(id, row);
    }
    if (operationId != null) aliases.set(asString(operationId), id);
    if (createdAt != null && row.created_at === 0) row.created_at = timeOf(createdAt);
    return row;
  };
  const attach = (row, collection, value, alias) => {
    row[collection].push(value); if (alias != null) aliases.set(asString(alias), row.id);
    const timestamp = value?.timestamp ?? value?.created_at;
    if (timestamp != null) row.created_at = row.created_at === 0
      ? timeOf(timestamp) : Math.min(row.created_at, timeOf(timestamp));
  };
  const startTurn = (event, index, id, label) => {
    current = ensure(event, 'turn', 'running', label, eventTime(event), id);
    activeTurn = current;
    eventRows.push({ event, row: current, index }); return current;
  };
  for (let index = 0; index < sourceEvents.length; index++) {
    const event = sourceEvents[index]; const kind = eventKind(event); const payload = eventPayload(event);
    if (kind === 'rollback_performed') {
      const checkpointId = asString(payload.checkpoint?.id ?? payload.checkpoint_id) ?? 'unknown';
      const eventId = asString(event.id ?? payload.event_id ?? payload.rollback_id);
      const rollbackId = eventId ?? `rollback:${checkpointId}:${index}`;
      current = ensure(event, 'rollback', payload.failed?.length ? 'failed' : 'completed',
        `rollback:${checkpointId}`, eventTime(event), rollbackId);
      eventRows.push({ event, row: current, index });
      attach(current, 'events', event, rollbackId);
      current.rollback = payload;
      continue;
    }
    if (hasDemoTurns && kind === 'user_message') startTurn(event, index, `turn:${asString(event.seq ?? payload.seq ?? index)}`, payload.content ?? kind);
    else if (kind === 'checkpoint_created') {
      const checkpointId = asString(payload.checkpoint_id ?? payload.id) ?? `checkpoint:${index}`;
      const parent = resolve(payload.operation_id ?? payload.parent_operation_id);
      current = parent && rows.get(parent)
        ? rows.get(parent)
        : ensure(event, 'checkpoint', 'created', payload.description ?? checkpointId, eventTime(event), checkpointId);
      eventRows.push({ event, row: current, index });
      attach(current, 'events', event, checkpointId);
      current.checkpoint = payload;
      // A manual checkpoint is a side operation.  It must not replace an
      // active turn, especially while that turn is waiting for approval.
      if (parent) current = rows.get(parent);
      else current = activeTurn;
      continue;
    } else if (hasDemoTurns && (kind === 'subagent_started' || kind === 'subagent_waiting_approval' || kind === 'subagent_finished')) {
      const run = asString(payload.run_id) ?? `run:${index}`;
      current = activeTurn ?? ensure(event, 'subagent', payload.status ?? (kind === 'subagent_finished' ? 'success' : 'running'),
        payload.prompt ?? run, eventTime(event), run);
      eventRows.push({ event, row: current, index });
    } else if (publicEvents) {
      // Public Web events may omit a shared run id but still carry the
      // operation id.  Prefer that id so tool events and the terminal
      // agent_end event become one projected operation.
      const run = keyOf(event) ?? asString(event.run_id ?? payload.run_id) ?? `event:${asString(event.seq ?? index)}`;
      current = ensure(event, 'turn', 'running', event.name ?? kind, eventTime(event), run);
      eventRows.push({ event, row: current, index });
    } else if (!current && (hasDemoTurns || publicEvents)) startTurn(event, index, `turn:${index}`, event.name ?? kind);
    else if (!current && !hasDemoTurns && !publicEvents) {
      const legacyId = keyOf(event) ?? `${kind}:${index}`;
      const approval = (snapshot.approvals ?? []).find((item) => asString(item.id) === asString(payload.approval_id ?? payload.id));
      current = approval ? ensure(approval, 'approval', approvalStatus(snapshot, approval), approval.tool_name, approval.created_at, approval.call_id ?? approval.id)
        : ensure(event, 'event', payload.status ?? kind, event.name ?? kind, event.created_at, legacyId);
    }
    if (current) {
      attach(current, 'events', event, keyOf(event) ?? event.run_id ?? event.seq);
      if (kind === 'model_response') {
        for (const call of payload.tool_calls ?? []) {
          const callId = call?.id ?? call?.tool_call_id;
          if (callId != null) aliases.set(asString(callId), current.id);
        }
      }
      // Rank the call alias the same way keyOf did: a legacy subagent event
      // must not steal the parent's bare call id from its own row.
      const callAlias = scopedCallKey(event) ?? (payload.call_id == null ? null : asString(payload.call_id));
      if (callAlias != null) aliases.set(callAlias, current.id);
      if (payload.approval_id != null) aliases.set(asString(payload.approval_id), current.id);
      if (payload.status) current.status = payload.status;
      if (kind === 'agent_end') {
        current.execution_status = event.success == null ? (payload.success == null ? null : (payload.success ? 'success' : 'failed')) : (event.success ? 'success' : 'failed');
        current.status = current.execution_status ?? current.status;
      }
      if (kind === 'turn_completed') { current.status = 'completed'; if (current === activeTurn) activeTurn = null; }
      if (kind === 'turn_failed') { current.status = 'failed'; if (current === activeTurn) activeTurn = null; }
      if (kind === 'approval_required') current.approval_status = 'pending';
      if (kind === 'approval_decided') current.approval_status = payload.decision ?? payload.status;
      if (kind === 'subagent_started' || kind === 'subagent_waiting_approval' || kind === 'subagent_finished') current.subagent_summary = {
        run_id: payload.subagent_run_id ?? payload.run_id,
        status: payload.status ?? (kind === 'subagent_finished' ? 'success' : 'running'),
        summary: payload.summary ?? null, tokens: payload.tokens ?? 0, steps: payload.steps ?? 0,
      };
    }
  }
  const turnFor = (source) => {
    if (!hasDemoTurns && !publicEvents) return null;
    if (publicEvents) {
      const run = keyOf(source);
      return run == null ? null : rows.get(resolve(run));
    }
    return activeTurn;
  };
  for (const call of snapshot.tool_calls ?? []) {
    const row = (resolve(call.id) && rows.get(resolve(call.id)))
      ?? ensure(call, 'tool', executionStatus(call), call.tool_name ?? call.name, call.created_at, call.id);
    attach(row, 'tool_calls', call, call.id); row.execution_status = executionStatus(call) ?? row.execution_status;
  }
  for (const approval of snapshot.approvals ?? []) {
    const status = approvalStatus(snapshot, approval);
    const linked = resolve(approval.call_id);
    const row = (linked && rows.get(linked))
      ?? ensure(approval, 'approval', status, approval.tool_name, approval.created_at, approval.call_id ?? approval.id);
    const value = { ...approval, status }; attach(row, 'approvals', value, approval.id);
    row.approval_status = status; row.approval = value;
    if (status === 'pending' && !row.execution_status && !row.events.some((event) => terminalKinds.has(eventKind(event)))) {
      row.status = 'pending_approval';
    }
  }
  for (const checkpoint of snapshot.checkpoints ?? []) {
    const checkpointId = asString(checkpoint.id ?? checkpoint.checkpoint_id);
    const checkpointEventIndex = sourceEvents.findIndex((event) => eventKind(event) === 'checkpoint_created'
      && asString(eventPayload(event).checkpoint_id ?? eventPayload(event).id) === checkpointId);
    const demoTurn = hasDemoTurns && checkpointEventIndex >= 0
      ? [...eventRows].reverse().find(({ row, index }) => row.kind === 'turn' && index < checkpointEventIndex
        && !eventRows.some(({ event: candidate, index: candidateIndex }) => candidateIndex > index
          && candidateIndex < checkpointEventIndex && terminalKinds.has(eventKind(candidate))))?.row
      : null;
    const row = rows.get(checkpointId)
      ?? (hasDemoTurns ? (checkpointEventIndex >= 0 ? demoTurn : null) : turnFor(checkpoint))
      ?? ensure(checkpoint, 'checkpoint', 'created', checkpoint.description ?? checkpoint.id, checkpoint.created_at, checkpointId);
    attach(row, 'checkpoints', checkpoint, checkpoint.id);
  }
  for (const run of snapshot.subagents ?? []) {
    const task = run.task ?? run; const result = run.result ?? run; const runId = task.id ?? result.run_id ?? run.id;
    const parent = resolve(task.parent_call_id ?? task.parent_operation_id);
    const row = rows.get(resolve(runId)) ?? (parent && rows.get(parent)) ?? turnFor(run)
      ?? ensure(task, 'subagent', result.status ?? 'running', task.prompt, run.created_at, runId);
    attach(row, 'subagents', run, runId); row.subagent = run;
    row.subagent_summary = { run_id: runId, status: result.status ?? 'running', summary: result.summary ?? result.content ?? null, tokens: result.tokens ?? 0, steps: result.steps ?? 0 };
    if (!row.events.some((event) => terminalKinds.has(eventKind(event)))) row.status = result.status ?? row.status;
  }
  return [...rows.values()].map((row) => {
    row.events.sort((a, b) => (timeOf(a.seq ?? payloadOf(a).seq) - timeOf(b.seq ?? payloadOf(b).seq))
      || (eventTime(a) - eventTime(b)));
    const latest = row.events.at(-1);
    if (latest) {
      row.last_event = latest;
      row.detail = eventPayload(latest);
    }
    const progressEvent = [...row.events].reverse().find((event) => {
      const payload = eventPayload(event);
      return payload.progress != null || payload.steps != null || payload.iteration != null;
    });
    if (progressEvent) {
      const payload = eventPayload(progressEvent);
      row.progress = payload.progress ?? payload.steps ?? payload.iteration;
    }
    const terminal = [...row.events].reverse().find((event) => terminalKinds.has(eventKind(event)));
    if (terminal) {
      const kind = eventKind(terminal); const payload = eventPayload(terminal);
      row.execution_status = kind === 'turn_failed' ? 'failed'
        : kind === 'agent_end' ? ((terminal.success === false || payload.success === false) ? 'failed' : 'success')
          : 'completed';
      row.status = row.execution_status;
    } else {
      row.execution_status ??= row.tool_calls.at(-1)?.status ?? null;
    }
    row.approval_status ??= row.approvals.at(-1)?.status ?? null;
    if (row.approval_status === 'pending' && !terminal) row.status = 'pending_approval';
    return row;
  })
    .sort((a, b) => (descending ? b.created_at - a.created_at : a.created_at - b.created_at) || String(a.id).localeCompare(String(b.id)));
}

const rowApprovalIds = (row) => [...new Set([
  ...(row?.approvals ?? []).map((approval) => asString(approval?.id)),
  ...(row?.events ?? []).map((event) => eventApprovalId(event)),
].filter(Boolean))];

export function resolveOperationTarget(operations, target) {
  const object = target != null && typeof target === 'object';
  const operationId = asString(object ? target?.operation_id ?? target?.id : target);
  const approvalId = asString(object ? target?.approval_id : null);
  const turnId = asString(object ? target?.turn_id ?? target?.turn : null);
  const sessionId = asString(object ? target?.session_id ?? target?.session : null);
  if (operationId == null && approvalId == null) return null;
  const scoped = (operations ?? []).filter((row) => sessionId == null || asString(row.session_id) === sessionId)
    .filter((row) => turnId == null || asString(row.turn_id) === turnId);
  let matches = operationId == null ? [] : scoped.filter((row) =>
    row.id === operationId || row.operation_key === operationId);
  // A queue link may carry the approval id instead of the call/run id.  Resolve
  // it through the folded approval metadata so old links still focus the row.
  if (!matches.length) {
    const wanted = [approvalId, operationId].filter(Boolean);
    if (wanted.length) matches = scoped.filter((row) => wanted.some((id) => rowApprovalIds(row).includes(id)));
  }
  return matches.length === 1 ? matches[0] : null;
}
const pendingApprovalStatuses = new Set(['pending', 'pending_approval', 'requested', 'required']);
/**
 * One classification feeds both the generated link and the queue labels.  An
 * operation with a real approval record belongs to the approval queue even
 * after the decision (approved, denied, expired), so replaying its history link
 * never lands on the ordinary operation queue by mistake.
 */
export function operationRoute(operation) {
  if (operationApprovalId(operation) != null) return 'approval';
  if (operation?.status === 'pending_approval'
    || pendingApprovalStatuses.has(String(operation?.approval_status ?? '').toLowerCase())) return 'approval';
  return 'operation';
}
export function operationLink(operation, { page, hash, base = '' } = {}) {
  if (!operation?.session_id || !operation?.id) return null;
  const targetPage = page ?? (operationRoute(operation) === 'approval' ? 'approvals.html' : 'tasks.html');
  const url = new URL(`${base || '/html/'}${targetPage}`, 'http://operation.invalid/');
  url.searchParams.set('session', operation.session_id);
  url.searchParams.set('operation', operation.id);
  const approvalId = operationApprovalId(operation);
  if (approvalId) url.searchParams.set('approval', approvalId);
  if (operation.turn_id) url.searchParams.set('turn', operation.turn_id);
  url.hash = hash ?? (targetPage === 'approvals.html' ? '#review' : '#operation');
  return `${url.pathname}${url.search}${url.hash}`;
}
export const projectOperation = (snapshot, ...args) => projectOperations(snapshot, ...args);