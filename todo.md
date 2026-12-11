# Toy Harness SQLite V2 开发清单

基线为 `origin/sqlite` 的 `8aa32bd`。成员 C 负责存储、上下文和查询接口。目标是让用户在刷新页面或重启程序后，能查到每轮任务在哪个目录执行、发生过什么、消耗了多少 Token，以及当时保留了哪些用户要求。

现有九张表见 [schema.sql](schema.sql)。计划新增六张业务表和六个查询视图。按下列顺序实施，完成每项时记录对应的测试或演示证据。P0 先打通主流程，P1 补齐追溯与展示。

## 当前交付范围与复验

本轮优先实现轮次、模型用量与事件回放。带勾项目已有实现或验证记录。旧库可推导的轮次标记为 inferred，升级前的模型用量与精确事件顺序保持未知。尚未接入的工作区切换、上下文快照、完整网页交互等继续保留在清单中。

- [x] 主循环新任务、暂停、审批恢复、中断重试和完成都保留轮次身份。已验证十轮任务、并发提交和事务回滚。
- [x] 通过 HTTP 历史接口和 SSE 验证分页回放、断线续读及同消息多事件。浏览器页面联调另计。
- [x] 旧版九表数据库实测，含 10,000 条 4 KiB 消息，升级耗时 0.463 秒，库文件约 45.71 MiB。在本机通过进程内 HTTP 请求读取末尾 100 条消息，五次耗时 13.68–20.53 毫秒，不含浏览器和网络传输。

从仓库根目录运行 `.venv/bin/pytest tests/test_run_history.py -q` 复验。运行 `.venv/bin/python -m uvicorn app.web.history:create_history_app --factory --host 127.0.0.1 --port 8081` 启动独立历史查询服务，在 http://127.0.0.1:8081/docs 查看接口。已有 Web 应用可用 `app.include_router(history_router(store))` 挂载 [history_router](app/web/history.py)。

从 GET /api/sessions 选择会话，以下路径均接在 /api/sessions/{session_id} 后。

| 路径 | 用途 |
| --- | --- |
| /turns、/turns/{turn_id}/steps | 轮次和执行步骤，轮次按 after_turn_no 翻页 |
| /usage、/model-calls?turn_id=… | 已知用量合计、未知次数和逐次调用，子代理计入一次。SDK 内部未暴露的重试无法拆分 |
| /messages?after_seq=0&limit=100 | 按消息序号读取原文，工具结果隐藏回滚凭据 |
| /events/history?after_event_seq=0&limit=100 | 按事件序号升序补取，保存最后一个 event_seq |
| /events | SSE 的 Last-Event-ID 使用 event_seq，follow=false 时读完即断开。message_seq 仅定位关联消息 |

## 1. P0　升级旧库并保存工作目录

- [x] 在 [数据库初始化入口](app/state/persistence/database.py) 增加版本迁移。识别空库、已有九表的旧库和 V2 库。升级前备份，事务成功后写入 PRAGMA user_version，重复启动保持幂等。
- [ ] 新增 workspaces，保存 id、name、root_path、description、git_remote、settings_json、归档状态及创建、更新、最近打开时间。远端地址去掉凭据。
- [ ] 扩展 sessions，增加 workspace_id、cwd、parent_session_id、origin、agent_preset、default_model、is_pinned、archived_at、last_opened_at 和 settings_json。
- [ ] 提供工作区创建、查询、切换和归档接口。新建会话使用配置里的默认工作区，切换目录仅影响之后发起的轮次。实际执行路径由工具层校验。
- [x] 用旧库副本验证迁移和故障回滚。保留消息、审批、检查点和需求版本，旧数据中无法还原的 cwd、用量和耗时保留 NULL。

## 2. P0　保存轮次、步骤与事件

- [x] 新增 turns，记录会话内轮次号、用户消息、父轮次、工作区、实际 cwd、模型、状态、起止时间、结束原因、错误和需求版本。为 (session_id, turn_no) 建唯一索引，另用部分唯一索引限制每会话至多一个活动轮次。
- [x] 新增 turn_steps，记录 turn_id、step_no、parent_step_id、类型、状态、起止时间和错误。按轮次和步骤号唯一排序。
- [x] 扩展 messages，关联 turn_id、step_id、model_call_id，补充 content_type 和 metadata_json。旧消息按可识别的用户输入边界回填轮次，标明推导来源。
- [ ] 在 [主循环](app/core/loop/agent_loop_engine.py) 接入轮次生命周期。新任务生成 ID，审批、恢复、重试及同轮追加输入沿用原 ID。压缩暂停可恢复，结束时保存原因。
- [x] 新增 session_events，包含 id、session_id、event_seq、message_seq、turn_id、step_id、event_type、工具调用、审批及子代理引用、payload_json、schema_version 和 created_at。
- [x] 在同一写事务中分配会话内递增的 event_seq 并写入事件，建立 (session_id, event_seq) 唯一索引。保留 [AgentEvent.seq](app/common/event/agent_event.py) 的消息锚点语义，允许多个事件共享同一锚点。
- [ ] 覆盖改名、目录切换、轮次、模型、工具、审批、压缩、子代理、检查点和恢复事件。大段正文引用原表，详情脱敏。提交后推送 SSE，断线后从最后确认的 event_seq 补读并去重。

