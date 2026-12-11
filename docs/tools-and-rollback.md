# Toy Harness 工具与回滚说明

Toy Harness 内置九个工具。CLI 可以向模型提供全部工具，本地 Web 后端开放其中七个文件工具。异步文件写入保存补偿凭据，让调用方能够撤销成功的修改。 [工具定义](../app/tools/schemas.py) · [工具注册器](../app/tools/registry.py) · [Web 后端](../app/web/server.py)

## 内置工具

| 工具 | 参数 | 用途和结果 |
| --- | --- | --- |
| `read_file` | `file_path` | 读取工作区里的 UTF-8 文本，返回文件内容。 |
| `read_file_lines` | `file_path`、可选的 `start_line` 和 `max_lines` | 按从 1 开始的行号读取 UTF-8 片段。默认返回前 50 行，每次最多 100 行。超长行标记为 `clipped`，`has_more` 表示还有后续行。 |
| `list_files` | `directory`，例如 `.` | 递归列出指定目录下的文件和子目录，包括空目录。结果中的路径相对所请求的目录。 |
| `write_file` | `file_path`、`content`、可选的 `expected_version` | 创建文件或替换整份文件内容，必要时创建父目录。提供版本时，写入前校验该版本。传入 `missing` 表示仅在文件不存在时创建。异步入口保存回滚凭据。 |
| `search_text` | `query`、可选的 `directory` 和 `max_results` | 查找区分大小写的单行文本，返回相对工作区的路径、行列和片段。默认最多返回 50 条，跳过二进制、非 UTF-8 和超过 1 MiB 的文件。 |
| `read_file_version` | `file_path` | 一次返回原样的 UTF-8 内容和版本号。文件缺失时返回 `null` 内容和 `missing` 版本。 |
| `replace_text` | `file_path`、`old_text`、`new_text`、`expected_version` | 在指定版本里替换唯一一处原文。版本变化、原文缺失或重复匹配时返回明确错误。异步入口保存回滚凭据。 |
| `execute_command` | `command`，可执行文件和参数分开的非空字符串列表 | 在工作区内启动进程，返回退出码、标准输出和标准错误。参数直接交给进程，无 Shell 展开。 |
| `run_python` | `file_path`、可选的 `args` | 用当前解释器运行工作区内的 Python 文件，支持传参，返回退出码、标准输出和标准错误。 |

文件工具检查路径是否处于工作区内，并拒绝符号链接等重解析路径。进程工具默认超时 15 秒，进程的工作目录设为工作区，实际权限取决于宿主进程。 [内置工具实现](../app/tools/builtin.py) · [工作区路径检查](../app/tools/workspace.py)

## 审批与执行入口

| 入口 | 策略 |
| --- | --- |
| CLI | 只读工具可直接执行。写文件、局部替换、执行命令和运行 Python 默认拒绝，使用 `--interactive-approval` 可在终端逐次批准。这一同步入口没有检查点和回滚命令。 |
| Web | 只读工具可直接执行。`approval` 模式在写入前等待用户批准，`full` 模式允许直接执行 Web 开放的文件工具。真实模型的协作模式下，主 Agent 写入必须提交预期版本。 |
| B 模块异步调用 | 异步注册器执行工具并返回统一结果。编排层负责在派发前使用审批服务，在执行后将完整结果和回滚凭据交给状态层。 |

实现入口见三处代码。 [CLI](../app/main.py) · [Web 服务](../app/web/server.py) · [审批服务](../app/tools/approval.py)

## 多 Agent 如何避免互相覆盖

子 Agent 可以并行搜索、读取和提出建议。它们的模型请求和工具派发都限定为只读工具，实际写入由主 Agent 完成。顾问工具的结果状态会随顾问运行 ID 写入审计。 [协作编排](../app/web/team.py)

共享写入提交 `expected_version`。同一个进程内，不同工具注册器按解析后的文件路径共用一把锁。版本比较、写入和回滚使用同一把锁，等待用户审批时不持锁。A 和 B 基于同一个版本编辑同一文件时，先提交的生效，另一个收到 `version_conflict`，可以重新读取后再提出修改。不同文件使用不同的锁。旧调用仍可提交无版本的 `write_file`，共享写入场景需要版本校验。 [文件锁](../app/tools/workspace.py) · [版本校验](../app/tools/file_write.py)

文件锁覆盖本进程中经过 Harness 文件工具的访问。独立进程或外部程序直接修改文件时，应用内的锁无法约束它们。

客户端可以在 `POST /api/runs` 上带一个 1 至 128 字符的可见 ASCII `Idempotency-Key`。同时或重复提交同一个键且提示词、权限模式、模型和协作开关一致时，服务返回同一个 `run_id`，只启动一轮。如果键相同但任务不同，返回 HTTP 409。键随本地运行记录过期，进程重启后失效。每次运行内仍用工具调用 ID 防止重复派发。 [Web 运行入口](../app/web/server.py)

