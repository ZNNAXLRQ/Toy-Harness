-- Toy Harness 数据库结构
--
-- 说明：
-- 1. 前 7 张表沿用 sample.md 第四章（与 Java 版一致）的结构，未改字段。
-- 2. **新增 approvals 表**（A 的偏离决策，2026-11）：
--    审批要跨重启恢复，就必须有地方存「谁在等审批、谁批的、什么时候批的」。
--    原 7 张表里没有任何一张能承载这个语义（audit_logs 是流水，不表达状态）。
--    新增表的代价最小：不动已有列、按 (session_id, status) 与 call_id 建索引即可。
--    C 实现时可以调整列名，但必须能表达：哪个 call、待审批/批准/拒绝、谁批的、
--    何时批的；以及「同一 call 只允许一条审批记录」。
-- 3. 事务要求：审批请求的写入必须与 tool_calls.status=awaiting_approval 同事务；
--    审批决策必须与 audit_logs 的 approval_decided 记录同事务。

CREATE TABLE IF NOT EXISTS sessions (
    cwd TEXT,
    id TEXT PRIMARY KEY,
    title TEXT,
    status TEXT,
    agents_md_version TEXT,
    prefix_hash TEXT,
    created_at INTEGER,
    updated_at INTEGER
);

-- 工作区登记：稳定 ID + 规范化目录（path_key）用于去重和会话归组。
-- sessions.cwd 仍保存会话首次创建时固定下来的实际目录，这里只登记目录。
-- path_key 使用平台路径规则归一化（Windows 不区分大小写），path 保留规范展示路径。
-- 这是对 version 2 的增量表；migrations.migrate 在打开已有 version 2 库时幂等补建，
-- 因此数据库版本号保持 2，不重写旧表和历史。
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    path_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    created_at INTEGER,
    updated_at INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS one_default_workspace
    ON workspaces(is_default) WHERE is_default=1;
CREATE INDEX IF NOT EXISTS workspaces_updated
    ON workspaces(updated_at DESC, path);

