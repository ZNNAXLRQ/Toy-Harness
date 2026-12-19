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

该入口监听 `127.0.0.1:8080`（可用 `--port` 修改）。省略 `--offline` 时，沿用 CLI Provider 的 `OPENAI_API_KEY` 和 `BASE_URL` 环境变量或仓库根目录 `.env`；可用 `--provider-env-file` 指向另一份受管理配置文件（自动化用它在临时目录里隔离模型配置，避免读写检出中的 `.env`）。会话、轮次、消息、工具事件、审批审计、子代理结果和模型用量写入 SQLite；`--database` 指定状态文件，省略时使用配置里的 `database.path`（默认 `./data/harness.db`），同一路径在服务重启后仍可查询历史。`--offline` 使用每轮新建的 FakeProvider，执行一次真实的工作区列表读取并返回脚本化回复，不访问模型服务。不要把仓库根目录、存有凭据的目录或非信任方可修改的目录作为工作区；读取和脱敏不等于操作系统隔离。不要将入口代理暴露到公网。

在浏览器打开 `http://127.0.0.1:8080/`；服务会跳转到 `/html/index.html`。也可直接打开其他页面地址；Web 服务不可用时页面报错，不切换到其他运行模式。

 Web 模式已接入聊天、最近一次请求的事件摘要、工具目录、审批队列、审批审计、后台子代理和设置页的公开运行能力。每次发送只提交当前问题，模型不会收到前几轮；新会话的显示历史以服务端 SQLite 为准，浏览器只把本标签页的旧记录当作显示缓存。服务端持久化会话、轮次、消息、工具事件、审批审计、子代理结果和实测模型用量，浏览器通过会话/历史 API 在刷新、另一个标签页或服务重启后读取；聊天输入仍只提交本轮问题，不自动重放旧轮次。每个会话在首次非空请求受理时创建，并在创建时固定后端验证过的工作区目录；父轮与子代理都使用该目录。服务重启时按存储契约处理未完成轮：已派发但无观察结果的副作用工具标记为 `unknown`，待审批记录过期并写审计，无法续跑的会话显示为失败/不可续跑，绝不自动重派。设置页通过同源本机 API 读固定项目 `.env` 的管理键，不显示或写入密钥到浏览器存储；显式进程变量覆盖时保存不会覆盖进程变量。工作区登记、改名和默认值写 SQLite 工作区表，设置页与侧栏读取同一份记录。

聊天输入区在 textarea 下方提供原创胶囊工具栏：添加附件、当前工作区、当前模型、当前权限与发送。附件只随本轮显式发送，优先接受文本/代码；当前 Web Provider 只发送文本消息，媒体附件会被拒绝并说明原因，不会外连、不会写入工作区。附件名只作为显示标签，内容以用户消息中的资料块提交，并明确标注不是系统指令；未发送的附件可移除；文件读取与校验完成前发送按钮和附件入口保持禁用、Enter 也不提交，避免本轮快照漏掉刚选择的文件；请求失败（包括服务端返回的失败终帧）会保留草稿、把附件恢复为待发送状态，并保留失败轮的错误与事件，下一次显式提交沿用这份草稿快照；审批续跑沿用本轮快照。模型与权限都在发送前选择：请求只提交服务端稳定 profile ID，服务端在轮次开始时一次性锁定实际 provider/model 与连接（规范 endpoint、凭据），审批续跑、本轮子代理都沿用同一快照，中途修改设置只影响下一轮；选择不会携带密钥或任意端点，子代理不能自行升级权限。权限由服务端执行，而不是仅靠界面：只读（默认）读取直接执行、写入等已开放操作需要审批；工作区内放权只释放规范化后位于工作区内的操作；完全权限只覆盖本轮已启用且处于服务端授权范围内的工具，命令、Python 和网络工具需服务端开放并逐次审批。当前 Web 只授权启动参数指定的工作区根目录，没有额外授权目录，区外路径始终拒绝（包括符号链接越界），界面会如实显示这一点。

