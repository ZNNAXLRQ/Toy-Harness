# 成员 C · SQLite V3 开发与验收清单

目标是让用户刷新页面或重启后，能查清每次任务在哪里运行、执行了哪些操作、花费多少 Token，以及压缩后哪些要求仍然生效。

截图基线为 `8aa32bd`。V2（`1d6f898`）已交付轮次、步骤、逐次用量、事件回放和迁移。本轮补齐工作区、上下文快照及执行详情，最终有 **15 张业务表、6 个查询视图**。字段定义见 [schema.sql](schema.sql)，参考 [DSH 的 SQLite 结构](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d/packages/session/session-persistence-sqlite/resources/sql/schema/v3.sql)。

勾选项表示本分支已实现。最后一节列出完整应用仍需验证的部分。

## 1. 会话与工作区

- [x] 在 [目录管理模块](app/state/persistence/catalog.py) 注册、列出、归档工作区。保存名称、根目录、说明、去凭据的 Git 地址、设置和时间。拒绝越界路径和切入已归档目录。
- [x] [会话存储](app/state/persistence/store.py) 保存工作区、cwd、来源、父会话、代理预设、默认模型、置顶和归档信息。记录改名、目录切换、审批策略变化。
- [x] 新轮次固定执行目录。主工具、子代理和项目指令按目录加载。审批中切换工作区后重启，恢复时读到旧目录的同名文件，下一轮读到新文件。

## 2. 轮次与步骤

- [x] [主循环](app/core/loop/agent_loop_engine.py) 分配稳定的 turn_id，保存用户消息、会话内轮次号、目录、需求版本、模型、状态、起止时间及结束原因。并发提交只允许一个活动轮次。
- [x] [执行历史](app/state/persistence/history.py) 按 step_no 关联上下文、模型、工具、审批。等待审批、预算暂停、恢复和中断重试沿用原轮次。结果未知的工具调用停止自动重放。
- [x] 验证连续十轮、并发提交、事务回滚、重启恢复及同轮多次模型请求。

## 3. 模型调用与用量

- [x] [统一计量入口](app/core/model_tracking.py) 在请求前创建 model_calls，记录供应商、模型、请求 ID、尝试次数、轮次、步骤、子任务、起止时间、错误及结束原因。
- [x] 保存输入、输出、总量、缓存读写及推理用量。按调用汇总主代理和子代理，缓存与推理子项不重复累加。未返回的值保留 NULL，使用 unknown_calls 标明总量未知的调用数。仅能追踪适配器对外暴露的重试。

## 4. 工具与审批

- [x] 工具请求、派发、结果和审批分别产生事件。按轮次查询参数、目录、执行状态、耗时、错误码、错误内容、退出码和截断标记。回滚凭据保留在存储层，消息与工具结果接口隐藏凭据。
- [x] 审批保存当时策略、风险等级、可选过期时间、决定人、时间和理由。决定与审计记录同事务提交。验证 always 策略触发审批，切回 default 后旧审批仍保留原策略。
- [x] 验证失败工具返回的结构化错误、退出码和截断标记可以读回。

## 5. 子代理

- [x] [子代理调度器](app/core/subagent/default_subagent_scheduler.py) 记录父轮次、触发调用、代理名、任务描述、目录、供应商、模型、结果、结束时间和失败信息。
- [x] 子任务开始、工具执行、模型请求和结束事件可通过 subagent_run_id 串联。验证子任务可独立核算用量，会话合计只计一次。子代理使用独立上下文，单独记录消息数量。

## 6. 上下文与检查点

- [x] [上下文管理器](app/state/context/manager.py) 优先保留生效约束、未审阅用户原文、当前任务及明确引用的文件相关记录。按完整工具调用与结果分组，用剩余预算选入近期内容。其余历史保留在数据库中。
- [x] [发送前核对](app/core/context_history.py) 对比已确认要求的 ID、原文、范围和状态。会话要求跨轮生效，任务要求按轮次匹配，兼容旧用户消息 ID。记录修订人、原因和版本。未审阅内容保留原文，关键约束由用户审阅确认。
- [x] context_snapshots 记录预算、预留输出、估算用量、前缀哈希、选入与裁剪区间、选择依据、摘要引用及是否送入模型、约束版本和检查结果。区间为闭区间，序号来自 messages.seq。
- [x] 缺失约束或受保护内容超预算时暂停，保留失败原因，禁止发送。验证连续两次压缩后早期约束及旧文件引用仍可追溯。故意移除要求时模型请求数为零，恢复后重新核对。
- [x] 检查点关联轮次、工作区、目录、事件游标、需求版本与主代理快照。自动检查点保存后续阶段、待处理调用和摘要范围。手动检查点可定位已结束轮次。

