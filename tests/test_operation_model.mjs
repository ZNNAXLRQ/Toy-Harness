import assert from 'node:assert/strict';
import test from 'node:test';
import { operationApprovalId, operationLink, operationRoute, projectArchivedOperations,
  projectHistoryOperations, projectOperations, projectTurnOperations, resolveOperationTarget, turnKey } from '../static/js/operation-model.js';
import { createWebFixtureService } from '../static/js/web-fixtures.js';

async function sessionByTitle(service, title) {
  const row = (await service.listSessions()).find((session) => session.title === title);
  assert.ok(row, `missing demo session: ${title}`);
  return row.id;
}

async function waitingApprovalSession(service) {
  const row = (await service.listSessions()).find(({ status }) => status === 'waiting_approval');
  assert.ok(row, 'missing waiting-approval demo session');
  return row.id;
}

test('folds calls, approvals, events and child-agent summaries by stable operation key', () => {
  const snapshot = { session: { id: 's-1' }, tool_calls: [{ id: 'call-1', tool_name: 'write', status: 'dispatched', created_at: 10 }],
    approvals: [{ id: 'approval-1', call_id: 'call-1', tool_name: 'write', created_at: 11 }],
    events: [{ type: 'tool_progress', operation_id: 'call-1', payload: { progress: 2 }, created_at: 12 }],
    subagents: [{ task: { id: 'run-1', parent_call_id: 'call-1', prompt: 'inspect' }, result: { run_id: 'run-1', status: 'success', summary: 'done', steps: 3 }, created_at: 13 }] };
  const [row] = projectOperations(snapshot);
  assert.equal(row.id, 'call-1');
  assert.equal(row.approval_status, 'pending');
  assert.equal(row.execution_status, 'dispatched');
  assert.equal(row.progress, 2);
  assert.equal(row.subagent_summary.summary, 'done');
  assert.equal(row.events.length, 1);
});


test('preserves expired/cancelled approval states and sorts newest first', () => {
  const snapshot = { session: 's', audit: [{ action: 'approval_expired', detail: { approval_id: 'a' } }],
    events: [{ type: 'approval_cancelled', payload: { approval_id: 'b' }, created_at: 4 }],
    approvals: [{ id: 'a', call_id: 'ca', created_at: 1 }, { id: 'b', call_id: 'cb', created_at: 3 }] };
  const rows = projectOperations(snapshot);
  assert.deepEqual(rows.map((r) => r.approval_status), ['cancelled', 'expired']);
  assert.deepEqual(rows.map((r) => r.created_at), [3, 1]);
});

test('link target requires exact id and generated link carries session and operation', () => {
  const operations = projectOperations({ session: { id: 's' }, events: [{ type: 'x', operation_id: 'op-1', created_at: 2 }] });
  assert.equal(resolveOperationTarget(operations, 'op'), null);
  const target = resolveOperationTarget(operations, 'op-1');
  assert.equal(target.id, 'op-1');
  assert.equal(operationLink(target), '/html/tasks.html?session=s&operation=op-1#operation');
  assert.equal(operationLink({ ...target, approval_status: 'pending' }), '/html/approvals.html?session=s&operation=op-1#review');
  assert.equal(operationLink({ ...target, approval_status: 'expired' }), '/html/tasks.html?session=s&operation=op-1#operation');
});

test('routes approval-backed history links to the approval queue with the real approval id', () => {
  const ordinary = { id: 'op-1', session_id: 's', turn_id: 't' };
  assert.equal(operationRoute(ordinary), 'operation');
  assert.equal(operationLink(ordinary), '/html/tasks.html?session=s&operation=op-1&turn=t#operation');
  const pending = { ...ordinary, status: 'pending_approval', approval_status: 'pending' };
  assert.equal(operationRoute(pending), 'approval');
  assert.equal(operationLink(pending), '/html/approvals.html?session=s&operation=op-1&turn=t#review');
  const approved = { ...ordinary, status: 'success', approval_status: 'approved', approvals: [{ id: 'approval-real' }] };
  assert.equal(operationRoute(approved), 'approval');
  assert.equal(operationLink(approved),
    '/html/approvals.html?session=s&operation=op-1&approval=approval-real&turn=t#review');
  const denied = { ...ordinary, id: 'op-2', status: 'failed', approval_status: 'denied',
    events: [{ kind: 'approval_required', call_id: 'op-2', approval_id: 'approval-denied' }] };
  assert.equal(operationRoute(denied), 'approval');
  assert.equal(operationLink(denied),
    '/html/approvals.html?session=s&operation=op-2&approval=approval-denied&turn=t#review');
  // Even an expired decision keeps pointing at the approval queue, which owns
  // the "record is gone" notice instead of the ordinary operation queue.
  const expired = { ...ordinary, id: 'op-3', approval_status: 'expired', approvals: [{ id: 'approval-old' }] };
  assert.equal(operationRoute(expired), 'approval');
  assert.equal(operationLink(expired),
    '/html/approvals.html?session=s&operation=op-3&approval=approval-old&turn=t#review');
  // Explicit links keep their own destination and anchor.
  assert.equal(operationLink(approved, { page: 'tasks.html', hash: '#operation' }),
    '/html/tasks.html?session=s&operation=op-1&approval=approval-real&turn=t#operation');
});