- `GET /api/runtime` 返回 Provider 模式及单轮、只读、事件随结果返回的能力，并声明 `approval_queue`、`approval_resume`、`audit`、`subagents`、`subagent_write`、`subagent_background`、`model_profiles`；同时返回三档 `permissions`、路径授权范围（`authorization`：仅工作区根目录、区外一律拒绝、无额外目录）和附件上限（`attachments`：数量/单件/总大小、媒体类型为空）。`GET /api/tools` 从实际注册表返回工具 `schema`、`enabled`、`selectable` 和 `delegatable`，并列出可选但默认关闭的 `delegate_task`。默认只有 `read_file`、`list_files` 可执行；显式选择 `write_file` 时它在只读权限下仍是审批工具，未批准前不会派发。`delegate_task` 只能在显式启用后由模型调用；子代理默认继承父轮本轮启用的所有执行工具（包括搜索、服务端开放的命令、Python、网络及扩展），可用 `tools` 指定子集，不能请求父轮未启用的工具或递归委派。子代理沿用父轮的工作区、模型和权限选择，不能自行切档；其 `write_file` 在只读权限下复用同一审批队列：批准后只派发一次，拒绝不派发，目标路径必须规范化到工作区内。
- `POST /api/runs` 仅接受 `application/json` 和 `{"prompt":"…"}`（去掉首尾空白后 1–8192 字符），可选 `tools`（请求级工具范围）、`session_id`、`profile_id`（服务端稳定模型配置 ID）、`permission`（`read_only` | `workspace_write` | `full_access`，缺省 `read_only`）、`attachments`（`{"name","media_type","content"}` 数组）和 `workspace_id`（首次创建会话时选择已登记工作区；服务端仍校验实际目录并固定下来）。不接受查询参数、工作区路径覆盖、密钥、模型端点或每轮模型覆盖。附件在服务端再次校验名称、内容、类型、数量与大小；路径式名称、媒体类型、二进制/空内容和超限都会被拒绝（422 稳定错误代码），文件名从不参与路径解析，内容也不会写入工作区。浏览器请求限同源；本机命令行客户端可不发送 `Origin`。
- 每轮返回 `result`（运行 ID、成败、最终答复、统计及错误代码）、本轮已产生的脱敏 `events` 摘要、锁定的 `model`（`profile_id`/`model`/`provider`）、`permission` 和脱敏附件元数据；不包含原始历史、工具输入输出或内部诊断。需要审批时以 `run_status="waiting_approval"`、`result.error="approval_required"` 和 `pending_approval` 暂停，本轮不执行工具；决定后调用 `POST /api/runs/{run_id}/resume` 继续同一轮，续跑请求只接受 `approval_id`，不能改权限或模型。出错时只提供稳定代码：`tool_denied`（403）、`run_failed`（502）随本轮结果返回；校验失败（422）、Provider 初始化失败（503）和入口内部失败（500）等在未能返回轮次结果时只提供顶层 `error`。
- 模型配置：`GET /api/model-profiles` 返回默认项和额外配置（只含 `id`、显示名称、模型标识、provider、服务端 Base URL 与 `default`）；`POST /api/model-profiles` 添加，`PUT /api/model-profiles/{profile_id}` 编辑，`DELETE /api/model-profiles/{profile_id}` 删除非默认项；写入需要同源 `Origin`，且不接受 Base URL 或密钥字段。已有单条 `.env` 配置自动成为稳定的 `default` 项；额外配置保存在受管理的 `MODEL_PROFILES` 键中，进程内不写 SQLite。离线模式使用 FakeProvider，自定义模型名只用于显示和选择，不会外连；真实模式仍使用服务端密钥创建连接。配置写入只在下一个 Web 轮次生效：已启动的轮次（含审批续跑和该轮子代理）继续使用开始时的连接快照。
- 审批：`GET /api/approvals?pending=1`、`GET /api/sessions/{session_id}/approvals?pending=1`、`POST /api/sessions/{session_id}/approvals/{approval_id}`（`{"decision":"approved"|"denied","actor":"…"}`）只记录决定与审计；继续执行仍走 `POST /api/runs/{run_id}/resume`（或会话级 `POST /api/sessions/{session_id}/resume`）。同一调用只有一个审批记录，重复决定或并发继续返回 409，批准后的工具只派发一次，拒绝不派发。`GET /api/audit` 和 `/api/runs/{run_id}/resume/stream` 分别提供审计查询与增量继续。
- 子代理：`delegate_task` 立即返回并在后台线程执行，父轮继续；父轮 SSE 与最终结果会带上 `subagent_started`、`subagent_waiting_approval`、`subagent_finished`（含运行 ID、状态、摘要、真实 token/步数）以及 `subagents` 汇总；`GET /api/subagents`、`GET /api/sessions/{session_id}/subagents`、`GET /api/runs/{run_id}/subagents` 和 `GET /api/subagents/{run_id}` 查询运行、终态、授权工具、审批状态与结果，`POST /api/subagents/{run_id}/cancel`（JSON `{}`）请求取消。独立分支可真实并发；父轮与子代理对同一规范化工作区路径的读写由服务端路径声明串行化（递归目录读取声明整棵子树，子树内的写入必须等读取释放），未知/越界目标直接拒绝，冲突等待超时则交还父轮。子代理写入等待审批时父轮仍返回，批准后只派发一次；取消或审批超时会把待审批记录原子地转为 `cancelled` / `expired` 并写审计，之后迟到的决定返回 409，写入不会派发；越界工具、父轮未启用的工具、递归委派和越界路径都会被拒绝。每次运行有独立上下文与迭代上限，不再有固定 4000-token 中止；失败不会拖垮父轮。父轮在每次模型请求前汇合已完成结果；若子代理恰好在父模型生成答案期间完成，收尾会再做一次有界汇合（不含等待人工审批的运行），有剩余迭代预算时用同一批已派发调用再请求一次父模型，让最终回答包含该结果。子代理结果与实测模型用量写入 SQLite；后台线程本身仍是进程内资源，服务重启时未完成的运行按存储契约标记为失败，不会自动重派。委派原则：目标明确、可独立验收且不阻塞主线的子任务才委派；存在上下游依赖、共享可变目标或主线立即需要的工作留给主代理或按依赖顺序执行，不因父轮继续或刷新重复派发同一子任务。
- 历史：`GET /api/sessions`（可选 `workspace_id`、`limit`）列出服务端会话；`GET /api/sessions/{id}` 返回会话、轮次、消息、工具调用、事件、用量、审批/审计和子代理；`PATCH /api/sessions/{id}`（或 `POST /api/sessions/{id}/rename`）改名；`GET /api/sessions/{id}/messages?after_seq=&limit=`、`/tool-calls`、`/turns`、`/usage` 和 `/events/history?after_event_seq=&limit=` 复用持久化消息/事件游标分页，响应带 `next_cursor` 与 `has_more`。所有公开文本都经过 Web 脱敏；工具调用 id 在存储中按轮次命名空间化，API 仍返回模型/SSE 使用的原 id。
- 工作区：`GET /api/workspaces` 按默认、名称和目录列出 SQLite 工作区，并在每项内返回其会话；`POST /api/workspaces`（JSON `{"path":"alpha","name":"可选显示名"}`）登记启动根目录内已存在的规范目录，重复登记复用原记录；`PATCH /api/workspaces/{id}`（`{"name":"新名称"}`）改名；`POST /api/workspaces/{id}/default`（JSON `{}`）设默认，`DELETE /api/workspaces/{id}/default` 清除。目录必须在启动根目录内，符号链接越界、区外路径和文件会被拒绝（422 `invalid_workspace`）；缺失记录返回 404，失效目录设默认返回 409 `workspace_unavailable`。默认值只影响之后创建的新会话；已有会话的 `cwd` 不变，历史仍可查询。首次运行可在 `POST /api/runs` 或 `/api/runs/stream` 提交 `workspace_id`。
- 离线模式默认脚本只列目录；在工具页显式启用 `write_file` 后，离线脚本会先请求写入 `approval-demo.txt`，用于验证真实的挂起、批准/拒绝、继续和审计流程。显式启用 `delegate_task` 后，离线脚本会发起一次后台只读委派（子代理列出工作区），父轮收到并展示子代理摘要。

