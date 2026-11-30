# Toy Harness


## 环境搭建

前置只需要安装uv,然后拉取项目并安装依赖：

```powershell
git clone https://github.com/ZNNAXLRQ/Toy-Harness.git
cd Toy-Harness
uv sync          # 创建 .venv，按 uv.lock 安装运行依赖与开发依赖
```

`uv run` 会自动使用 `.venv`，不需要手动激活。

## 本机 Harness HTTP 入口

从仓库根目录运行（`--workspace` 必须指向已存在且可供读取的目录）：

```powershell
uv run python -m app.web --workspace "C:\path\to\readable-workspace" --offline
```

使用实际配置的模型时，改为：

```powershell
uv run python -m app.web --workspace "C:\path\to\readable-workspace"
```

该入口监听 `127.0.0.1:8080`（可用 `--port` 修改）。省略 `--offline` 时，沿用 CLI Provider 的 `OPENAI_API_KEY` 和 `BASE_URL` 环境变量或仓库根目录 `.env`；`--offline` 使用每轮新建的 FakeProvider，执行一次真实的工作区列表读取并返回脚本化回复，不访问模型服务。不要把仓库根目录、存有凭据的目录或非信任方可修改的目录作为工作区；读取和脱敏不等于操作系统隔离。不要将入口代理暴露到公网。

在浏览器打开 `http://127.0.0.1:8080/`；服务会跳转到 `/html/index.html?mode=web`。也可给其他页面地址加 `?mode=web` 直接打开，侧栏导航会保留该参数。不带该参数的静态页面仍为独立演示；Web 服务不可用时页面报错，不切换到演示。

 Web 模式已接入聊天、最近一次请求的事件摘要、工具目录和设置页的公开运行能力。每次发送只提交当前问题，模型不会收到前几轮；聊天记录只保留在当前页面内存中，刷新、离开页面或关标签页后不可恢复。审批、会话与恢复、检查点与回滚、子代理、审计日志及上下文页仅保留导航和未接入说明，不展示示例记录或提供模拟操作。设置页仅通过同源本机 API 读写固定项目 `.env` 的管理键，不显示或写入密钥到浏览器存储；显式进程变量覆盖时保存不会覆盖进程变量。

- `GET /api/runtime` 返回 Provider 模式及单轮、只读、事件随结果返回的能力；`GET /api/tools` 从实际注册表返回工具 `schema` 和 `enabled`，只有 `read_file`、`list_files` 可执行。
- `POST /api/runs` 仅接受 `application/json` 和 `{"prompt":"…"}`（去掉首尾空白后 1–8192 字符）；不接受查询参数、工作区覆盖、密钥或模型端点配置。浏览器请求限同源；本机命令行客户端可不发送 `Origin`。
- 每轮返回 `result`（运行 ID、成败、最终答复、统计及错误代码）和本轮已产生的脱敏 `events` 摘要；不包含原始历史、工具输入输出或内部诊断。这不是实时流，也不支持恢复 CLI 或 Web 会话。出错时只提供稳定代码：`tool_denied`（403）、`run_failed`（502）随本轮结果返回；校验失败（422）、Provider 初始化失败（503）和入口内部失败（500）等在未能返回轮次结果时只提供顶层 `error`。

```powershell
Invoke-RestMethod http://127.0.0.1:8080/api/runs -Method Post -ContentType application/json -Body '{"prompt":"List my workspace"}'
```

## Web UI 本地预览（示例模式）

从仓库根目录运行：

```powershell
python -m http.server 8765 --bind 127.0.0.1 --directory static
```

在浏览器打开 `http://127.0.0.1:8765/html/index.html`，也可直接打开下表中的任意页面。`8765` 只提供静态文件；设置页的 `8080` 是 `4ad52fd` 中 `server.port` 的契约默认值，并非本演示监听的端口。无需启动 CLI、安装前端依赖、填写密钥或启动后端。每页的 HTML 和 CSS 同名配对，动态数据与交互由 `static/js/` 的外部模块处理。

九个页面各自只直接加载同名 CSS，由页样式导入 `static/css/sidebar.css`。外部模块从同一静态服务器加载 `static/html/sidebar.html`，挂载后才初始化会话导航；该文件只是片段，不是第十个页面。请通过上述 HTTP 地址打开页面，不要直接双击 HTML 文件。

