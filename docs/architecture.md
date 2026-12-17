# Toy Harness 架构说明：核心架构、子代理与全模块集成

> 汇报与答辩基准文档。对齐当前 `main`（含 PR #1–#3 核心、SQLite V3、工具/回滚、Web/SSE/前端工作台，以及 `build_default_container()` 四模块真实组件全量装配）。
> 相关文件：`README.md`（运行与 API 说明）、`docs/introduction.md`（项目总览）、`app/common/api/IMPLEMENTATION_NOTES.md`（端口契约说明）。

---

## 0. 一页速览

**一句话**：Toy Harness 是一个以「**端口契约 + SQLite V3 真源**」为核心的 Agent Harness——
`app/common/api` 定义全部行为端口与结构化视图，`app/core` 实现主循环、模型适配、子代理调度与依赖组装，`app/state`、`app/tools`、`app/web` 分别提供持久化/上下文/前缀缓存、工具/审批/审计/回滚、HTTP/SSE/Web UI 能力。

关键事实：

| 指标 | 当前落地状态 |
|---|---|
| 行为端口（`app/common/api`） | 11 个行为端口（`LLMProvider` / `AgentLoop` / `Tool` / `ToolRegistry` / `ContextManager` / `StateStore` / `ApprovalService` / `RollbackService` / `AuditService` / `SubagentScheduler` / `AgentsMdLoader`） |
| 契约测试（`tests/contracts`） | `StateStore` 61 条 + `SubagentRunStore` 5 条，**memory 与 SQLite 双实现全部通过（0 skip）** |
| 组合根装配（`container.py`） | `build_default_container()` 零 monkeypatch 直接探测并装配 A/B/C/D 全部 9 个真实实现，含端到端联调测试 |
| 自动化回归 | 606 条 Python 测试（含端到端与契约）+ 56 条 Node 静态/服务用例 + 20 条确定性 Chromium 真浏览器 E2E 用例（另附真实大模型 Live E2E 脚本） |

两条核心边界：

- **依赖倒置与组合根**：`app/core` 的异步主循环与子代理调度不 import `state`/`tools`/`web` 的具体实现，仅依赖 `app/common/api` 端口；`app/core/config/container.py` 是异步核心的唯一组合根。
- **真相在数据库**：SQLite V3（`schema.sql`）持久化会话、轮次、消息、工具调用、观察结果、审批、审计、检查点/补偿账本、子代理运行记录、模型用量与上下文快照；SSE 事件只是可丢、可重建的**实时视图**。

---

## 1. 整体架构与分层关系

```text
                       ┌─────────────────────────────────────────────┐
                       │           浏览器 Web 工作台 (static/)         │
                       │  聊天 / 操作队列 / 审批 / 会话 / 回滚 / 子代理  │
                       │         工具目录 / 审计日志 / 模型与工作区设置   │
                       └──────────────────────┬──────────────────────┘
                                              │ HTTP REST + SSE (同源)
                       ┌──────────────────────▼──────────────────────┐
                       │        app/web (D: Web 入口与运行时适配)       │
                       │  api.py / runtime.py / run_stream.py         │
                       │  run_recovery.py / history.py / subagents.py │
                       │  sse/sse_event_publisher.py (EventPublisher) │
                       └──────┬───────────────────────────────┬──────┘
                              │                               │
        ┌─────────────────────▼──────┐         ┌──────────────▼──────────────────┐
        │   异步标准端口核心 (A 组合根)  │         │     Web 同步工作流运行链 (D)      │
        │  container.py              │         │  WebTurnEngine (挂起/续跑)        │
        │  ├─ TurnEngine / Loop      │         │  ProcessSubagentScheduler       │
        │  ├─ DefaultSubagentScheduler│        │  DurableWebState / RollbackMgr  │
        │  └─ app/core/provider      │         │  app/core/provider_adapters     │
        └──────────┬─────────────────┘         └──────────────┬──────────────────┘
                   │ 依赖端口 Protocol                         │ 共享底座与策略
        ┌──────────▼──────────────────────────────────────────▼──────────────────┐
        │   app/common (api / event / exception / security) + DelegationPolicy   │
        │   app/core/subagent/workspace_claims.py (工作区路径读写声明锁)            │
        └──────────┬──────────────────────────────────────────┬──────────────────┘
                   │                                          │
     ┌─────────────▼────────────────┐          ┌──────────────▼──────────────────┐
     │       app/tools (B)          │          │          app/state (C)          │
     │  DefaultToolRegistry (异步)   │          │  SqliteStore (V3, 66×2 契约)     │
     │  ToolRegistry / ToolConfig   │          │  WorkspaceStore / HistoryStore  │
     │  DefaultApprovalService      │          │  BudgetedContext (预算裁剪)       │
     │  DefaultAuditService         │          │  DefaultAgentsMdLoader (Skills) │
     │  FileWrite / RollbackManager │          │  ProjectContextCache (前缀固化)   │
     │  FileSearch / HttpTool / Ext │          └─────────────────────────────────┘
     └──────────────────────────────┘
```

