import assert from 'node:assert/strict';
import test from 'node:test';
import { createWebService } from '../../static/js/web-service.js';
import { consumeRunStream } from '../../static/js/run-stream.js';

test('Web adapter submits only the current prompt and retains events on a failed run', async () => {
  const events = [{ seq: 1, run_id: 'run-1', kind: 'tool_end' }];
  const service = createWebService(async (path, options) => {
    assert.equal(path, '/api/runs');
    assert.equal(options.mode, 'same-origin');
    assert.equal(options.redirect, 'error');
    assert.equal(options.method, 'POST');
    assert.equal(options.headers['Content-Type'], 'application/json');
    assert.deepEqual(JSON.parse(options.body), { prompt: 'Current prompt' });
    return Response.json({ result: { run_id: 'run-1', success: false, response: '', error: 'tool_denied' }, events },
      { status: 403 });
  });
  const run = await service.run('Current prompt');
  assert.equal(run.result.success, false);
  assert.deepEqual(run.events, events);
  assert.match(run.error, /HTTP 403/);
});

test('Web adapter sends an explicit request-scoped tool selection for streams', async () => {
  const service = createWebService(async (path, options) => {
    assert.equal(path, '/api/runs/stream');
    assert.deepEqual(JSON.parse(options.body), { prompt: 'tools', tools: [] });
    return new Response([
      'data: {"type":"event","event":{"run_id":"run-1","seq":1,"kind":"directory_query_start"}}\n\n',
      'data: {"type":"result","result":{"run_id":"run-1","success":true,"response":"done"},"events":[]}\n\n',
    ].join(''));
  });
  await service.runStream('tools', {}, []);
});

test('Web adapter rejects unavailable, unknown and invalid API responses without demo fallback', async () => {
  const disconnected = createWebService(async () => { throw new Error('private network details'); });
  await assert.rejects(disconnected.getRuntime(), /无法连接同源 Web 服务/);
  const unavailable = createWebService(async () => Response.json({ error: 'provider_unavailable' }, { status: 503 }));
  await assert.rejects(unavailable.run('hello'), /模型未能初始化.*HTTP 503/);
  const incompatible = createWebService(async () => Response.json({ provider_mode: 'offline', capabilities: {} }));
  await assert.rejects(incompatible.getRuntime(), /不支持/);
  const invalid = createWebService(async () => new Response('<html>'));
  await assert.rejects(invalid.listTools(), /无效的数据/);
});

test('stream consumer requires a terminal frame and releases the reader', async () => {
  const events = [];
  await assert.rejects(
    consumeRunStream(new Response('data: {"type":"event","event":{"run_id":"run-1","seq":1,"kind":"tool_start"}}\n\n'), {
      onEvent: (event) => events.push(event),
    }), /增量连接中断；本轮未自动重试/);
  assert.deepEqual(events, [{ run_id: 'run-1', seq: 1, kind: 'tool_start' }]);

  let result;
  await consumeRunStream(new Response('data: {"type":"event","event":{"run_id":"run-1","seq":1,"kind":"tool_start"}}\n\ndata: {"type":"result","result":{"run_id":"run-1","success":true,"response":"done"},"events":[]}\n\n'), {
    onResult: (value) => { result = value; },
  });
  assert.equal(result.response, 'done');
});

test('stream consumer rejects invalid terminal frames after retaining valid events', async () => {
  const events = [];
  let result;
  await assert.rejects(
    consumeRunStream(new Response('data: {"type":"event","event":{"run_id":"run-1","seq":1,"kind":"tool_start"}}\n\ndata: {"type":"result","result":{"success":true,"response":"invalid"},"events":[]}\n\n'), {
      onEvent: (event) => events.push(event),
      onResult: (value) => { result = value; },
    }), /增量连接中断；本轮未自动重试/);
  assert.equal(result, undefined);
  assert.equal(events.length, 1);

  await assert.rejects(
    consumeRunStream(new Response('data: {"type":"event","event":{"run_id":"run-1","seq":1,"kind":"tool_start"}}\n\ndata: {"type":"result","result":{"run_id":"run-2","success":true,"response":"mismatch"},"events":[]}\n\n'), {
      onResult: () => { result = 'called'; },
    }), /增量连接中断；本轮未自动重试/);
  assert.notEqual(result, 'called');
});

test('stream consumer rejects frames after the first result without committing it', async () => {
  let resultCalls = 0;
  const stream = [
    'data: {"type":"result","result":{"run_id":"first","success":true,"response":"first"},"events":[]}\n\n',
    'data: {"type":"result","result":{"run_id":"second","success":true,"response":"second"},"events":[]}\n\n',
  ].join('');
  await assert.rejects(
    consumeRunStream(new Response(stream), {
      onResult: () => { resultCalls += 1; },
    }), /增量连接中断；本轮未自动重试/);
  assert.equal(resultCalls, 0);

  let result;
  await consumeRunStream(new Response(
    'data: {"type":"result","result":{"run_id":"only","success":true,"response":"done"},"events":[]}\n\n',
  ), {
    onResult: (value) => { result = value; },
  });
  assert.equal(result.run_id, 'only');
});

