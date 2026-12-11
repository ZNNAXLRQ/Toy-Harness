# Toy Harness 工具与回滚测试

验收通过真实 DeepSeek Flash API 检查从提示词到工具执行的整条链路，覆盖九个内置工具，以及 Web 写入审批、审计、回滚预览、重复请求和多 Agent 版本冲突。

## 真实模型验收

### Web 文件工具和回滚

测试在回环地址启动实际的 FastAPI 服务，使用本次运行的临时工作区。发给 Flash 的任务类似「先用 `list_files` 列出当前目录，再用 `read_file` 读取 `notes.txt`，然后用 `write_file` 把文件内容改成 `已确认-eac989e8`」。每次运行都会换一个随机标记。模型通过真实 API 返回工具名称和参数，服务执行后把结果交回模型。 [在线测试源码](../tests/test_deepseek_live.py)

| 阶段 | 通过标准 |
| --- | --- |
| 重复提交 | 两个 HTTP 请求用同一个 `Idempotency-Key` 提交同一任务，返回同一个运行 ID，服务只创建一轮任务。复用该键提交不同任务返回 HTTP 409。 |
| 任务与模型调用 | SSE 记录的提供方是 `deepseek-flash`。执行过的工具调用 ID 都能与模型返回的调用 ID 对上，并且模型最终完成任务，有真实的 token 用量。 |
| 列目录和读取 | `list_files` 找到 `notes.txt`，`read_file` 返回「待讨论」。 |
| 审批前 | 收到写入审批时，直接读取磁盘，确认原文仍在。审批请求必须指向 `notes.txt`，且内容恰好是本次的随机标记，测试才提交批准。 |
| 写入后 | 模型提出的那次写入执行成功，磁盘字节与预期内容一致。检查点关联到该次工具调用。 |
| 变更对比 | JSON 差异显示原文被删除、随机标记被新增，并返回正确的前后行号。彩色页面可打开，审计记录提供相同的预览地址。回滚后仍能读到该次写入的差异。 |
| 回滚预览和执行 | 先预览恢复操作，再在测试工作区模拟外部编辑。预览报告版本冲突，直接提交回滚也保留外部编辑。重新放回已写入版本后提交回滚，服务读到「待讨论」。审计记录回滚，重复提交同一检查点返回 HTTP 409。 |

### CLI 进程工具

测试向同一个 Flash 模型发提示词，通过 CLI 使用的 `Agent` 循环执行 `execute_command` 和 `run_python`。测试审批只批准准确匹配预设参数的两次调用。第一条命令打印 `command-<随机标记>`，第二条运行临时工作区里的 `verify.py`，通过脚本参数打印 `python-<随机标记>`。两次都要核对实际标准输出、空标准错误和退出码 `0`。

### 多 Agent 文件协作

- Web 测试让两个顾问实际检查工作区。主 Agent 搜索字符串、按行读取、获取版本、提出局部替换并等待审批。验证两位顾问的工具结果都有审计记录，批准后的局部替换保留其他字节，且可从 Web 接口回滚。
- 两个真实 Flash 分别读取文件并提出版本化修改，两个注册器收到方案后并发执行。同一文件只允许一笔成功，另一笔必须返回 `version_conflict`。不同文件的两笔都能成功，成功写入都可恢复到原始字节。

### 复跑命令

在仓库根目录安装锁定依赖。在进程环境或仓库本地的 `.env` 中设置 `DEEPSEEK_API_KEY`，再显式开启在线测试。

```powershell
uv sync --locked
$env:RUN_DEEPSEEK_LIVE_TESTS = "1"
try {
    uv run --no-sync pytest -q -s tests/test_deepseek_live.py
} finally {
    Remove-Item Env:RUN_DEEPSEEK_LIVE_TESTS
}
```

已有 Windows 虚拟环境时，可用 `.\.venv\Scripts\python.exe -m pytest` 替换 `uv run --no-sync pytest`。默认测试命令会跳过这些在线用例。

工具目录、补偿流程和两条后端路径见[工具与回滚说明](tools-and-rollback.md)。