```powershell
Invoke-RestMethod http://127.0.0.1:8080/api/runs -Method Post -ContentType application/json -Body '{"prompt":"List my workspace"}'
```

## SQLite V3 与执行历史

Web 已选择性接入 `origin/sqlite` 的 `3da5c63`。启动时，已有旧库会先在同目录生成 `*.pre-v3.bak`，再在事务内补齐表、列和索引。升级前请关闭仍在使用同一文件的旧版服务。旧版服务无法直接打开升级后的数据库。需要退回时，停服并把备份复制到新文件，用旧版服务的 `--database` 指向该副本。备份包含会话数据，应按原数据库的权限保管。

- 新会话可选工作区。会话创建后目录保持固定，默认项只影响以后新建的会话。
- 打开会话详情的“上下文与版本信息”，可查看最近一次主代理请求的预算、需求版本和检查结果。新请求记录消息范围、摘要关联和前缀哈希。旧请求无法重建的字段保留为空。
- 已确认的需求沿用存储层的版本记录。缺失有效要求或受保护内容超过预算时，中止本轮并保存原因，不调用模型。没有新增需求编辑界面。
- `GET /api/sessions/overview` 返回会话概览。会话路径 `/api/sessions/{session_id}` 下新增 `/contexts`、`/requirements?version=1`、`/model-calls`、`/turns/{turn_id}/steps` 和 `/tools`。上下文、模型调用、工具调用、审批和事件历史支持 `turn_id` 筛选。子代理工具执行可在事件历史按 `subagent_run_id` 识别。