test('Web adapter keeps a real waiting approval result and request session', async () => {
  const approval = { id: 'approval-1', session_id: 'session-1', run_id: 'run-1', tool_name: 'write_file', status: 'pending' };
  const service = createWebService(async (path, options) => {
    assert.equal(path, '/api/runs');
    assert.deepEqual(JSON.parse(options.body), { prompt: 'write', tools: ['write_file'], session_id: 'session-1' });
    return Response.json({
      result: { run_id: 'run-1', success: false, response: '', error: 'approval_required' },
      events: [{ run_id: 'run-1', seq: 1, kind: 'approval_required', approval_id: 'approval-1' }],
      session_id: 'session-1', run_status: 'waiting_approval', pending_approval: approval,
    });
  });
  const run = await service.run('write', ['write_file'], { sessionId: 'session-1' });
  assert.equal(run.run_status, 'waiting_approval');
  assert.equal(run.pending_approval.id, 'approval-1');
  assert.equal(run.result.error, 'approval_required');
});

test('Web adapter decides and resumes the exact session approval', async () => {
  const calls = [];
  const service = createWebService(async (path, options) => {
    calls.push([path, options]);
    if (path.includes('/approvals/')) return Response.json({ approval: { id: 'approval-1', status: 'approved' } });
    return Response.json({
      result: { run_id: 'run-1', success: true, response: 'done', error: null },
      events: [{ run_id: 'run-1', seq: 1, kind: 'agent_end', success: true }],
      session_id: 'session-1', run_status: 'completed',
    });
  });
  const approval = await service.decideApproval('approval-1', 'approved', { session_id: 'session-1', actor: 'reviewer' });
  assert.equal(approval.status, 'approved');
  assert.equal(calls[0][0], '/api/sessions/session-1/approvals/approval-1');
  assert.deepEqual(JSON.parse(calls[0][1].body), { decision: 'approved', actor: 'reviewer' });
  const resumed = await service.resumeRun('run-1', 'approval-1');
  assert.equal(calls[1][0], '/api/runs/run-1/resume');
  assert.deepEqual(JSON.parse(calls[1][1].body), { approval_id: 'approval-1' });
  assert.equal(resumed.result.success, true);
});

test('Web adapter returns denied resume results without throwing', async () => {
  const service = createWebService(async () => Response.json({
    result: { run_id: 'run-1', success: false, response: '', error: 'tool_denied' },
    events: [{ run_id: 'run-1', seq: 1, kind: 'tool_skipped' }],
    session_id: 'session-1', run_status: 'failed',
  }, { status: 403 }));
  const resumed = await service.resumeRun('run-1', 'approval-1');
  assert.equal(resumed.result.error, 'tool_denied');
  assert.match(resumed.error, /HTTP 403/);
});

test('Web adapter reads the process-local subagent run and its detail', async () => {
  const row = { id: 'sub-1', session_id: 'session-1', status: 'success', allowed_tools: ['read_file'],
    summary: 'done', tokens: 3, steps: 2 };
  const calls = [];
  const service = createWebService(async (path) => {
    calls.push(path);
    return path.startsWith('/api/subagents/')
      ? Response.json({ subagent: row })
      : Response.json({ subagents: [row] });
  });
  assert.deepEqual(await service.listSubagents({ session_id: 'session-1' }), [row]);
  assert.equal(calls[0], '/api/subagents?session_id=session-1');
  assert.deepEqual(await service.getSubagent('sub-1'), row);
  assert.equal(calls[1], '/api/subagents/sub-1');
  const runtime = createWebService(async () => Response.json({
    provider_mode: 'offline',
    capabilities: { single_turn: true, tool_policy: 'read_only', event_delivery: 'with_result',
      session_resume: false, approval_queue: true, approval_resume: true, audit: true, subagents: true },
  }));
  assert.equal(await runtime.getRuntime(), 'offline');
});

test('Web adapter sends the stable profile id, permission and explicit attachments', async () => {
  const seen = [];
  const service = createWebService(async (path, options) => {
    seen.push({ path, body: JSON.parse(options.body) });
    if (path === '/api/runs/stream') {
      return new Response('data: {"type":"result","result":{"run_id":"run-2","success":true,"response":"ok"},"events":[]}\n\n');
    }
    return Response.json({ result: { run_id: 'run-2', success: true, response: 'ok' }, events: [] });
  });
  const attachments = [{ name: 'notes.py', media_type: 'text/x-python', content: 'print(1)' }];
  await service.runStream('go', {}, undefined,
    { sessionId: 's1', profileId: 'p-1', permission: 'workspace_write', attachments });
  await service.run('go', undefined,
    { profileId: 'p-1', permission: 'full_access', attachments });
  assert.deepEqual(seen[0], { path: '/api/runs/stream', body: {
    prompt: 'go', session_id: 's1', profile_id: 'p-1', permission: 'workspace_write', attachments } });
  assert.deepEqual(seen[1].body, { prompt: 'go', profile_id: 'p-1', permission: 'full_access', attachments });
});