### 关于「异步端口核心」与「Web 同步运行链」的协同说明

团队四人并行开发期间，形成了清晰的分层协同：

1. **标准异步端口核心（`container.py` 装配）**：
   - `build_default_container()` 直接探测并装配 **A（`DefaultAgentLoop` / `TurnEngine` / `DefaultSubagentScheduler` / `core/provider`）+ B（`DefaultToolRegistry` / `DefaultApprovalService` / `DefaultAuditService`）+ C（`SqliteStore` / `BudgetedContext` / `DefaultAgentsMdLoader`）+ D（`SseEventPublisher`）**；
   - 验证六边形依赖倒置、CAS 一次性派发、审批挂起/恢复、写前凭据回滚、SSE 订阅与子代理落库的完整闭环（见 `tests/test_default_container_integration.py`）。
2. **本机 Web 运行时（`python -m app.web` 入口）**：
   - 面向浏览器工作台的同步 FastAPI 路由与线程级 SSE 流式推送，承载三档权限（`read_only` / `workspace_write` / `full_access`）、文本附件校验、写前 SQLite 检查点补偿、后台子代理线程与多工作区登记；
   - 与异步核心**共享同一套事实与策略底座**：同一个 `SqliteStore`（V3）、`BudgetedContext`、`DefaultAgentsMdLoader`、`ProjectContextCache`、`DelegationPolicy`、`WorkspaceClaims`、`FileWrite` 与 `app.common.security` 脱敏规则。

---

## 2. core 是怎么落实的

### 2.1 目录职责

| 路径 | 职责 |
|---|---|
| `app/core/loop/agent_loop_engine.py` | `TurnEngine`：异步模型 ↔ 工具状态机（审批挂起/恢复、UNKNOWN 恢复、事件、seq 对齐） |
| `app/core/loop/default_agent_loop.py` | `DefaultAgentLoop`：会话级 `asyncio.Lock` + `run_turn`/`resume_turn`/`abandon_turn` 编排 |
| `app/core/loop/turn_state.py` | `TurnProgress`：单轮迭代与 token 计数 |
| `app/core/loop/web_turn.py` + `approval_store.py` | `WebTurnEngine`：面向 Web HTTP/SSE 同步工作流的挂起/审批续跑轮次原语 |
| `app/core/context_history.py` | 发模型前校验已确认需求（`requirement_revisions`）的覆盖率并生成 `context_snapshots` |
| `app/core/provider/` | PR2 三家模型适配器（OpenAI / DeepSeek / Claude）与 `provider_factory`（供 `container.py` 使用），并保留 Web 离线 `FakeProvider` 兼容导出 |
| `app/core/provider_adapters/` | 供 Web 运行时与 SQLite V3 使用的独立模型适配器，额外提取 `UsageCounters`（含 cached/reasoning token 细分）写入 `model_calls` |
| `app/core/config/settings.py` | `config.yaml` → `HarnessSettings`：provider profile、`${VAR}` 解析、`extra="forbid"`、路径规范化 |
| `app/core/config/container.py` | 组合根：`Components` / `Container` / `build_container` / `default_components` / `build_default_container`、惰性 provider |
| `app/core/subagent/*` | 子代理调度、统一权限策略、独立上下文、结果有界回流与工作区路径声明锁（见第 3 节） |