test('groups public events by run_id in order, including interleaved and later-only runs', () => {
  const snapshot = { session: 's', events: [
    { run_id: 'A', kind: 'user_query', seq: 1, timestamp: 1 },
    { run_id: 'B', kind: 'user_query', seq: 2, timestamp: 2 },
    { run_id: 'B', kind: 'agent_end', seq: 3, timestamp: 3, success: true },
    { run_id: 'A', kind: 'agent_end', seq: 4, timestamp: 4, success: false },
  ] };
  const rows = projectOperations(snapshot, { descending: false });
  assert.deepEqual(rows.map(({ id }) => id), ['A', 'B']);
  assert.deepEqual(rows.map((row) => row.events.map(({ run_id }) => run_id)), [['A', 'A'], ['B', 'B']]);
  assert.equal(rows[0].execution_status, 'failed');
  assert.equal(rows[1].execution_status, 'success');
  const onlyB = projectOperations({ session: 's', events: [{ run_id: 'B', kind: 'agent_end', seq: 9, timestamp: 9, success: true }] });
  assert.equal(onlyB[0].id, 'B');
});

test('keeps a post-completion manual checkpoint independent from demo turns', () => {
  const snapshot = { session: 's', messages: [{ role: 'user', seq: 1, created_at: 1 }, { role: 'assistant', seq: 2, created_at: 2 }],
    events: [
      { type: 'user_message', seq: 1, created_at: 1, payload: { content: 'one' } },
      { type: 'turn_completed', seq: 2, created_at: 2 },
      { type: 'checkpoint_created', seq: 3, created_at: 3, payload: { checkpoint_id: 'cp-1' } },
    ], checkpoints: [{ id: 'cp-1', description: 'independent', seq: 2, created_at: 3 }] };
  const rows = projectOperations(snapshot, { descending: false });
  assert.equal(rows.length, 2);
  assert.equal(rows.find((row) => row.id === 'cp-1').checkpoints.length, 1);
});

test('accepts malformed or empty snapshots without mutating them', () => {
  const snapshot = { session: { id: 's' }, events: [{ type: 'x', payload: null }] };
  const before = structuredClone(snapshot);
  assert.deepEqual(projectOperations(snapshot).length, 1);
  assert.deepEqual(snapshot, before);
  assert.deepEqual(projectOperations(null), []);
});

test('keeps completed demo turns, independent checkpoints, and orphan subagents separate', async () => {
  const service = createWebFixtureService();
  const snapshot = await service.getSession(await sessionByTitle(service, '工作区巡检'));
  const rows = projectOperations(snapshot, { descending: false });
  const turn = rows.find((row) => row.kind === 'turn' && row.status === 'completed');
  const checkpoint = rows.find((row) => row.kind === 'checkpoint');
  const subagent = rows.find((row) => row.kind === 'subagent');
  assert.equal(turn.status, 'completed');
  assert.equal(turn.checkpoints.length, 1);
  assert.equal(turn.subagents.length, 0);
  assert.equal(checkpoint, undefined);
  assert.equal(subagent.subagents.length, 1);
  assert.equal(subagent.subagent_summary.status, 'success');
  assert.equal(subagent.subagent_summary.summary, snapshot.subagents[0].result.summary);
  assert.equal(turn.checkpoints[0].id, snapshot.checkpoints[0].id);
});

