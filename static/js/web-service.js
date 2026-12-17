const errors = new Map([
  ['invalid_request', '请求无效。请输入 1–8192 个字符。'],
  ['invalid_attachments', '附件无效。'],
  ['too_many_attachments', '附件数量超过上限（最多 5 个）。'],
  ['attachment_too_large', '单个附件超过 32 KB。'],
  ['attachments_too_large', '附件总大小超过 128 KB。'],
  ['invalid_attachment', '附件格式无效。'],
  ['invalid_attachment_name', '附件名不能包含路径分隔符或控制字符。'],
  ['invalid_attachment_content', '附件内容不是可发送的文本。'],
  ['empty_attachment_content', '附件内容为空。'],
  ['unsupported_attachment_type', '当前 Provider 不支持该附件类型（仅文本/代码）；文件未发送。'],
  ['unknown_model_profile', '找不到所选的模型配置，请重新选择。'],
  ['invalid_model_profile', '模型配置无效，请检查名称与模型标识。'],
  ['provider_unavailable', '服务端模型未能初始化，请检查服务端配置。'],
  ['tool_denied', '工具被服务端拒绝，本轮已结束。'],
  ['run_failed', 'Agent 未能完成本轮。'],
  ['internal_error', 'Web 服务内部错误。'],
  ['not_connected', '该 Web 能力尚未接入。'],
  ['approval_required', '本轮需要人工审批后才能继续。'],
  ['not_found', '找不到请求的运行或审批记录。'],
  ['conflict', '该操作已被处理，或当前轮次不允许继续。'],
  ['invalid_workspace', '只能添加工作区根目录内已有的文件夹。要创建新目录，请输入文件夹名并选择「新建工作区」。'],
  ['workspace_creation_failed', '无法创建文件夹，请只输入一个有效的文件夹名，并确认根目录可写。'],
  ['workspace_exists', '同名文件或目录已存在。已有文件夹可直接选择「添加已有目录」。'],
  ['workspace_unavailable', '工作区目录不可用（可能已被移动或删除）。'],
  ['workspace_error', '工作区操作失败。'],
  ['active_turn', '会话仍在运行或等待审批，暂不能回滚。'],
  ['rollback_unavailable', '回滚不可用，请检查工作区状态。'],
]);

const object = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const invalid = () => new Error('Web 服务返回了无效的数据。');
const validPlanId = (value) => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);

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

const workspaceRow = (row) => typeof row?.id === 'string' && typeof row?.name === 'string' &&
  typeof row?.path === 'string' && typeof row?.default === 'boolean' &&
  (row.root === null || row.root === undefined || typeof row.root === 'boolean') &&
  (row.available === null || row.available === undefined || typeof row.available === 'boolean');

const sessionRow = (row) => typeof row?.id === 'string' &&
  (row.title === null || row.title === undefined || typeof row.title === 'string') &&
  (row.workspace_id === null || row.workspace_id === undefined || typeof row.workspace_id === 'string');

const checkpointPath = (sessionId, checkpointId) => `/api/sessions/${encodeURIComponent(sessionId)}/checkpoints` +
  (checkpointId === undefined ? '' : `/${encodeURIComponent(checkpointId)}`);