### 2.2 一轮对话的状态机（`TurnEngine.run`）

固定顺序：**先补完未终态调用，再调模型；模型要工具就落库执行，给最终回答就收尾。**

```text
run(session_id, user_content?)
 │
 ├─ 新消息：peek_open_turn 必须为空（否则 409）→ append user 消息 → 会话=OPEN → 发 user_message
 │
 ├─ _drive：循环（受 max_iterations / token_budget 限制）
 │    │
 │    ├─ _run_open_calls：有未终态调用？
 │    │    ├─ AWAITING_APPROVAL → 返回 WAITING（带 pending_call_id/pending_approval_id）
 │    │    ├─ APPROVED          → claim CAS(approved→dispatched) → 执行
 │    │    └─ PENDING           → 参数解析/工具校验 → requires_approval?
 │    │                           ├─ 是 → ApprovalService.request 落库 → 会话=WAITING → 发 approval_required → 返回 WAITING
 │    │                           └─ 否 → claim CAS(pending→dispatched) → 执行
 │    │        执行工具 → finish_tool_call（observation/receipt/终态/消息同事务）→ 发 tool_start/tool_end
 │    │
 │    └─ _model_step：组装稳定 prefix（system + AGENTS.md）与 wire messages → 上下文预算裁剪
 │         → provider.complete → 不完整响应直接失败
 │         → record_assistant_turn（assistant 消息 + tool_calls 一次写）
 │         → 无 tool_calls：_complete；有：回到循环顶部执行
 │
 └─ 返回 TurnOutcome(status/content/iterations/tokens/pending_call_id/pending_approval_id/error)
```

**四条硬约束**：

1. **审批挂起不阻塞**：敏感调用先同事务落 `approvals` 行并置调用 `awaiting_approval`，会话置 `waiting_approval` 后立刻返回；恢复时先校验审批已决策再消费。
2. **派发只有一次**：执行前必须通过 `claim_tool_call` 条件 UPDATE 抢到 CAS；抢不到抛 `ConflictError`，绝不重试执行。
3. **事件是 best-effort**：推送失败不影响本轮；但事件构造期的 payload 契约错误（`EventContractError`）不允许被吞掉。
4. **一轮未完成时不许开新轮**：新消息先 `peek_open_turn`，存在未完成轮直接 409，避免旧审批/调用沦为孤儿。

### 2.3 恢复语义：两个投影入口

| 入口 | 语义 | 用途 |
|---|---|---|
| `StateStore.load_open_turn` | **会写库**：把「已派发但无观察结果」的调用幂等判为 `UNKNOWN` | 崩溃恢复 / 继续一轮 |
| `StateStore.peek_open_turn` | 只读 | 查询、冲突检查、重连快照 |

`UNKNOWN` 绝不自动重派（可能已有外部副作用），只允许人工处置或 `abandon_turn`（同事务过期未决审批并记审计）。Web 层 `run_recovery.py` 沿用同一恢复语义：待审批和确定未派发的调用可跨重启续跑，在飞副作用调用判 `unknown` 并阻断自动重放。

### 2.4 `container.py`：全模块组合根

```python
Components(state, subagent_run_store, tools, approval, context, events, audit?, agents?)
Container(settings, provider, components, engine, loop, subagents)

build_default_container(settings)  # 探测并装配全部真实组件
```

全部 7 处约定入口已就绪并由集成测试覆盖：