test('keeps approval metadata separate from completed execution and honors terminal event order', async () => {
  const service = createWebFixtureService();
  const id = await waitingApprovalSession(service);
  const initial = await service.getSession(id);
  const approval = initial.approvals.find(({ decision }) => decision == null);
  await service.decide(id, approval.id, 'approved');
  await service.resume(id, approval.id);
  const resumed = projectOperations(await service.getSession(id)).find((row) => row.kind === 'turn');
  assert.equal(resumed.approval_status, 'approved');
  assert.equal(resumed.execution_status, 'completed');
  assert.equal(resumed.status, 'completed');

  const row = projectOperations({ session: 's', events: [
    { run_id: 'r', kind: 'agent_end', success: false, payload: { progress: 5 }, seq: 3, timestamp: 3 },
    { run_id: 'r', kind: 'tool_end', payload: { status: 'success', progress: 2 }, seq: 2, timestamp: 2 },
  ] })[0];
  assert.equal(row.status, 'failed');
  assert.equal(row.execution_status, 'failed');
  assert.equal(row.created_at, 2);
  assert.deepEqual(row.events.map(({ seq }) => seq), [2, 3]);
  assert.equal(row.last_event.kind, 'agent_end');
  assert.equal(row.detail.kind, 'agent_end');
  assert.equal(row.progress, 5);
});

test('keeps calls and approvals in their own completed demo turns across a second round', async () => {
  const service = createWebFixtureService();
  const id = await waitingApprovalSession(service);
  const initial = await service.getSession(id);
  const firstApproval = initial.approvals.find(({ decision }) => decision == null);
  await service.decide(id, firstApproval.id, 'approved');
  await service.resume(id, firstApproval.id);
  await service.send(id, 'another goal', { demoWrite: true });

  const rows = projectOperations(await service.getSession(id), { descending: false });
  const [first, second] = rows.filter((row) => row.kind === 'turn' && row.tool_calls.length === 1);
  assert.equal(first.tool_calls.length, 1);
  assert.equal(first.approvals.length, 1);
  assert.equal(second.tool_calls.length, 1);
  assert.equal(second.approvals.length, 1);
  assert.notEqual(first.tool_calls[0].id, second.tool_calls[0].id);
  assert.equal(first.approval_status, 'approved');
  assert.equal(second.approval_status, 'pending');
});

test('projects completed-demo rollbacks as independently targetable operations', async () => {
  const service = createWebFixtureService();
  const id = await waitingApprovalSession(service);
  const initial = await service.getSession(id);
  const approval = initial.approvals.find(({ decision }) => decision == null);
  await service.decide(id, approval.id, 'approved');
  await service.resume(id, approval.id);
  const afterResume = await service.getSession(id);
  const checkpointId = afterResume.checkpoints.find(({ description }) => description === '更新便笺前').id;
  const callId = afterResume.tool_calls.find(({ status }) => status === 'completed').id;
  await service.rollback(id, checkpointId);
  await service.rollback(id, checkpointId);

  const rows = projectOperations(await service.getSession(id), { descending: false });
  const turn = rows.find((row) => row.kind === 'turn' && row.status === 'completed');
  const rollbacks = rows.filter((row) => row.kind === 'rollback');
  assert.equal(turn.last_event.type, 'turn_completed');
  assert.equal(rollbacks.length, 2);
  assert.notEqual(rollbacks[0].id, rollbacks[1].id);
  assert.deepEqual(rollbacks[0].detail.checkpoint.id, checkpointId);
  assert.deepEqual(rollbacks[0].detail.reverted, [callId]);
  assert.deepEqual(rollbacks[0].detail.failed, []);
  for (const rollback of rollbacks) {
    assert.equal(rollback.session_id, id);
    assert.equal(resolveOperationTarget(rows, { session_id: id, operation_id: rollback.id }), rollback);
  }
});

test('keeps checkpoints and repeated rollbacks independently targetable in a blank session', async () => {
  const service = createWebFixtureService();
  const session = await service.createSession('blank');
  const checkpoint = await service.createCheckpoint(session.id, 'blank checkpoint');
  await service.rollback(session.id, checkpoint.id);
  await service.rollback(session.id, checkpoint.id);

  const rows = projectOperations(await service.getSession(session.id), { descending: false });
  const checkpointRow = rows.find((row) => row.kind === 'checkpoint');
  const rollbacks = rows.filter((row) => row.kind === 'rollback');
  assert.ok(checkpointRow);
  assert.equal(checkpointRow.last_event.type, 'checkpoint_created');
  assert.equal(rollbacks.length, 2);
  assert.notEqual(rollbacks[0].id, rollbacks[1].id);
  assert.ok(rollbacks.every((row) => row.session_id === session.id));
  assert.ok(rollbacks.every((row) => resolveOperationTarget(rows, {
    session_id: session.id, operation_id: row.id,
  }) === row));
});