## 7. 前端查询与时间线回放

- [x] session_events 在写事务内分配会话内递增的 event_seq。大段正文和工具结果通过关联 ID 读取。message_seq 仅定位消息，同一条消息可产生多个事件。
- [x] 六个查询视图覆盖会话概览、轮次、用量、工具、子代理、上下文。概览提供最近活动、工具次数、累计 Token 和最近轮次状态。搜索返回匹配消息的位置。
- [x] 用 [历史路由](app/web/history.py) 验证 HTTP 分页和 SSE 断线续读。Chrome 临时测试页刷新前后 16 条事件一致，用倒数第二条的游标重连只收到最后一条。

以下路径相对于 `/api/sessions`，其中 `{sid}` 是会话 ID。

| GET 路径 | 读取方式 |
| --- | --- |
| /workspaces、/overview、/search?q=文件名 | 工作区、可按 workspace_id 与 archived 筛选的会话、消息位置 |
| /{sid}/turns、/{sid}/turns/{turn_id}/steps | 按 after_turn_no 分页，再按轮次读取步骤 |
| /{sid}/usage、/{sid}/model-calls | 统计与明细，明细可传 turn_id |
| /{sid}/tools、/{sid}/approvals、/{sid}/audits、/{sid}/subagents | 工具与审批可传 turn_id，审计与子任务按会话查询 |
| /{sid}/contexts、/{sid}/requirements、/{sid}/checkpoints | 快照可传 turn_id，需求可传 version |
| /{sid}/messages、/{sid}/events/history | 分别传 after_seq、after_event_seq 和 limit，历史事件可按 turn_id 筛选 |
| /{sid}/events | SSE 重连传 Last-Event-ID，值为已处理的 event_seq。follow=false 读完即停 |

独立服务提供只读查询。已有应用可挂载 `history_router(store)`。需要改名、置顶、归档或切换已注册工作区时，在已有访问控制下另挂 `session_edit_router(store)`，使用 `PATCH /api/sessions/{sid}`。注册根目录由本地应用调用 `store.create_workspace(path)`。

## 8. 迁移与复验

- [x] [迁移程序](app/state/persistence/migrations.py) 支持空库、旧九表库和 V2 库。升级前备份，失败回滚，重复初始化保持幂等。旧消息推导的轮次标记 inferred，已存在的轮次和事件保留原 ID。无法恢复的目录、用量及事件顺序不补造。
- [x] 用两个基线的真实建表脚本分别生成 10,000 条 4 KiB 消息。旧九表库升级约 0.43 秒，V2 约 0.12 秒。两库均保留全部消息，通过 SQLite 完整性检查和六视图读取。耗时来自本机临时库。
- [x] [历史回归](tests/test_run_history.py) 和 [V3 集成测试](tests/test_sqlite_v3.py) 覆盖以上关键流程。全量通过 308 项，另有 19 个子测试通过。132 项契约测试已包含在全量结果中。

```sh
uv sync --locked
uv run --no-sync pytest tests/test_run_history.py tests/test_sqlite_v3.py -q
uv run --no-sync pytest tests/contracts -q -rs
uv run --no-sync pytest -q -rs
uv run --no-sync python -m uvicorn app.web.history:create_history_app --factory --host 127.0.0.1 --port 8081
```

## 9. 完整应用联调

- [ ] 合入成员 B 的异步工具注册、审批和审计实现后，用正式启动入口和真实模型重跑跨目录审批流程。本次集成测试使用脚本模型、测试注册表和实际文件读取工具。
- [ ] 成员 D 的正式页面接入后，验证工作区选择、操作队列、刷新恢复、断线补读和 Token 展示。临时测试页已验证接口回放，正式页面尚未验收。
