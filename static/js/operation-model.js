// Pure operation read-model projection.  It accepts both demo snapshots and
// the flattened event records returned by the Web API; it never mutates input.

const asString = (value) => value == null ? null : String(value);
const payloadOf = (event) => event?.payload && typeof event.payload === 'object' ? event.payload : {};
const detailOf = (entry) => {
  if (typeof entry?.detail !== 'string') return entry?.detail ?? {};
  try { return JSON.parse(entry.detail); } catch { return {}; }
};
const timeOf = (value) => Number.isFinite(Number(value)) ? Number(value) : 0;

function sessionIdOf(snapshot, source = {}) {
  const session = snapshot?.session ?? source.session_id ?? source.parent_session_id;
  return asString(typeof session === 'object' ? session?.id : session);
}

function keyOf(source) {
  const payload = payloadOf(source);
  return asString(source?.operation_id ?? payload.operation_id ?? source?.call_id ?? payload.call_id
    ?? source?.tool_call_id ?? payload.tool_call_id ?? source?.approval_id ?? payload.approval_id
    ?? source?.run_id ?? payload.run_id
    ?? source?.checkpoint_id ?? payload.checkpoint_id ?? source?.id ?? payload.id);
}

function approvalStatus(snapshot, approval) {
  if (approval?.status) return String(approval.status);
  if (approval?.decision) return String(approval.decision);
  const id = asString(approval?.id);
  for (const entry of snapshot?.audit ?? []) {
    const detail = detailOf(entry);
    if (detail.approval_id === id && entry.action === 'approval_expired') return 'expired';
  }
  for (const event of snapshot?.events ?? []) {
    const payload = payloadOf(event);
    if (['approval_cancelled', 'approval_canceled'].includes(event?.type)
      && asString(payload.approval_id ?? payload.id) === id) return 'cancelled';
  }
  return 'pending';
}

const executionStatus = (call) => call?.status ?? call?.execution_status ?? null;

/** Convert one snapshot into stable operation rows, newest first by default. */
export function projectOperations(snapshot = {}, { descending = true } = {}) {
  snapshot ??= {};
  const rows = new Map();
  const aliases = new Map();
  const session_id = sessionIdOf(snapshot);
  const resolve = (value) => {
    const key = asString(value);
    return key == null ? null : aliases.get(key) ?? key;
  };
  const ensure = (source, kind, status, label, createdAt, operationId = keyOf(source)) => {
    const raw = asString(operationId) ?? `${kind}:${timeOf(createdAt)}:${rows.size}`;
    const id = resolve(raw) ?? raw;
    let row = rows.get(id);
    if (!row) {
      row = { id, operation_key: id, session_id, kind, label: label ?? id,
        status: status ?? 'unknown', approval_status: null, execution_status: null,
        created_at: timeOf(createdAt), detail: source ?? null, events: [], approvals: [],
        tool_calls: [], checkpoints: [], subagents: [], subagent_summary: null,
        progress: null, last_event: null };
      rows.set(id, row);
    }
    if (operationId != null) aliases.set(asString(operationId), id);
    if (createdAt != null) row.created_at = Math.min(row.created_at, timeOf(createdAt));
    return row;
  };
  const attach = (row, collection, value, alias) => {
    row[collection].push(value);
    if (alias != null) aliases.set(asString(alias), row.id);
    row.created_at = Math.min(row.created_at, timeOf(value?.created_at));
  };

  for (const call of snapshot.tool_calls ?? []) {
    const row = ensure(call, 'tool', executionStatus(call), call.tool_name ?? call.name, call.created_at, call.id);
    attach(row, 'tool_calls', call, call.id);
    row.label = call.tool_name ?? call.name ?? row.label;
    row.execution_status = executionStatus(call);
    row.status = row.execution_status ?? row.status;
    row.detail = call;
  }
  for (const approval of snapshot.approvals ?? []) {
    const status = approvalStatus(snapshot, approval);
    const row = ensure(approval, 'approval', status, approval.tool_name, approval.created_at,
      resolve(approval.call_id) ?? approval.call_id ?? approval.id);
    const value = { ...approval, status };
    attach(row, 'approvals', value, approval.id);
    if (approval.call_id != null) aliases.set(asString(approval.call_id), row.id);
    row.approval_status = status;
    row.approval = value;
    row.status = status;
  }
  for (const checkpoint of snapshot.checkpoints ?? []) {
    const row = ensure(checkpoint, 'checkpoint', 'created', checkpoint.description ?? checkpoint.id,
      checkpoint.created_at, checkpoint.id);
    attach(row, 'checkpoints', checkpoint, checkpoint.id);
  }
  for (const run of snapshot.subagents ?? []) {
    const task = run.task ?? run;
    const runId = task.id ?? run.result?.run_id ?? run.id;
    const parent = resolve(task.parent_call_id ?? task.parent_operation_id);
    const result = run.result ?? run;
    const row = ensure(task, parent ? 'tool' : 'subagent', result.status ?? 'running', task.prompt,
      run.created_at ?? task.created_at, parent ?? runId);
    attach(row, 'subagents', run, runId);
    row.subagent = run;
    row.subagent_summary = { run_id: runId, status: result.status ?? 'running',
      summary: result.summary ?? result.content ?? null, tokens: result.tokens ?? 0, steps: result.steps ?? 0 };
    if (!parent) row.label = task.prompt ?? row.label;
    row.status = result.status ?? row.status;
  }
  for (const event of snapshot.events ?? []) {
    const payload = payloadOf(event);
    const row = ensure(event, 'event', payload.status ?? event.type, event.type, event.created_at,
      resolve(keyOf(event)) ?? keyOf(event));
    attach(row, 'events', event, keyOf(event));
    row.last_event = event;
    row.detail = payload;
    row.progress = payload.progress ?? payload.steps ?? payload.iteration ?? row.progress;
    if (event.type === 'approval_required') row.approval_status = 'pending';
    if (event.type === 'approval_decided') row.approval_status = payload.decision ?? payload.status;
    if (payload.status) row.status = payload.status;
    if (event.type === 'subagent_started' || event.type === 'subagent_finished') row.subagent_summary = {
      run_id: payload.run_id, status: payload.status ?? (event.type === 'subagent_started' ? 'running' : 'success'),
      summary: payload.summary ?? null, tokens: payload.tokens ?? 0, steps: payload.steps ?? 0,
    };
  }
  const result = [...rows.values()].map((row) => {
    row.approval_status ??= row.approvals.at(-1)?.status ?? null;
    row.execution_status ??= row.tool_calls.at(-1)?.status ?? null;
    return row;
  });
  return result.sort((a, b) => (descending ? b.created_at - a.created_at : a.created_at - b.created_at)
    || String(a.id).localeCompare(String(b.id)));
}

/** Resolve only an exact operation id/key; partial labels never match. */
export function resolveOperationTarget(operations, target) {
  const id = asString(typeof target === 'object' ? target?.operation_id ?? target?.id : target);
  if (id == null) return null;
  return (operations ?? []).find((row) => row.id === id || row.operation_key === id) ?? null;
}

export function operationLink(operation, { page = 'approvals.html', hash = '#review' } = {}) {
  if (!operation?.session_id || !operation?.id) return null;
  const url = new URL(page, 'http://operation.invalid/');
  url.searchParams.set('session', operation.session_id);
  url.searchParams.set('operation', operation.id);
  url.hash = hash;
  return `${url.pathname}${url.search}${url.hash}`;
}

export const projectOperation = (snapshot, ...args) => projectOperations(snapshot, ...args);