test('does not let a checkpoint steal a waiting approval turn', async () => {
  const service = createWebFixtureService();
  const id = await waitingApprovalSession(service);
  const initial = await service.getSession(id);
  const approval = initial.approvals.find(({ decision }) => decision == null);
  const checkpoint = await service.createCheckpoint(id, 'while waiting');
  await service.decide(id, approval.id, 'approved');
  await service.resume(id, approval.id);

  const rows = projectOperations(await service.getSession(id), { descending: false });
  const turn = rows.find((row) => row.kind === 'turn' && row.approval_status === 'approved');
  const checkpointRow = rows.find((row) => row.kind === 'checkpoint' && row.id === initial.checkpoints[0].id);
  assert.equal(turn.approval_status, 'approved');
  assert.equal(turn.status, 'completed');
  assert.equal(turn.last_event.type, 'turn_completed');
  assert.equal(checkpointRow.kind, 'checkpoint');
  assert.deepEqual(checkpointRow.events.map(({ type }) => type), ['checkpoint_created']);
  assert.equal(turn.checkpoints.filter(({ id }) => id === checkpoint.id).length, 1);
});

const persistedTurn = (overrides = {}) => ({
  id: 't-1', run_id: 'run-1', prompt: 'write a file', response: 'done', status: 'completed', created_at: 10,
  events: [
    { run_id: 'run-1', seq: 1, kind: 'user_query', timestamp: 1 },
    { run_id: 'run-1', seq: 2, kind: 'tool_start', call_id: 'call-1', name: 'write_file', timestamp: 2 },
    { run_id: 'run-1', seq: 3, kind: 'approval_required', call_id: 'call-1', approval_id: 'approval-1', tool_name: 'write_file', timestamp: 3 },
    { run_id: 'run-1', seq: 4, kind: 'approval_decided', call_id: 'call-1', approval_id: 'approval-1', decision: 'approved', timestamp: 4 },
    { run_id: 'run-1', seq: 5, kind: 'tool_end', call_id: 'call-1', status: 'success', timestamp: 5 },
    { run_id: 'run-1', seq: 6, kind: 'agent_end', success: true, timestamp: 6 },
  ],
  ...overrides,
});

test('projects a persisted turn once and keeps session, turn and call targeting stable', () => {
  const session = { id: 's-1', title: 'first session', turns: [persistedTurn()] };
  const rows = projectTurnOperations(session, session.turns[0]);
  const call = rows.find(({ id }) => id === 'call-1');
  assert.ok(call);
  assert.equal(call.session_id, 's-1');
  assert.equal(call.turn_id, 't-1');
  assert.equal(call.approval_status, 'approved');
  assert.equal(operationApprovalId(call), 'approval-1');
  // The approval is folded into its call row instead of being repeated.
  assert.equal(rows.filter(({ kind }) => kind === 'approval').length, 0);
  // A decided approval still belongs to the approval queue: its history link
  // must focus the same approval instead of falling back to the task queue.
  assert.equal(operationLink(call), '/html/approvals.html?session=s-1&operation=call-1&approval=approval-1&turn=t-1#review');
  assert.equal(operationLink({ ...call, approval_status: 'pending', events: [{ kind: 'approval_required', approval_id: 'approval-1' }] }),
    '/html/approvals.html?session=s-1&operation=call-1&approval=approval-1&turn=t-1#review');
  assert.equal(resolveOperationTarget(rows, { session_id: 's-1', operation_id: 'call-1' }), call);
  assert.equal(resolveOperationTarget(rows, { session_id: 's-1', approval_id: 'approval-1' }), call);
  assert.equal(resolveOperationTarget(rows, { session_id: 's-2', operation_id: 'call-1' }), null);
  // One classification keeps the two queues disjoint: a call with a real
  // approval id is approval-only, so the ordinary queue filter drops it and a
  // plain call is the only row left there.
  assert.equal(operationRoute(call), 'approval');
  const plainTurn = { id: 't-2', prompt: 'read only', status: 'completed', created_at: 20, events: [
    { run_id: 'run-2', seq: 1, kind: 'tool_start', call_id: 'call-2', name: 'list_files', timestamp: 21 },
    { run_id: 'run-2', seq: 2, kind: 'tool_end', call_id: 'call-2', status: 'success', timestamp: 22 },
  ] };
  const plain = projectTurnOperations({ id: 's-1', turns: [plainTurn] }, plainTurn)
    .find(({ id }) => id === 'call-2');
  assert.equal(operationRoute(plain), 'operation');
  assert.deepEqual([call, plain].filter((row) => operationRoute(row) === 'operation').map(({ id }) => id), ['call-2']);
});