侧栏按标题、新建会话、工作区、会话历史和页面跳转排列，底部「演示用户」仍通往设置。会话历史填满视口分配给侧栏的剩余高度；会话增减不会移动底部链接，超出的会话只在列表内滚动。视口太矮时，侧栏也可整体滚动，仍可用 Tab 到达各个入口。点击会话直接打开其聊天链接（例如 `/html/index.html?session=session-001`）；跨页链接保留当前会话，浏览器前进／后退也按链接恢复会话。新建会话会打开空白对话，不会代发消息。**工作区是演示适配层的分组，不映射到真实目录或 SQLite 数据库。**

演示使用 `sessionStorage` 保存当前标签页的所选会话、聊天历史、审批和检查点等状态；同源页面间导航或刷新会保留进度，不同会话的数据相互隔离。独立打开的新标签页从种子数据开始，因此只在原标签页新建的会话无法用链接在新标签页恢复；浏览器若在复制标签页或通过 opener 打开时复制初始状态，后续修改也不会互相同步。关闭标签页结束该次演示，或在开发者工具中清除本站的会话存储后刷新以重置。未发送的草稿和筛选器不跨页保存。演示不发起真实业务请求，也不会调用模型、执行工具或修改工作区文件。

| 页面路径（相对于静态服务器） | 数据对应（参考 `4ad52fd`） |
| --- | --- |
| `/html/index.html` | `StateStore` 消息、`LLMProvider.ModelResponse`、`AgentLoop.TurnOutcome`、`EventPublisher.AgentEvent` |
| `/html/approvals.html` | `ApprovalService.ApprovalRequest` 与决定、对应工具调用 |
| `/html/sessions.html` | `StateStore.SessionView`、历史和 `AgentLoop` 恢复入口 |
| `/html/checkpoints.html` | `RollbackService.Checkpoint`/`RollbackResult`、可补偿调用状态 |
| `/html/subagents.html` | `SubagentScheduler.SubagentTask`/`SubagentResult` |
| `/html/tools.html` | `ToolRegistry.schemas` 的函数 Schema，只读 |
| `/html/audit.html` | `AuditService.AuditEntry`，支持按会话范围与动作筛选 |
| `/html/context.html` | `ContextManager.PreparedContext`、`AgentsMdLoader.AgentsDocument`、`StateStore.TurnState` |
| `/html/settings.html` | 本机 Provider 管理键与运行环境能力；密钥仅显示存在标识 |

快速体验：审批、检查点、子代理和审计默认显示「全部会话」，按创建时间倒序；切换到「当前会话」只看正在打开的会话。即使打开的是其他会话，也可在审批页审阅「便笺更新」的请求；批准或拒绝只记录决定，之后再点该行的「恢复演示轮次」。检查点页可以选择该会话的「更新便笺前」做模拟回滚，聊天历史仍保留。「中断恢复示例」可在聊天或上下文页直接继续，无需审批。上下文始终跟随当前会话，工具目录则是全局的。

点击侧栏「演示用户」进入只读设置，用左右方向键或 Home / End 切换「模型配置」和「运行环境」，Tab 进入当前面板。在弹窗中可用 Tab / Shift+Tab 循环焦点、Esc 关闭并返回触发按钮。窄窗口下侧栏导航和聊天/事件改为纵向布局。

定向测试（Node.js 20+，无额外依赖）：

```powershell
node --test tests/web-ui
```

完整回归还包括聊天输入与操作投影的 Node 用例以及 Python 用例，统一走脚本入口 `scripts/run-acceptance.ps1`。脚本会进入自身所在的仓库根目录，依次执行 `uv sync --locked`、上面的 Node 用例和 `uv run --no-sync python -m pytest -q -ra`，任一步失败都以该步的退出码结束：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-acceptance.ps1
```

新建的 git worktree 不需要手工创建 `.venv`：脚本会在当前工作树内按 `uv.lock` 同步依赖，本地与工作流共用这一条命令。

CI 的 Windows 验收作业与工作流阶段测试也调用同一入口。自动化配置里不要再直接执行工作树内 `.venv` 里的 python 解释器：全新检出时它要等脚本同步依赖后才存在，直接调用会以「找不到命令」退出 1。`tests/web-ui/acceptance-entry.test.mjs` 会核对入口脚本、本文档和 CI 配置是否仍然满足这条约定。

浏览器验收另需 Node.js 22+ 和本机 Chromium 系浏览器。将 `TOY_HARNESS_BROWSER` 设为 Chrome、Edge 或 Chromium 的可执行文件绝对路径后运行同一脚本。浏览器用例会启动独立的静态演示和离线 Web 服务；未设置浏览器路径时只跳过浏览器用例，静态契约与服务回归仍会执行。
