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
function keyOf(source) {
  const payload = payloadOf(source);
  return asString(source?.operation_id ?? payload.operation_id ?? source?.call_id ?? payload.call_id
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
    } else if (hasDemoTurns && (kind === 'subagent_started' || kind === 'subagent_finished')) {
      const run = asString(payload.run_id) ?? `run:${index}`;
      current = activeTurn ?? ensure(event, 'subagent', payload.status ?? (kind === 'subagent_started' ? 'running' : 'success'),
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
      if (payload.call_id != null) aliases.set(asString(payload.call_id), current.id);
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
      if (kind === 'subagent_started' || kind === 'subagent_finished') current.subagent_summary = {
        run_id: payload.run_id, status: payload.status ?? (kind === 'subagent_started' ? 'running' : 'success'),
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

export function resolveOperationTarget(operations, target) {
  const operationId = asString(typeof target === 'object' ? target?.operation_id ?? target?.id : target);
  const sessionId = asString(typeof target === 'object' ? target?.session_id ?? target?.session : null);
  if (operationId == null) return null;
  const matches = (operations ?? []).filter((row) => (row.id === operationId || row.operation_key === operationId) && (sessionId == null || asString(row.session_id) === sessionId));
  return matches.length === 1 ? matches[0] : null;
}
const pendingApproval = (operation) => ['pending', 'pending_approval', 'requested', 'required'].includes(String(operation?.approval_status ?? '').toLowerCase());
export function operationLink(operation, { page, hash, base = '' } = {}) {
  if (!operation?.session_id || !operation?.id) return null;
  const targetPage = page ?? (pendingApproval(operation) ? 'approvals.html' : 'tasks.html');
  const url = new URL(`${base || '/html/'}${targetPage}`, 'http://operation.invalid/');
  url.searchParams.set('session', operation.session_id); url.searchParams.set('operation', operation.id); url.hash = hash ?? (pendingApproval(operation) || targetPage === 'approvals.html' ? '#review' : '#operation');
  return `${url.pathname}${url.search}${url.hash}`;
}
export const projectOperation = (snapshot, ...args) => projectOperations(snapshot, ...args);