test('legacy browser turns keep deterministic ids and accept missing run ids', () => {
  const legacy = { id: 'legacy', turns: [
    { created_at: 5, response: '等待审批', events: [
      { seq: 1, kind: 'user_query' },
      { seq: 2, kind: 'approval_required', call_id: 'call-x', approval_id: 'approval-x', tool_name: 'write_file' },
    ], approvals: [{ id: 'approval-x', call_id: 'call-x', tool_name: 'write_file' }] },
    { created_at: 8, response: 'Agent 未能完成本轮。', events: [{ seq: 1, kind: 'agent_end', success: false }] },
  ] };
  assert.equal(turnKey(legacy.turns[0], 0), 'turn-5-0');
  const rows = projectHistoryOperations([legacy]);
  const call = rows.find(({ id }) => id === 'call-x');
  assert.ok(call);
  assert.equal(call.turn_id, 'turn-5-0');
  assert.equal(call.approval_status, 'pending');
  assert.equal(rows.filter(({ kind }) => kind === 'approval').length, 0);
  const failed = rows.find((row) => row.turn_id === 'turn-8-1');
  assert.equal(failed.execution_status, 'failed');
  assert.equal(resolveOperationTarget(rows, { session_id: 'legacy', approval_id: 'approval-x' }), call);
  // Legacy rows without ids still archive under the same deterministic turn key.
  assert.equal(projectArchivedOperations(legacy).some((row) => row.id === 'call-x' && row.turn_id === 'turn-5-0'), true);
});

test('history projection dedupes identical operations and requires a session for ambiguous ids', () => {
  const first = { id: 's-1', title: 'first', turns: [persistedTurn()] };
  const second = { id: 's-2', title: 'second', turns: [persistedTurn({ id: 't-2' })] };
  const rows = projectHistoryOperations([first, second]);
  assert.equal(rows.filter(({ id }) => id === 'call-1').length, 2);
  assert.equal(resolveOperationTarget(rows, { operation_id: 'call-1' }), null);
  assert.equal(resolveOperationTarget(rows, { session_id: 's-2', operation_id: 'call-1' }).turn_id, 't-2');
  const duplicated = projectHistoryOperations([{ id: 's-1', turns: [persistedTurn(), persistedTurn()] }]);
  assert.equal(duplicated.filter(({ id }) => id === 'call-1').length, 1);
  assert.equal(duplicated.find(({ id }) => id === 'call-1').turn_id, 't-1');
});

const historyTurn = (id, run, call, createdAt) => ({
  id, run_id: run, prompt: `${id} prompt`, status: 'completed', created_at: createdAt,
  events: [
    { run_id: run, seq: 1, kind: 'user_query', timestamp: createdAt },
    { run_id: run, seq: 2, kind: 'tool_start', call_id: call, name: 'read_file', timestamp: createdAt + 1 },
    { run_id: run, seq: 3, kind: 'tool_end', call_id: call, status: 'success', timestamp: createdAt + 2 },
    { run_id: run, seq: 4, kind: 'agent_end', success: true, timestamp: createdAt + 3 },
  ],
});