## 3. P0　记录每次模型调用及上下文

- [x] 新增 model_calls，关联会话、轮次、步骤和可选子代理，记录实际 provider、model、request_id、attempt_no、起止时间、状态、结束原因和错误。
- [x] 扩展 [模型响应协议](app/common/api/llm_provider.py) 和三个供应商适配器。分列保存输入、输出、总量、缓存读写、推理用量和 usage_json。未知值留 NULL，缓存与推理子项避免重复累加。
- [x] 在调用前写入请求记录，成功、失败和可观测重试分别落库。主代理与子代理共用计量逻辑，部分用量未知时标明统计覆盖范围。
- [ ] 新增 context_snapshots，保存预算、预留输出、估算用量、前缀哈希、策略版本、选入和裁剪的消息区间、摘要引用、需求版本、有效 ID、覆盖结果及缺失项。被阻止的请求允许缺少 model_call_id。
- [ ] 扩展 [上下文管理器](app/state/context/manager.py)，输出实际选择的范围与依据。发送前独立核对最终请求中的有效要求 ID、原文和适用范围。缺项或超预算时记录原因并暂停。
- [ ] 扩展 requirement_revisions，记录时间、操作者、变更原因和轮次。任务级规则按稳定轮次关联，兼容旧版以用户消息 ID 标识任务的记录。

## 4. P0 / P1　补齐检查点与执行详情

- [ ] P0　扩展 checkpoints，记录 turn_id、workspace_id、cwd、next_phase、requirements_version 和 event_seq。快照保存待处理调用和摘要覆盖范围。结果、对应检查点和事件同事务提交。
- [ ] P0　扩展 tool_calls 和 observations，保存轮次、步骤、实际目录、起止时间、耗时、风险等级、结构化错误、退出码、输出类型和截断标记。保留补偿凭据。
- [ ] P1　扩展 approvals 和 audit_logs，保存轮次、步骤、策略快照、决策理由、风险等级、过期时间、资源引用和处理结果。记录策略变更事件。
- [ ] P1　扩展 subagent_runs，保存父轮次、触发调用、代理名称、供应商、模型、结束时间和错误，按关联的 model_calls 汇总用量。

## 5. P1　给前端提供稳定查询接口

- [ ] v_session_overview 支持按工作区、置顶、归档和最近活动查询会话。
- [x] v_turn_history 提供轮次状态、目录、起止时间、耗时与结束原因。
- [x] v_session_usage 汇总模型调用次数、用量和缓存统计。先按调用聚合，避免关联多条工具记录后重复计数。
- [ ] v_tool_history 提供工具参数、结果、审批、错误和耗时。
- [x] v_subagent_overview 提供父子关联、运行状态和用量。
- [ ] v_context_history 提供预算、摘要来源、约束版本与覆盖检查结果。
- [ ] 在 Python 查询层提供上述六类读取方法、消息搜索、按消息序号分页及 list_events(session_id, after_event_seq, limit)。给 D 提供字段样例和空值约定。

## 6. 验收与交付

- [ ] 连续发送十个任务产生十个轮次。并发发送两个任务仅一个进入执行。切换工作目录后，旧轮次保留原目录。
- [ ] 在等待审批、已派发未保存结果、结果已保存三个位置分别重启。验证原审批和轮次 ID、UNKNOWN 停止重放、已完成结果复用。
- [ ] 模拟事务中途失败及提交后 SSE 发送前中断。验证业务记录与事件同时回滚，重连后按序补齐，刷新页面可还原时间线。
- [x] 对同轮多次模型请求、重试、子代理和缺失用量分别核账。重启前后汇总一致。
- [ ] 小预算连续压缩两次，检查第一轮约束、旧文件引用、近期重复日志、用户修订与未审阅原文。注入缺失约束，验证模型调用次数为零且能查到失败快照。
- [x] 在一万条消息中分页取一百条，记录演示机耗时和数据库大小。非模型接口目标为一秒内返回。
- [ ] 运行下列回归命令，并补充迁移、并发、事件回放、用量和上下文快照的 V2 集成测试。记录提交号、通过数、跳过原因和剩余问题。

```sh
uv sync --locked
uv run --no-sync pytest tests/contracts -q -rs
uv run --no-sync pytest -q -rs
```

相关文档：[成员 C 验收目标](docs/member-c-goals.md) · [现有执行步骤](docs/member-c-execution.md) · [DSH SQLite 参考结构](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d/packages/session/session-persistence-sqlite/resources/sql/schema/v3.sql)