| 组件 | 负责人 | 真实实现入口 |
|---|---|---|
| `StateStore` + `SubagentRunStore` | C | `app.state.persistence.factory.create_stores(settings)` → `SqliteStore` |
| `ContextManager` | C | `app.state.context.factory.create_context_manager(settings)` → `BudgetedContext` |
| `AgentsMdLoader`（可选） | C | `app.state.agents.default_agents_md_loader.DefaultAgentsMdLoader()` |
| `ToolRegistry` | B | `app.tools.registry.create_async_builtin_registry(workspace)` → `DefaultToolRegistry` |
| `ApprovalService` | B | `app.tools.approval.DefaultApprovalService(state)` |
| `AuditService` | B | `app.tools.audit.DefaultAuditService(state)` |
| `EventPublisher` | D | `app.web.sse.sse_event_publisher.SseEventPublisher()` |

`_LazyProvider` 延迟到首次模型调用时才解析密钥与端点，确保无密钥时容器仍可启动和查询历史。

---

## 3. subagent 是怎么落实的（重点）

### 3.1 定位与统一权限模型

子代理 = **由父会话委派出去、拥有独立上下文和独立迭代预算的子任务执行器**。合并 `68a1bdf` 后，异步调度器（`DefaultSubagentScheduler`）与 Web 后台线程调度器（`ProcessSubagentScheduler`）统一在同一文件 `app/core/subagent/default_subagent_scheduler.py` 并共用同一套权限策略：

- **权限与主会话一致且同步**：`DelegationPolicy.allowed_tools` 默认为 `None`，表示继承父轮/父会话当前启用的工具集合（含写工具，也可由任务指定子集）；
- **审批链路不降级**：需要审批的操作与主会话走同一审批规则——Web 侧复用父轮审批队列，批准后只派发一次，拒绝不派发；容器侧若无宿主审批通道则直接拒绝，**绝不静默执行**；
- **结构性防递归**：子代理工具视图强制排除 `delegate_task`，同时受 `max_depth` 上限约束；
- **并发与路径安全**：异步侧用 `asyncio.Semaphore` 限制并发；Web 侧由 `WorkspaceClaims` 对父轮与子代理访问的同一规范化路径（含目录子树）加读写声明锁，防止并发覆写。

### 3.2 为什么是「独立小循环」而不是复用 `TurnEngine`

`TurnEngine` 的每一步都绑定持久化主会话（`messages` / `tool_calls` / `approvals` / 恢复投影）。子代理的中间 transcript 不写入父会话消息表（避免污染父会话历史和恢复状态机），落库的只有 `subagent_runs` 摘要与结果（以及 `model_calls.subagent_run_id` 实测用量）。因此子代理采用有界小循环，与主循环共享**端口、权限策略、审批边界和事件语义**。

### 3.3 子代理组件一览

| 文件 | 类/函数 | 职责 |
|---|---|---|
| `delegation_policy.py` | `DelegationPolicy` | 统一权限策略（默认继承父轮工具、禁止 `delegate_task`）、深度/并发/迭代上限、可选 token 预算、审批/汇合/锁超时 |
| `subagent_context.py` | `SubagentContext` | 子代理独立消息上下文、`tokens`/`steps` 统计与 wire 转换 |
| `default_subagent_scheduler.py` | `DefaultSubagentScheduler` + `ProcessSubagentScheduler` | 异步端口调度（`spawn`/`running`/`cancel`/`recover_unknown`）与 Web 后台线程调度，共享同一权限规则 |
| `workspace_claims.py` | `WorkspaceClaims` | 工作区规范化路径的读写声明锁（目录读取锁整棵子树，阻止并发写冲突） |
| `process_run_store.py` | `ProcessSubagentRunStore` | Web 进程内子代理运行态存储（与 SQLite `subagent_runs` 协同） |
| `subagent_result_merger.py` | `merge_subagent_result` / `result_json` | 将子代理结果压缩为有界、可 JSON 解析的观察文本回流给父轮 |