const checkpointRow = (row, sessionId, checkpointId = row?.id) => typeof row?.id === 'string' &&
  row.id === checkpointId && row.session_id === sessionId && Number.isInteger(row.seq) && typeof row.kind === 'string';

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
    const code = result?.error ?? data?.error;
    const error = !response.ok
      ? `${errors.get(code) ?? 'Web 请求失败。'}（HTTP ${response.status}）`
      : null;
    if (error && !(object(result) && typeof result.success === 'boolean')) {
      throw Object.assign(new Error(error), { code, status: response.status });
    }
    if (!object(data)) throw invalid();
    return { data, error };
  }

  async function runtimeInfo() {
    const { data } = await request('/api/runtime');
    const caps = data.capabilities;
    if (!['offline', 'configured'].includes(data.provider_mode) || caps?.single_turn !== true ||
        caps.tool_policy !== 'read_only' || caps.event_delivery !== 'with_result' ||
        caps.session_resume !== false || caps.subagents !== true) {
      throw new Error('此页面不支持 Web 服务返回的运行能力。');
    }
    return data;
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
    async getRuntimeInfo() {
      return runtimeInfo();
    },
    async getRuntime() {
      return (await runtimeInfo()).provider_mode;
    },
    async listModelProfiles() {
      const { data } = await request('/api/model-profiles');
      const profiles = data?.profiles;
      if (!Array.isArray(profiles) || !profiles.every((profile) =>
        typeof profile?.id === 'string' && typeof profile.model === 'string' &&
        typeof profile.label === 'string' && typeof profile.default === 'boolean')) throw invalid();
      return data;
    },
    async createModelProfile(payload) {
      const { data } = await request('/api/model-profiles', { method: 'POST', body: payload });
      if (typeof data?.profile?.id !== 'string') throw invalid();
      return data.profile;
    },
    async updateModelProfile(profileId, payload) {
      const { data } = await request(`/api/model-profiles/${encodeURIComponent(profileId)}`,
        { method: 'PUT', body: payload });
      if (typeof data?.profile?.id !== 'string') throw invalid();
      return data.profile;
    },
    async deleteModelProfile(profileId) {
      const { data } = await request(`/api/model-profiles/${encodeURIComponent(profileId)}`,
        { method: 'DELETE' });
      if (data?.id !== profileId || data?.deleted !== true) throw invalid();
      return data;
    },
    async listTools() {
      const { data } = await request('/api/tools');
      if (!Array.isArray(data.tools) || !data.tools.every((tool) => typeof tool?.enabled === 'boolean' &&
          typeof tool.schema?.function?.name === 'string' && object(tool.schema.function.parameters))) throw invalid();
      return data.tools;
    },
    async listSessions({ workspace_id = undefined, limit = undefined } = {}) {
      const { data } = await request(`/api/sessions${query({ workspace_id, limit })}`);
      if (!Array.isArray(data?.sessions) || !data.sessions.every(sessionRow)) throw invalid();
      return data.sessions;
    },
    async listWorkspaces() {
      const { data } = await request('/api/workspaces');
      if (!Array.isArray(data?.workspaces) || !data.workspaces.every(workspaceRow)) throw invalid();
      return data.workspaces;
    },
    async registerWorkspace({ path, name = undefined, create = false }) {
      const { data } = await request('/api/workspaces', {
        method: 'POST', body: { path, ...(create ? { create: true } : {}), ...(name ? { name } : {}) },
      });
      if (!workspaceRow(data?.workspace)) throw invalid();
      return data.workspace;
    },
    async renameWorkspace(workspaceId, name) {
      const { data } = await request(`/api/workspaces/${encodeURIComponent(workspaceId)}`,
        { method: 'PATCH', body: { name } });
      if (!workspaceRow(data?.workspace)) throw invalid();
      return data.workspace;
    },
    async setDefaultWorkspace(workspaceId) {
      const { data } = await request(
        `/api/workspaces/${encodeURIComponent(workspaceId)}/default`,
        { method: 'POST', body: {} });
      if (!workspaceRow(data?.workspace) || data.workspace.default !== true) throw invalid();
      return data.workspace;
    },
    async clearDefaultWorkspace(workspaceId) {
      const { data } = await request(
        `/api/workspaces/${encodeURIComponent(workspaceId)}/default`, { method: 'DELETE' });
      if (typeof data?.cleared !== 'boolean') throw invalid();
      return data;
    },
    async renameSession(sessionId, title) {
      const { data } = await request(`/api/sessions/${encodeURIComponent(sessionId)}`,
        { method: 'PATCH', body: { title } });
      if (typeof data?.session?.id !== 'string' || typeof data.session.title !== 'string') throw invalid();
      return data.session;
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
    async listCheckpoints(sessionId) {
      const { data } = await request(checkpointPath(sessionId));
      if (data.session_id !== sessionId || !Array.isArray(data.checkpoints) ||
          !data.checkpoints.every((row) => checkpointRow(row, sessionId))) throw invalid();
      return data.checkpoints;
    },
    async createCheckpoint(sessionId, description) {
      const { data } = await request(checkpointPath(sessionId), { method: 'POST', body: { description } });
      if (!checkpointRow(data.checkpoint, sessionId)) throw invalid();
      return data.checkpoint;
    },
    async previewRollback(sessionId, checkpointId) {
      const { data } = await request(`${checkpointPath(sessionId, checkpointId)}/preview`);
      if (!checkpointRow(data.checkpoint, sessionId, checkpointId) || !object(data.counts) ||
          !Array.isArray(data.items) || typeof data.can_execute !== 'boolean' || !validPlanId(data.plan_id)) throw invalid();
      return data;
    },
    async executeRollback(sessionId, checkpointId, planId) {
      if (!validPlanId(planId)) throw invalid();
      const { data } = await request(`${checkpointPath(sessionId, checkpointId)}/rollback`, {
        method: 'POST', body: { plan_id: planId },
      });
      if (!checkpointRow(data.checkpoint, sessionId, checkpointId) || !object(data.counts) ||
          !Array.isArray(data.results) || typeof data.rollback_id !== 'string' || typeof data.ok !== 'boolean') throw invalid();
      return data;
    },
    async run(prompt, tools, options = {}) {
      const body = { prompt, ...(tools === undefined ? {} : { tools }),
        ...(options.sessionId === undefined ? {} : { session_id: options.sessionId }),
        ...(options.profileId === undefined ? {} : { profile_id: options.profileId }),
        ...(options.permission === undefined ? {} : { permission: options.permission }),
        ...(options.workspaceId === undefined ? {} : { workspace_id: options.workspaceId }),
        ...(options.attachments === undefined ? {} : { attachments: options.attachments }) };
      const { data, error } = await request('/api/runs', { method: 'POST', body });
      const { result, events } = data;
      if (!validResult(result, events, error)) throw invalid();
      return { result, events, error, session_id: data.session_id, run_status: data.run_status,
        pending_approval: data.pending_approval, model: data.model, permission: data.permission };
    },
    async runStream(prompt, handlers = {}, tools, options = {}) {
      let response;
      try { response = await fetcher('/api/runs/stream', {
        method: 'POST', mode: 'same-origin', redirect: 'error', cache: 'no-store',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt, ...(tools === undefined ? {} : { tools }),
          ...(options.sessionId === undefined ? {} : { session_id: options.sessionId }),
          ...(options.profileId === undefined ? {} : { profile_id: options.profileId }),
          ...(options.permission === undefined ? {} : { permission: options.permission }),
          ...(options.workspaceId === undefined ? {} : { workspace_id: options.workspaceId }),
          ...(options.attachments === undefined ? {} : { attachments: options.attachments }) }),
      }); } catch { throw new Error('无法连接同源 Web 服务；请确认服务仍在运行。'); }
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        const code = data?.error;
        throw new Error(errors.get(code) ?? `Web 请求失败。（HTTP ${response.status}）`);
      }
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