CREATE TABLE IF NOT EXISTS messages (
    turn_id TEXT,
    step_id TEXT,
    model_call_id TEXT,
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS tool_calls (
    turn_id TEXT,
    step_id TEXT,
    cwd TEXT,
    started_at INTEGER,
    finished_at INTEGER,
    error_code TEXT,
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    message_id TEXT,
    tool_name TEXT NOT NULL,
    arguments TEXT,
    status TEXT,
    reversible INTEGER,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    tool_call_id TEXT NOT NULL,
    content TEXT,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS checkpoints (
    turn_id TEXT,
    cwd TEXT,
    event_seq INTEGER,
    requirements_version INTEGER,
    next_phase TEXT,
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    seq INTEGER,
    state_json TEXT,
    description TEXT,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS audit_logs (
    turn_id TEXT,
    step_id TEXT,
    id TEXT PRIMARY KEY,
    session_id TEXT,
    actor TEXT,
    action TEXT,
    detail TEXT,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS subagent_runs (
    turn_id TEXT,
    parent_call_id TEXT,
    finished_at INTEGER,
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    parent_task_id TEXT,
    status TEXT,
    context_json TEXT,
    result_json TEXT,
    created_at INTEGER
);

-- 新增：审批记录（偏离 Java 版 schema 的唯一一处）
CREATE TABLE IF NOT EXISTS approvals (
    turn_id TEXT,
    step_id TEXT,
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    arguments TEXT,
    description TEXT,
    status TEXT NOT NULL,
    -- status: pending / approved / denied
    decided_by TEXT,
    created_at INTEGER,
    decided_at INTEGER,
    UNIQUE (call_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_session_seq ON messages(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_checkpoints_session ON checkpoints(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_session ON audit_logs(session_id);
CREATE INDEX IF NOT EXISTS idx_approvals_session ON approvals(session_id, status);

-- Backend-only write compensation ledger.
--
-- A row is written *before* a reversible file write runs, so a crash between
-- the filesystem change and the SQLite observation can be classified instead
-- of silently disappearing.  ``receipt`` is the tool's compensation credential
-- and may contain pre-write bytes; it is never projected by a Web API.
-- ``status``: prepared / applied / reverted / not_applied / unknown / failed.
CREATE TABLE IF NOT EXISTS compensations (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    turn_id TEXT,
    run_id TEXT,
    checkpoint_id TEXT,
    call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    target TEXT,
    seq INTEGER,
    pre_version TEXT,
    receipt TEXT,
    status TEXT NOT NULL,
    detail TEXT,
    created_at INTEGER,
    updated_at INTEGER,
    UNIQUE (session_id, call_id)
);

CREATE INDEX IF NOT EXISTS idx_compensations_session ON compensations(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_compensations_checkpoint ON compensations(checkpoint_id);

-- One row per compensation attempt, including repeated-rollback skips.  The
-- id is the stable per-item audit id; the whole rollback attempt also writes a
-- structured ``rollback_performed`` audit row and session event.
CREATE TABLE IF NOT EXISTS rollback_actions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    rollback_id TEXT,
    compensation_id TEXT,
    call_id TEXT,
    tool_name TEXT,
    target TEXT,
    status TEXT NOT NULL,
    code TEXT,
    detail TEXT,
    created_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_rollback_actions_session
    ON rollback_actions(session_id, checkpoint_id);

-- Each revision keeps the complete reviewed snapshot so a checkpoint can refer
-- to an immutable version. Sessions created before this table start at version 0.
CREATE TABLE IF NOT EXISTS requirement_revisions (
    turn_id TEXT,
    created_at INTEGER,
    session_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    requirements_json TEXT NOT NULL,
    reviewed_seqs_json TEXT NOT NULL,
    PRIMARY KEY (session_id, version)
);

CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, turn_no INTEGER NOT NULL,
    user_message_id TEXT UNIQUE, cwd TEXT, status TEXT NOT NULL,
    started_at INTEGER, finished_at INTEGER, finish_reason TEXT,
    requirements_version INTEGER, inferred INTEGER NOT NULL DEFAULT 0,
    UNIQUE(session_id,turn_no)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_turn ON turns(session_id)
    WHERE status IN ('running','waiting_approval','paused','queued');

CREATE TABLE IF NOT EXISTS turn_steps (
    id TEXT PRIMARY KEY, turn_id TEXT NOT NULL, step_no INTEGER NOT NULL,
    step_type TEXT NOT NULL, status TEXT NOT NULL, started_at INTEGER,
    finished_at INTEGER, error_code TEXT, UNIQUE(turn_id,step_no)
);

CREATE TABLE IF NOT EXISTS model_calls (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, turn_id TEXT, step_id TEXT,
    subagent_run_id TEXT, provider TEXT, model TEXT, request_id TEXT,
    created_at INTEGER, attempt_no INTEGER NOT NULL DEFAULT 1, started_at INTEGER NOT NULL,
    finished_at INTEGER, status TEXT NOT NULL, finish_reason TEXT, error_code TEXT,
    input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
    cached_input_tokens INTEGER, cache_write_tokens INTEGER, reasoning_tokens INTEGER,
    usage_json TEXT
);
CREATE INDEX IF NOT EXISTS model_history ON model_calls(session_id,turn_id,started_at);
CREATE INDEX IF NOT EXISTS model_subagent ON model_calls(subagent_run_id);

CREATE TABLE IF NOT EXISTS session_events (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, event_seq INTEGER NOT NULL,
    turn_id TEXT, step_id TEXT, message_seq INTEGER, event_type TEXT NOT NULL,
    tool_call_id TEXT, approval_id TEXT, subagent_run_id TEXT, model_call_id TEXT,
    payload_json TEXT NOT NULL, schema_version INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL, UNIQUE(session_id,event_seq)
);
CREATE INDEX IF NOT EXISTS turn_events ON session_events(turn_id,event_seq);
CREATE INDEX IF NOT EXISTS tool_turn ON tool_calls(turn_id);
CREATE INDEX IF NOT EXISTS user_boundaries ON messages(session_id,seq) WHERE role='user';
CREATE INDEX IF NOT EXISTS message_turn ON messages(turn_id,seq);
CREATE INDEX IF NOT EXISTS observation_call ON observations(tool_call_id);

CREATE VIEW IF NOT EXISTS v_session_usage AS
SELECT s.id AS session_id,count(m.id) AS call_count,count(m.total_tokens) AS known_calls,
       count(m.id)-count(m.total_tokens) AS unknown_calls,
       sum(m.input_tokens) AS input_tokens,sum(m.output_tokens) AS output_tokens,
       sum(m.total_tokens) AS total_tokens,sum(m.cached_input_tokens) AS cached_input_tokens,
       sum(m.cache_write_tokens) AS cache_write_tokens,sum(m.reasoning_tokens) AS reasoning_tokens
FROM sessions s LEFT JOIN model_calls m ON m.session_id=s.id GROUP BY s.id;

CREATE VIEW IF NOT EXISTS v_turn_history AS
SELECT t.*,t.finished_at-t.started_at AS duration_ms,count(m.id) AS call_count,
       sum(m.total_tokens) AS total_tokens,count(m.id)-count(m.total_tokens) AS unknown_calls
FROM turns t LEFT JOIN model_calls m ON m.turn_id=t.id GROUP BY t.id;

CREATE VIEW IF NOT EXISTS v_subagent_overview AS
SELECT s.*,count(m.id) AS call_count,sum(m.total_tokens) AS total_tokens,
       count(m.id)-count(m.total_tokens) AS unknown_calls
FROM subagent_runs s LEFT JOIN model_calls m ON m.subagent_run_id=s.id GROUP BY s.id;

CREATE VIEW IF NOT EXISTS v_tool_history AS
SELECT c.*,a.id AS approval_id,a.status AS approval_status,o.id AS observation_id,
       c.finished_at-c.started_at AS duration_ms
FROM tool_calls c LEFT JOIN approvals a ON a.call_id=c.id
LEFT JOIN observations o ON o.tool_call_id=c.id;

-- Last statement so opening a directly initialized database does not backfill it again.
PRAGMA user_version=2;
