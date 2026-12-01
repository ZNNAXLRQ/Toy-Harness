const errors = new Map([
  ['invalid_request', '请求无效。请输入 1–8192 个字符。'],
  ['provider_unavailable', '服务端模型未能初始化，请检查服务端配置。'],
  ['tool_denied', '工具被服务端拒绝，本轮已结束。'],
  ['run_failed', 'Agent 未能完成本轮。'],
  ['internal_error', 'Web 服务内部错误。'],
  ['not_connected', '该 Web 能力尚未接入。'],
  ['approval_required', '本轮需要人工审批后才能继续。'],
  ['not_found', '找不到请求的运行或审批记录。'],
  ['conflict', '该操作已被处理，或当前轮次不允许继续。'],
]);

const object = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const invalid = () => new Error('Web 服务返回了无效的数据。');

function validResult(result, events, error) {
  const waiting = result?.error === 'approval_required';
  return typeof result?.run_id === 'string' && typeof result.response === 'string' &&
    result.success === (!error && !waiting) && Array.isArray(events) &&
    events.every((event) => event?.run_id === result.run_id &&
      Number.isInteger(event.seq) && typeof event.kind === 'string');
}
const query = (values) => {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) if (value !== undefined && value !== null) params.set(key, value);
  const text = params.toString();
  return text ? `?${text}` : '';
};

const subagentRow = (row) => typeof row?.id === 'string' && typeof row?.session_id === 'string' &&
  typeof row?.status === 'string' && Array.isArray(row.allowed_tools);