### 3.4 安全与失败边界（答辩要点）

| 边界 | 落实方式 |
|---|---|
| 权限同步、不能越权 | 只能使用父轮已启用工具的子集；禁止申请未启用工具、禁止越出工作区路径（含符号链接检查） |
| 不能自我审批 | 敏感工具走父轮同一审批策略与队列；无审批通道时直接拒绝；取消/超时后原子关闭审批（迟到决定返回 409） |
| 不能递归委派 | 工具视图剔除 `delegate_task`，且校验 `depth <= max_depth` |
| 并发可控且无写冲突 | 并发上限（`Semaphore`/线程池）+ `WorkspaceClaims` 读写串行化，等待超时交还父轮 |
| 有界收敛 | 独立 `max_iterations` 与可选 `token_budget`；子代理失败隔离，不拖垮父轮 |
| 崩溃不重试 | 遗留 `running` 由 `recover_unknown(session_id)` 判 `unknown`（跳过本进程活跃 run），服务重启不自动重派 |
| 可取消 | `cancel(run_id)` 支持取消在跑任务及遗留 `running` 行，对终态为空操作 |

---

## 4. 关键设计决策（评审/答辩用）

1. **端口 + 结构化视图**：实现方不继承、不共享 dataclass，只对齐字段形状，使 A/B/C/D 可并行开发并通过契约测试统一验收。
2. **审批两段式（决策与消费解耦）**：`decide_approval` 同事务写审批决策与审计；`claim_tool_call` 通过条件 UPDATE CAS 抢占执行权，确保挂起不阻塞、执行恰好一次。
3. **写前检查点与可证明补偿回滚**：写文件前先落 SQLite 检查点与 `prepared` 补偿行；写后保存后端私有凭据（含写前快照与写后指纹，不暴露给模型/前端）；回滚前比对指纹防止覆盖外部修改，崩溃时按指纹对账判定 `not_applied`/`unknown`。
4. **稳定前缀 + 预算裁剪 + 需求覆盖校验**：`AGENTS.md` 与 `SKILL.md` 按会话固化快照（`ProjectContextCache`），`BudgetedContext` 裁剪历史时不拆散 tool call/result 对并保护已确认需求（`requirement_revisions`），发模型前由 `context_history.py` 二次校验覆盖率。
5. **事件是视图不是真相**：事件构造期校验 payload 白名单并按值脱敏；SSE 的 `id:` 单调递增，与消息锚点 `seq` 分离；客户端断线/刷新始终以 SQLite REST 历史为准。
6. **组合根 + 惰性 provider**：`container.py` 作为标准异步核心的唯一装配点，现已接通全部 A/B/C/D 真实实现；`app/web` 作为本机浏览器运行时适配层，与核心共享 SQLite V3、上下文、前缀缓存和子代理权限策略。

---

## 5. 质量证据

| 验证项 | 命令 | 结果 |
|---|---|---|
| Python 全量测试 | `uv run --no-sync pytest -q -ra` | 606 passed, 5 skipped（仅 Windows 符号链接/POSIX 权限跳过，**0 契约跳过**）, 19 subtests passed |
| 端口契约（memory + SQLite） | `uv run --no-sync pytest tests/contracts -q` | StateStore 61×2 + SubagentRunStore 5×2 **全绿** |
| 四模块组合根集成测试 | `uv run --no-sync pytest tests/test_default_container_integration.py -v` | `build_default_container()` 真实装配 A/B/C/D，端到端跑通读/审/写/审计/回滚/SSE/子代理 |
| Node 单元、静态契约与服务回归 | `node --test tests/test_chat_modules.mjs tests/test_operation_model.mjs tests/web-ui/acceptance-entry.test.mjs tests/web-ui/pages.test.mjs tests/web-ui/web-service.test.mjs` | 56 passed, 0 failed |
| 真浏览器端到端验收（Chromium） | `powershell -NoProfile -File scripts/run-tests.ps1` | 覆盖 20 条确定性浏览器 E2E 场景（生命周期、多工作区、审批续跑、后台子代理与子代理写审批、SQLite 回滚、跨重启恢复、非离线 HTTP Provider 适配与 401 保草稿、`--tool-config` 受控 `run_python`/`http_get`、多提供商独立密钥与联动切换、窄屏交互） |
| 真实大模型 Live 浏览器 E2E（按需） | `powershell -NoProfile -File scripts/run-live-e2e.ps1` | 直连真实模型 API（读本地 `.env`，不入库），真浏览器端到端跑通 `read_file` + 实测用量、`write_file` 审批与回滚、`delegate_task` 后台子代理 |