test('keeps a reused call id from different turns separate and targetable per turn', () => {
  const session = { id: 's-1', title: 'one session', turns: [
    historyTurn('one', 'run-one', 'reused', 10),
    historyTurn('two', 'run-two', 'reused', 20),
  ] };
  const rows = projectHistoryOperations([session]).filter(({ id }) => id === 'reused');
  assert.deepEqual(rows.map(({ turn_id }) => turn_id).sort(), ['one', 'two']);
  assert.deepEqual(rows.map(({ session_id }) => session_id), ['s-1', 's-1']);
  // Each round keeps its own deep link instead of one row overwriting the other.
  assert.deepEqual(rows.map((row) => operationLink(row)).sort(), [
    '/html/tasks.html?session=s-1&operation=reused&turn=one#operation',
    '/html/tasks.html?session=s-1&operation=reused&turn=two#operation',
  ]);
  assert.equal(resolveOperationTarget(rows, { session_id: 's-1', turn_id: 'one', operation_id: 'reused' }).turn_id, 'one');
  assert.equal(resolveOperationTarget(rows, { session_id: 's-1', turn_id: 'two', operation_id: 'reused' }).turn_id, 'two');
  // Without the turn the reused id is ambiguous: an old link must not pick a
  // round at random.
  assert.equal(resolveOperationTarget(rows, { session_id: 's-1', operation_id: 'reused' }), null);
  // The chat history area only offers the archived first round.
  const archived = projectArchivedOperations(session).filter(({ id }) => id === 'reused');
  assert.deepEqual(archived.map(({ turn_id }) => turn_id), ['one']);
  assert.deepEqual(projectArchivedOperations({ id: 's-1', turns: [session.turns[1]] }), []);
  assert.deepEqual(projectArchivedOperations({ id: 's-1' }), []);
});

const subagentApprovalTurn = (callId) => ({
  id: 'turn-subagent', run_id: 'parent', prompt: 'delegate a write', status: 'waiting_approval', created_at: 10,
  events: [
    { run_id: 'parent', seq: 1, kind: 'tool_start', call_id: 'call-1', name: 'read_file', timestamp: 11 },
    { run_id: 'parent', seq: 2, kind: 'tool_end', call_id: 'call-1', status: 'success', timestamp: 12 },
    { run_id: 'parent', seq: 3, kind: 'subagent_waiting_approval', subagent_run_id: 'child',
      call_id: callId, name: 'write_file', approval_id: 'approval-child',
      approval_status: 'pending', status: 'waiting_approval', timestamp: 13 },
  ],
});

test('keeps a subagent write approval off the parent call row when both reuse a call id', () => {
  // The same parent run holds an ordinary read and a child write whose tool
  // call id is identical.  A legacy snapshot only has the bare call id on the
  // child event; a live event now carries the run-scoped id.
  for (const [label, callId] of [['legacy snapshot', 'call-1'], ['scoped event', 'child:call-1']]) {
    const rows = projectTurnOperations({ id: 's', title: 's title' }, subagentApprovalTurn(callId));
    assert.equal(rows.length, 2, label);
    const parent = rows.find(({ id }) => id === 'call-1');
    const child = rows.find(({ id }) => id === 'child:call-1');
    assert.ok(parent && child, `${label}: missing split rows`);
    assert.deepEqual(parent.events.map(({ kind }) => kind), ['tool_start', 'tool_end'], label);
    assert.equal(operationApprovalId(parent), null, label);
    assert.equal(operationRoute(parent), 'operation', label);
    assert.equal(operationLink(parent),
      '/html/tasks.html?session=s&operation=call-1&turn=turn-subagent#operation', label);
    // The child write owns its approval and links to the real approval id.
    assert.deepEqual(child.events.map(({ kind }) => kind), ['subagent_waiting_approval'], label);
    assert.equal(operationApprovalId(child), 'approval-child', label);
    assert.equal(operationRoute(child), 'approval', label);
    assert.equal(operationLink(child),
      '/html/approvals.html?session=s&operation=child%3Acall-1&approval=approval-child&turn=turn-subagent#review', label);
    assert.equal(resolveOperationTarget(rows, { session_id: 's', operation_id: 'call-1' }), parent, label);
    assert.equal(resolveOperationTarget(rows, { session_id: 's', approval_id: 'approval-child' }), child, label);
  }
  // Refreshing the persisted history rebuilds the same two rows from the old
  // snapshot instead of folding the child approval into the parent read.
  const refreshed = projectHistoryOperations([{ id: 's', turns: [subagentApprovalTurn('call-1')] }]);
  assert.deepEqual(refreshed.map(({ id }) => id).sort(), ['call-1', 'child:call-1']);
  assert.equal(refreshed.find(({ id }) => id === 'child:call-1').turn_id, 'turn-subagent');
});
