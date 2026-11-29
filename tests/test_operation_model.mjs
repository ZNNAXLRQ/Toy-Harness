import assert from 'node:assert/strict';
import test from 'node:test';
import { operationLink, projectOperations, resolveOperationTarget } from '../static/js/operation-model.js';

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
  assert.equal(operationLink(target), '/approvals.html?session=s&operation=op-1#review');
});

test('accepts malformed or empty snapshots without mutating them', () => {
  const snapshot = { session: { id: 's' }, events: [{ type: 'x', payload: null }] };
  const before = structuredClone(snapshot);
  assert.deepEqual(projectOperations(snapshot).length, 1);
  assert.deepEqual(snapshot, before);
  assert.deepEqual(projectOperations(null), []);
});