## Web UI

从仓库根目录运行：

```powershell
python -m http.server 8765 --bind 127.0.0.1 --directory static
```

在浏览器打开 `http://127.0.0.1:8080/`，也可直接打开下表中的任意页面。页面通过同源 Web API 读取真实运行状态；不要使用仅提供静态文件的服务器访问这些页面。

九个页面各自只直接加载同名 CSS，由页样式导入 `static/css/sidebar.css`。外部模块从同一静态服务器加载 `static/html/sidebar.html`，挂载后才初始化会话导航；该文件只是片段，不是第十个页面。请通过上述 HTTP 地址打开页面，不要直接双击 HTML 文件。

侧栏按标题、新建会话、工作区、会话历史和页面跳转排列，底部设置入口用于管理本机配置。工作区标题下的搜索框之后是服务端会话列表：每个已登记工作区一组，显示该目录的会话；本标签页里不属于服务端记录的旧会话单独归入「旧标签历史」。会话历史填满视口分配给侧栏的剩余高度；会话增减不会移动底部链接，超出的会话只在列表内滚动。视口太矮时，侧栏也可整体滚动，仍可用 Tab 到达各个入口。点击会话直接打开其聊天链接；在会话详情页，同一历史栏会切换到该会话的详情而不离开详情页。跨页链接保留当前会话，浏览器前进／后退也按链接恢复会话。新建会话会打开空白对话，不会代发消息。

新会话的显示历史来自服务端 SQLite：刷新、新标签页或服务重启后，聊天与操作队列从会话/历史 API 恢复轮次、事件和实际目录，不依赖浏览器缓存。浏览器仍用 `sessionStorage` 保存本标签页的旧记录作为显示缓存；这些旧记录永远不会被隐式上传，也不会写回或覆盖服务端。侧栏把它们放在「旧标签历史」组，详情页明确标注「仅本标签页」；若继续发送，服务端只收到当前问题，本标签页仍显示旧记录的标题作为显示缓存，另一个标签页看到的是服务端自己的记录。首次打开聊天页不会创建空会话；只有发送非空消息时才在服务端创建会话并保存首轮内容。服务端按首条非空用户消息生成确定性的简短名称，不发起模型请求；手动重命名通过 `PATCH /api/sessions/{id}` 写入 SQLite，刷新和后续轮次都不会覆盖。工作区由服务端登记：设置页可登记启动根目录内的目录、改名、设默认和清除默认；侧栏与聊天页工作区下拉读取同一份记录，默认值真实决定新会话目录，而会话创建后 `cwd` 由服务端固定、不会随默认值改变。首次运行可显式选择工作区并随请求提交 `workspace_id`；继续轮次不接受工作区覆盖。未发送的草稿和筛选器不跨页保存。