---

## 6. 当前落地状态总览

| 负责人 / 模块 | 落地成果 | 状态 |
|---|---|---|
| **A（`common/api`, `common/event`, `core`）** | 11 个行为端口、事件契约、`TurnEngine` / `DefaultAgentLoop`、`provider` 适配、`DefaultSubagentScheduler`、`DelegationPolicy`、`container.py` 组合根 | ✅ 已交付并集成 |
| **B（`app/tools`）** | 内置文件/进程工具、搜索、受控扩展、白名单 `http_get`、写前快照与 SQLite 补偿回滚（`FileWrite`/`RollbackManager`）、异步端口 `DefaultToolRegistry` / `DefaultApprovalService` / `DefaultAuditService` | ✅ 已交付并集成 |
| **C（`app/state`, `schema.sql`）** | SQLite V3（自动备份升级、66×2 契约全绿）、工作区表、执行历史/用量/上下文快照、`BudgetedContext`、`DefaultAgentsMdLoader`、`ProjectContextCache` | ✅ 已交付并集成 |
| **D（`app/web`, `static`, `scripts`）** | FastAPI HTTP + SSE 运行时（`python -m app.web`）、`SseEventPublisher`、跨重启恢复、多模型 Profile、10 页工作台 UI、CI 与 Chromium 验收脚本 | ✅ 已交付并集成 |

---

## 7. 三分钟汇报口径与答辩 Q&A

### 三分钟汇报口径

1. **开场（30s）**：Toy Harness 是基于 Python + FastAPI + SQLite 从零实现的 Agent Harness，完整覆盖「模型推理 ↔ 工具执行 ↔ 审批挂起与恢复 ↔ 写前检查点回滚 ↔ 后台子代理 ↔ 持久化与 Web 可视化」闭环。
2. **架构与并行协作（45s）**：我们按端口-适配器分层，`common/api` 冻结 11 个行为端口与结构化视图，四人按 A（核心/子代理）、B（工具/审批/审计/回滚）、C（SQLite V3/上下文/前缀缓存）、D（Web/SSE/前端）并行推进。组合根 `container.py` 已可直接零替身装配四模块真实实现；Web 运行时则基于同一套 SQLite V3 真源、上下文管理器、前缀快照与子代理策略对外提供同源 HTTP/SSE 服务与多页面工作台。
3. **关键机制（60s）**：
   - 主循环与审批：敏感操作先同事务落审批表并挂起返回，不阻塞线程；恢复时校验审批并通过条件 UPDATE CAS 保证工具恰好派发一次；崩溃遗留的在飞调用判 `UNKNOWN` 不重试。
   - 回滚与上下文：写文件前记录 SQLite 检查点与补偿账本，写后留存后端私有快照凭据，回滚前校验指纹防覆盖外部修改；`AGENTS.md` 按会话固化前缀保障 prefix cache，上下文按预算裁剪且校验已确认需求覆盖。
   - 子代理：与主会话共享同一套权限策略与审批链路，禁止递归委派，并发读写通过 `WorkspaceClaims` 串行化，运行记录落 `subagent_runs`，失败隔离且可取消。