## 回滚如何恢复文件

**检查点决定撤销范围，回滚凭据记录怎样撤销某次写入。** 检查点标出写入之前的位置。每次异步写入成功后，凭据保存目标路径、写前版本和写后指纹。写前版本记录原始字节、文件权限位和修改时间，新建文件则记录写前无文件。写后指纹由内容哈希、权限位和修改时间组成。原始字节在凭据中以 Base64 保存，凭据留在后端状态中。 [写入与补偿实现](../app/tools/file_write.py) · [工具返回契约](../app/common/api/tool.py)

1. **写入前打点。** 调用方创建检查点，再执行写入。工具在同一目录写好临时文件，然后替换目标，成功后生成回滚凭据。
2. **确定要撤销的调用。** B 模块的 `DefaultRollbackService` 按会话核对检查点。它从检查点之后的工具结果消息中找到有补偿凭据的写入，再按消息序号从新到旧处理。模型先提出调用、工具结果后落库，所以用工具结果的消息序号判断边界。
3. **比较实际文件并恢复。** 工具先比较当前文件和写后指纹。匹配时，覆盖过的文件恢复原始字节、权限位和修改时间，新建的文件则被删除。检测到外部修改时保留文件现状，记下冲突，并尝试处理其他互不冲突的目标。
4. **记录结果。** 服务追加回滚审计，分别返回成功和失败的调用，保留原来的对话与工具历史。已经记录为补偿完成的调用在重试时跳过。

例如检查点时 `notes.txt` 是「待讨论」，随后两次写成「已修订」和「已确认」。回滚先把「已确认」恢复成「已修订」，再把「已修订」恢复成「待讨论」。 [回滚服务](../app/tools/rollback.py) · [检查点契约](../app/common/api/rollback_service.py)

## 本地 Web 的回滚方式

本地 Web 使用同一个 `FileWrite` 补偿能力，由 `RunManager` 在当前运行内管理检查点和凭据。每次运行有独立的临时工作区。运行结束后，`GET /api/runs/{run_id}/rollback` 预览最近一次可撤销写入，预览会校验当前文件指纹并报告 `restore`、`remove` 或失败原因。

`POST /api/runs/{run_id}/rollback` 接收 `checkpoint_id` 后会重新检查指纹，再执行回滚。文件恢复后，接口返回重新读取的内容。审计接口 `GET /api/runs/{run_id}/audit` 可查到回滚的文件、调用和状态。重复提交已使用或过时的检查点返回 HTTP 409。 [Web 回滚接口](../app/web/server.py)

### 查看文件变更

异步写入成功时，后端用这次操作的写前和写后字节生成差异。SSE 的工具结果、审计记录和待回滚的检查点都会提供 `change_url`。打开这个地址可查看前后行号，红色和「−」表示删除，绿色和「+」表示新增。修改一行会显示为一条删除和一条新增。页面也会标明没有行尾换行或使用 CRLF 的行。

供前端接入的 JSON 接口是 `GET /api/runs/{run_id}/changes/{checkpoint_id}`。它返回新增和删除行数、前后行号、行类型以及是否截断。差异按每次写入保存，回滚或后续写入后仍可查看原来的改动。本地服务最多保留每轮最近 32 次差异，随运行记录过期。逐行预览适用于最多 128 KiB、2,000 行的 UTF-8 文本，长差异只显示部分行。 [差异接口](../app/web/server.py) · [差异生成](../app/tools/file_diff.py)

当前补偿范围是工作区内由异步 `write_file` 创建或覆盖的文件，以及由 `replace_text` 修改的文件。写入时创建的父目录会保留，命令、Python 和远程调用产生的副作用不在补偿范围内。Web 运行记录保存在内存中，进程退出后失效。B 模块保留了状态存储和检查点接口，跨进程恢复仍需持久化联调。通过 Web API 可以预览和执行回滚，也可以查询审计与文件差异。

## B 模块联调入口

```python
from app.tools.approval import DefaultApprovalService
from app.tools.audit import DefaultAuditService
from app.tools.registry import create_async_builtin_registry
from app.tools.rollback import DefaultRollbackService

tools = create_async_builtin_registry(workspace_path)
approvals = DefaultApprovalService(state_store)
audit = DefaultAuditService(state_store)
rollback = DefaultRollbackService(state_store, checkpoint_store, tools, audit)
```

编排层在完成工具调用后，用 `StateStore.finish_tool_call` 保存完整的 `ToolResult`。发给模型时用 `to_dict()`，其中不包含补偿凭据。工具开始和结束由编排层记录审计，审批决定由状态层记录。执行回滚前先停止该会话的写入，避免其他进程在文件检查与替换之间改动同一目标。真实模型验收命令见[工具与回滚测试](tools-acceptance.md)。