export function createWebService(fetcher = globalThis.fetch.bind(globalThis)) {
  async function request(path, { prompt, tools, method, body } = {}) {
    const options = { mode: 'same-origin', redirect: 'error', cache: 'no-store' };
    if (prompt !== undefined) Object.assign(options, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ prompt, ...(tools === undefined ? {} : { tools }) }),
    });
    if (method) Object.assign(options, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    let response;
    try { response = await fetcher(path, options); }
    catch { throw new Error('无法连接同源 Web 服务；请确认服务仍在运行。'); }

    const data = await response.json().catch(() => null);
    const result = data?.result;
    const error = !response.ok
      ? `${errors.get(result?.error ?? data?.error) ?? 'Web 请求失败。'}（HTTP ${response.status}）`
      : null;
    if (error && !(object(result) && typeof result.success === 'boolean')) throw new Error(error);
    if (!object(data)) throw invalid();
    return { data, error };
  }

  return {
    async getProviderSettings() {
      const { data } = await request('/api/provider-settings');
      if (typeof data?.provider !== 'string' || typeof data?.model !== 'string' || typeof data?.base_url !== 'string') throw invalid();
      return data;
    },
    async saveProviderSettings(payload) {
      const { data } = await request('/api/provider-settings', { method: 'PUT', body: payload });
      return data;
    },
    async getRuntime() {
      const { data } = await request('/api/runtime');
      const caps = data.capabilities;
      if (!['offline', 'configured'].includes(data.provider_mode) || caps?.single_turn !== true ||
          caps.tool_policy !== 'read_only' || caps.event_delivery !== 'with_result' ||
          caps.session_resume !== false || caps.subagents !== true) {
        throw new Error('此页面不支持 Web 服务返回的运行能力。');
      }
      return data.provider_mode;
    },
    async listTools() {
      const { data } = await request('/api/tools');
      if (!Array.isArray(data.tools) || !data.tools.every((tool) => typeof tool?.enabled === 'boolean' &&
          typeof tool.schema?.function?.name === 'string' && object(tool.schema.function.parameters))) throw invalid();
      return data.tools;
    },
    async listSessions() {
      const { data } = await request('/api/sessions');
      return data.sessions;
    },
    async searchSessions({ query = '', scope = 'workspace', session_id = null } = {}) {
      const params = new URLSearchParams({ query, scope });
      if (session_id) params.set('session_id', session_id);
      const { data } = await request(`/api/sessions/search?${params}`);
      return data.results;
    },
    async getSession(session_id) {
      const { data } = await request(`/api/sessions/${encodeURIComponent(session_id)}`);
      return data;
    },
    async run(prompt, tools, options = {}) {
      const body = { prompt, ...(tools === undefined ? {} : { tools }),
        ...(options.sessionId === undefined ? {} : { session_id: options.sessionId }) };
      const { data, error } = await request('/api/runs', { method: 'POST', body });
      const { result, events } = data;
      if (!validResult(result, events, error)) throw invalid();
      return { result, events, error, session_id: data.session_id, run_status: data.run_status,
        pending_approval: data.pending_approval };
    },
    async runStream(prompt, handlers = {}, tools, options = {}) {
      let response;
      try { response = await fetcher('/api/runs/stream', {
        method: 'POST', mode: 'same-origin', redirect: 'error', cache: 'no-store',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt, ...(tools === undefined ? {} : { tools }),
          ...(options.sessionId === undefined ? {} : { session_id: options.sessionId }) }),
      }); } catch { throw new Error('无法连接同源 Web 服务；请确认服务仍在运行。'); }
      const { consumeRunStream } = await import('./run-stream.js');
      await consumeRunStream(response, handlers);
    },
    async listApprovals({ session_id = undefined, pending = undefined } = {}) {
      const { data } = await request(`/api/approvals${query({ session_id, pending })}`);
      if (!Array.isArray(data?.approvals) || !data.approvals.every((row) => typeof row?.id === 'string' &&
          typeof row.tool_name === 'string' && typeof row.status === 'string' &&
          typeof row.session_id === 'string' && typeof row.run_id === 'string')) throw invalid();
      return data.approvals;
    },
    async listSessionApprovals(session_id, { pending = undefined } = {}) {
      const { data } = await request(`/api/sessions/${encodeURIComponent(session_id)}/approvals${query({ pending })}`);
      return Array.isArray(data?.approvals) ? data.approvals : [];
    },
    async listAudits({ session_id = undefined, limit = undefined } = {}) {
      const { data } = await request(`/api/audit${query({ session_id, limit })}`);
      if (!Array.isArray(data?.audits) || !data.audits.every((row) => typeof row?.id === 'string' &&
          typeof row.action === 'string' && typeof row.actor === 'string')) throw invalid();
      return data.audits;
    },
    async decideApproval(approvalId, decision, { session_id = undefined, actor = undefined } = {}) {
      const path = session_id === undefined
        ? `/api/approvals/${encodeURIComponent(approvalId)}`
        : `/api/sessions/${encodeURIComponent(session_id)}/approvals/${encodeURIComponent(approvalId)}`;
      const { data } = await request(path, { method: 'POST',
        body: { decision, ...(actor === undefined ? {} : { actor }) } });
      if (typeof data?.approval?.id !== 'string') throw invalid();
      return data.approval;
    },
    async resumeRun(runId, approvalId = undefined) {
      const { data, error } = await request(`/api/runs/${encodeURIComponent(runId)}/resume`, {
        method: 'POST', body: approvalId === undefined ? {} : { approval_id: approvalId },
      });
      if (!validResult(data?.result, data?.events, error)) throw invalid();
      return { result: data.result, events: data.events, error, session_id: data.session_id,
        run_status: data.run_status, pending_approval: data.pending_approval };
    },
    async getRun(runId) {
      const { data } = await request(`/api/runs/${encodeURIComponent(runId)}`);
      if (typeof data?.run?.run_id !== 'string') throw invalid();
      return data;
    },
    async listSubagents({ session_id = undefined, parent_run_id = undefined } = {}) {
      const { data } = await request(`/api/subagents${query({ session_id, parent_run_id })}`);
      if (!Array.isArray(data?.subagents) || !data.subagents.every(subagentRow)) throw invalid();
      return data.subagents;
    },
    async getSubagent(runId) {
      const { data } = await request(`/api/subagents/${encodeURIComponent(runId)}`);
      if (!subagentRow(data?.subagent)) throw invalid();
      return data.subagent;
    },
  };
}
