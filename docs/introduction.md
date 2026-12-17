# Toy Harness 项目总览

**Toy Harness** 是一个基于 Python + FastAPI + SQLite 从零实现的 Agent Harness（智能体运行时框架），旨在完整落地生产级智能体系统的关键控制面能力：

- **可控主循环与三厂商模型适配**：支持 OpenAI、DeepSeek、Claude 及兼容网关，统一请求/响应与错误处理；Web 侧支持多模型 Profile 管理与实测 token 用量统计。
- **权限分级、两段式审批与不可变审计**：默认只读（`read_only`），支持工作区内放权与完全权限；写文件、受控命令、Python 执行与白名单 HTTP 默认受审批保护，审批决策与审计同事务写入 SQLite，CAS 保证批准后的工具恰好执行一次。
- **写前检查点与可证明补偿回滚**：文件写入前自动落检查点与补偿账本，写后保存后端私有快照凭据，支持冲突预览、逆序恢复与防重复回滚。
- **SQLite V3 持久化与安全崩溃恢复**：会话、轮次、消息、工具调用、审批、审计、子代理、模型用量与上下文快照均落库；重启后自动结算在飞副作用为 `unknown`（绝不自动重放），待审批与未派发调用可安全续跑。
- **上下文预算、需求保护与前缀缓存**：支持工作区 `AGENTS.md` 与本地 `SKILL.md` 按会话固化快照（稳定 prefix），按 token 预算裁剪历史且不拆散工具调用对，发模型前校验已确认需求覆盖。
- **后台子代理与工作区路径锁**：支持主轮委派后台并发子代理，与主会话权限与审批策略同步，禁止递归委派，通过路径读写声明锁防止并发写冲突。
- **多页面 Web 工作台**：提供聊天、操作队列、审批队列、会话详情、检查点与回滚、子代理、工具目录、审计日志与设置管理界面，并通过全自动 Python / Node / Chromium 浏览器回归验收。

## 目录结构

```text
Toy-Harness/
├── app/
│   ├── common/          # 行为端口(api)、事件契约(event)、异常(exception)、脱敏(security)
│   ├── core/            # 主循环(loop)、模型适配(provider/provider_adapters)、子代理(subagent)、配置与组合根(config)
│   ├── state/           # SQLite V3 持久化(persistence)、上下文管理(context)、AGENTS.md(agents)、前缀缓存(cache)
│   ├── tools/           # 内置工具、文件搜索、受控扩展、白名单 HTTP、审批、审计、检查点回滚
│   └── web/             # FastAPI REST/SSE 入口(app.web)、运行时、跨重启恢复、历史投影、SseEventPublisher
├── static/              # 原生 HTML/CSS/JS 多页面工作台
├── config/config.yaml   # 运行时配置文件
├── schema.sql           # SQLite V3 数据库结构与聚合视图
├── scripts/             # 一键验收脚本 (run-tests.ps1 / run-acceptance.ps1)
├── tests/               # 契约测试、单元测试、集成测试与 Chromium 真浏览器 E2E 测试
└── docs/                # 项目与架构文档
```

## 快速开始

```powershell
# 1. 安装依赖（需预先安装 uv）
uv sync --locked

# 2. 启动离线演示服务（访问 http://127.0.0.1:8080/）
uv run python -m app.web --workspace "C:\path\to\readable-workspace" --offline

# 3. 运行全量回归测试（含 Node + Chromium 浏览器 E2E + Pytest）
powershell -NoProfile -File scripts/run-tests.ps1
```

## 延伸阅读

- [README.md](../README.md)：完整启动参数、Web API 列表、SQLite V3 升级说明与验收指南
- [docs/architecture.md](architecture.md)：系统分层架构、主循环状态机、子代理落地、组合根装配与答辩口径
- [app/common/api/IMPLEMENTATION_NOTES.md](../app/common/api/IMPLEMENTATION_NOTES.md)：跨模块端口契约与约束清单