test('Web adapter maps attachment rejection codes before consuming the stream', async () => {
  const service = createWebService(async () => Response.json(
    { error: 'unsupported_attachment_type' }, { status: 422 }));
  await assert.rejects(service.runStream('go', {}, undefined,
    { attachments: [{ name: 'a.png', media_type: 'image/png', content: 'x' }] }),
  /当前 Provider 不支持该附件类型/);
});

test('Web adapter reads, edits and deletes server-managed model profiles', async () => {
  const requests = [];
  const service = createWebService(async (path, options) => {
    const method = options.method ?? 'GET';
    requests.push({ path, method });
    if (path === '/api/model-profiles' && method === 'GET') {
      return Response.json({ profiles: [{ id: 'default', label: '默认', model: 'm', default: true }] });
    }
    if (method === 'DELETE') return Response.json({ id: 'p-1', deleted: true });
    return Response.json({ profile: { id: 'p-1', label: 'A', model: 'm2', default: false } });
  });
  const profiles = await service.listModelProfiles();
  assert.equal(profiles.profiles[0].id, 'default');
  const created = await service.createModelProfile({ label: 'A', model: 'm2' });
  const updated = await service.updateModelProfile('p-1', { label: 'A', model: 'm3' });
  const deleted = await service.deleteModelProfile('p-1');
  assert.equal(created.id, 'p-1');
  assert.equal(updated.id, 'p-1');
  assert.equal(deleted.deleted, true);
  assert.deepEqual(requests.map((row) => row.method), ['GET', 'POST', 'PUT', 'DELETE']);
});

test('Web adapter registers, renames and defaults server workspaces', async () => {
  const workspace = (id, name, extra = {}) => ({
    id, name, title: name, path: `/root/${name}`, default: false,
    available: true, unavailable_reason: null, sessions: [], ...extra,
  });
  const calls = [];
  const service = createWebService(async (path, options) => {
    const method = options.method ?? 'GET';
    const body = options.body ? JSON.parse(options.body) : undefined;
    calls.push({ path, method, body });
    if (path === '/api/workspaces' && method === 'GET') {
      return Response.json({ workspaces: [workspace('ws-1', 'Alpha')] });
    }
    if (path === '/api/workspaces' && method === 'POST') {
      return Response.json({ workspace: workspace('ws-2', 'Beta', { path: body.path }) });
    }
    if (method === 'DELETE') return Response.json({ cleared: true, default_workspace: null });
    return Response.json({ workspace: workspace('ws-1', body?.name ?? 'Alpha',
      { default: path.endsWith('/default') }) });
  });
  const rows = await service.listWorkspaces();
  assert.equal(rows[0].id, 'ws-1');
  const created = await service.registerWorkspace({ path: 'beta', name: 'Beta' });
  assert.equal(created.id, 'ws-2');
  const renamed = await service.renameWorkspace('ws-1', 'Alpha renamed');
  assert.equal(renamed.name, 'Alpha renamed');
  const selected = await service.setDefaultWorkspace('ws-1');
  assert.equal(selected.default, true);
  const cleared = await service.clearDefaultWorkspace('ws-1');
  assert.equal(cleared.cleared, true);
  assert.deepEqual(calls.map(({ method }) => method), ['GET', 'POST', 'PATCH', 'POST', 'DELETE']);
  assert.deepEqual(calls[1].body, { path: 'beta', name: 'Beta' });
  assert.equal(calls[2].path, '/api/workspaces/ws-1');
  assert.deepEqual(calls[2].body, { name: 'Alpha renamed' });
  assert.equal(calls[3].path, '/api/workspaces/ws-1/default');
  assert.deepEqual(calls[3].body, {});
});

test('Web adapter picks a workspace on the first run and renames the server session', async () => {
  const seen = [];
  const service = createWebService(async (path, options) => {
    const method = options.method ?? 'GET';
    seen.push({ path, method, body: options.body ? JSON.parse(options.body) : undefined });
    if (path === '/api/runs/stream') {
      return new Response('data: {"type":"result","result":{"run_id":"run-1","success":true,"response":"ok"},"events":[]}\n\n');
    }
    if (method === 'PATCH') {
      return Response.json({ session: { id: 's-1', title: 'Manual name' } });
    }
    return Response.json({ result: { run_id: 'run-1', success: true, response: 'ok' }, events: [] });
  });
  await service.runStream('go', {}, undefined, { sessionId: 's-1', workspaceId: 'ws-1' });
  assert.deepEqual(seen[0].body, { prompt: 'go', session_id: 's-1', workspace_id: 'ws-1' });
  const renamed = await service.renameSession('s-1', 'Manual name');
  assert.equal(seen[1].path, '/api/sessions/s-1');
  assert.equal(seen[1].method, 'PATCH');
  assert.deepEqual(seen[1].body, { title: 'Manual name' });
  assert.equal(renamed.title, 'Manual name');
});