4. **质量收尾（45s）**：双实现契约测试 66×2 全绿，全量回归覆盖 606 条 Python 测试、56 条 Node 契约测试和 20 条确定性 Chromium 真浏览器 E2E 测试（可通过 `scripts/run-tests.ps1` 一键验收），另有 `scripts/run-live-e2e.ps1` 可直连真实模型 API 进行真浏览器端到端实测。

### 可能的提问与回答

| 问题 | 回答要点 |
|---|---|
| 为什么不用 LangChain / LangGraph 等现成框架？ | 课程重点是理解并自研 Agent Harness 的核心控制面（状态机、审批 CAS、崩溃恢复、补偿回滚、上下文预算与前缀缓存）；自研端口也让四人可解耦并行、用契约测试验收。 |
| 为什么代码里同时有 `TurnEngine` 和 `WebTurnEngine`？ | `TurnEngine` + `container.py` 是标准异步端口实现，验证六边形依赖倒置和全端口装配；`WebTurnEngine` 适配本机浏览器同步工作流、线程级 SSE 流、三档权限与附件快照。两者共享同一套 SQLite V3 `SqliteStore`、`BudgetedContext`、`ProjectContextCache`、`DelegationPolicy` 和 `WorkspaceClaims`，底层事实与安全边界完全一致。 |
| 为什么有两个 provider 目录（`provider/` 和 `provider_adapters/`）？ | `app/core/provider/` 是给标准异步端口和容器用的精简适配层（输出标准 `ModelResponse`）；`app/core/provider_adapters/` 是给 Web 和 SQLite V3 执行历史用的增强适配层，额外解析 `UsageCounters`（含缓存/推理 token）写入 `model_calls`。 |
| `container.py` 的 `build_default_container()` 真能跑起来吗？ | 可以。`tests/test_default_container_integration.py` 不做任何 monkeypatch，直接调用 `build_default_container()` 装配 A/B/C/D 全部 9 个真实组件，完整跑通读文件、写文件审批挂起、批准落审计、恢复写入、凭据回滚、SSE 订阅和子代理落库。 |
| 为什么审批不阻塞等待而是两段式？ | 审批可能跨 HTTP 请求甚至跨服务重启。挂起时同事务写 `approvals` 并返回 `waiting_approval`；审批决策只记状态与审计；恢复时靠条件 UPDATE `claim_tool_call` CAS 保证恰好执行一次。 |
| 崩溃重启后如果工具已经派发但没结果怎么处理？ | `load_open_turn` 与写补偿对账会把它判为 `UNKNOWN`（若写前指纹未变则判 `not_applied`），绝不自动重放有副作用的操作，防止重复写入或重复执行命令。 |
| 子代理能写文件吗？会不会绕过权限或互相踩文件？ | 子代理默认与主会话权限同步，可以继承父轮启用的写工具，但**无法绕过审批**：写操作复用父轮同一审批队列，无审批通道直接拒绝；禁止递归委派（剔除 `delegate_task`）；同一路径的并发读写由 `WorkspaceClaims` 串行化，且路径严格限制在工作区内。 |
| 写文件回滚怎么防止覆盖用户的外部手动修改？ | 每次写文件返回后端私有凭据（含写前字节与写后 SHA-256/mode/mtime 指纹），回滚预览和执行前都会重新读取文件比对写后指纹，不匹配即报冲突拒绝覆写，且已回滚条目重复回滚会自动跳过。 |
| 事件流（SSE）丢了或刷新浏览器会丢数据吗？ | 不会。SSE 事件只是视图，所有状态、消息、工具调用、审批、审计、检查点和子代理结果都先落 SQLite；刷新或重连直接从 REST/SQLite 恢复权威状态。 |
| 如何一键复现所有演示和验收测试？ | 启动服务：`uv run python -m app.web --workspace <目录> --offline`（省略 `--offline` 连真实模型）；一键验收：`powershell -NoProfile -File scripts/run-tests.ps1`。 |