| 页面路径（相对于静态服务器） | 数据对应（参考 `4ad52fd`） |
| --- | --- |
| `/html/index.html` | `StateStore` 消息、`LLMProvider.ModelResponse`、`AgentLoop.TurnOutcome`、`EventPublisher.AgentEvent` |
| `/html/approvals.html` | `ApprovalService.ApprovalRequest` 与决定、对应工具调用 |
| `/html/sessions.html` | `StateStore.SessionView` 的服务端对应：会话详情、服务端名称、工作区与实际目录 |
| `/html/checkpoints.html` | `RollbackService.Checkpoint`/`RollbackResult`、可补偿调用状态 |
| `/html/subagents.html` | `SubagentScheduler.SubagentTask`/`SubagentResult`，含授权工具、审批状态与真实用量 |
| `/html/tools.html` | `ToolRegistry.schemas` 的函数 Schema，只读 |
| `/html/audit.html` | `AuditService.AuditEntry`，支持按会话范围与动作筛选 |
| `/html/context.html` | `ContextManager.PreparedContext`、`AgentsMdLoader.AgentsDocument`、`StateStore.TurnState`；Web 中仅保留跳转到会话详情 |
| `/html/settings.html` | 本机 Provider 管理键、可选模型配置与运行环境能力；密钥仅显示存在标识 |

审批页、审计页和子代理页读取真实队列、决定与运行记录。上下文旧地址仍跳转到会话详情。工具目录来自实际注册表并包含 `delegate_task`，并标出哪些工具可委派给后台子代理。子代理页显示父轮、授权工具、审批状态、真实 token/步数用量和结果，不再把所有任务标为只读。会话详情与设置页显示当前会话的 ID、名称、名称来源、轮次和实际目录，并支持把名称写回服务端；设置页的运行环境面板还提供工作区登记、改名、设默认与清除默认。旧标签历史只在详情页显示「仅本标签页」，任何页面都不会把它的轮次提交给服务端。

从侧栏或会话详情打开「检查点与回滚」（旧地址 `/html/checkpoints.html` 仍可用）。该页按当前服务端会话列出写入前的自动检查点和手动检查点。选择检查点可预览逆序补偿范围、文件目标及冲突；只有明确确认后才会尝试恢复真实工作区文件。冲突不会覆盖外部修改，部分失败不会撤销已经成功的补偿，聊天记录保持不变。检查点和回滚审计保存在 SQLite，服务重启后仍可从聊天的历史操作、操作队列和审计日志打开对应记录。

对于已记录差异的文件，点「查看写入差异」可对照写入前后的行号和内容。这份差异随检查点保存在 SQLite，回滚不会覆盖它。

点击侧栏设置入口进入配置页，用左右方向键或 Home / End 切换「模型配置」和「运行环境」，Tab 进入当前面板。窄窗口下侧栏导航和聊天/事件改为纵向布局。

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

浏览器验收另需 Node.js 22+ 和本机 Chromium 系浏览器。运行同一命令即可：用例会与验收入口一样自动发现 Chrome、Edge 或 Chromium（Windows、macOS、Linux 的常用安装位置），也可用 `TOY_HARNESS_BROWSER` 指定其他可执行文件；显式指定的路径必须存在。浏览器用例会启动独立的离线 Web 服务，并用 `--provider-env-file` 指向该进程临时目录里的受管理配置文件：模型配置的添加/编辑/删除只影响临时文件，既不会读写检出中的 `.env`，也不会按名称前缀删除用户已存在的配置；用例只清理自己按稳定 profile ID 创建的那一条。工作树缺少 `.venv` 时会先按 `uv.lock` 执行一次 `uv sync --locked`。找不到浏览器时用例会以明确错误失败并提示设置 `TOY_HARNESS_BROWSER`，不会静默跳过。

阶段验收也可在 Windows 工作树根目录运行以下入口。它一次性完成浏览器探测、锁定依赖同步和 Node / Python 测试，不要求预先存在或手工指定解释器路径：

```powershell
powershell -NoProfile -File scripts/run-tests.ps1
```

等价命令：`uv sync --locked`、`node --test tests/web-ui tests/test_chat_modules.mjs tests/test_operation_model.mjs`、`uv run --no-sync pytest -q -ra`。

`scripts/run-acceptance.ps1` 与之一致地执行严格检查，只向标准输出和标准错误写日志，不在工作树中生成或覆盖被跟踪文件。需要留档时用进程级重定向把整次运行写到仓库之外，再查看退出码：

```powershell
$log = Join-Path $env:TEMP 'toy-harness-acceptance.log'
$process = Start-Process powershell -ArgumentList '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', '.\scripts\run-acceptance.ps1' -RedirectStandardOutput $log -RedirectStandardError "$log.err" -PassThru -Wait
$process.ExitCode   # 0 表示通过；运行前后 git status --porcelain 都应无输出
```
