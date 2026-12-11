# Toy Harness


## 环境搭建

前置只需要安装uv,然后拉取项目并安装依赖：

```powershell
git clone https://github.com/ZNNAXLRQ/Toy-Harness.git
cd Toy-Harness
uv sync          # 创建 .venv，按 uv.lock 安装运行依赖与开发依赖
```

`uv run` 会自动使用 `.venv`，不需要手动激活。

## Web SSE 接口

在仓库根目录启动接口服务。

```powershell
uv run uvicorn app.web.server:app --host 127.0.0.1 --port 8080
```

- `GET /api/config` 返回当前模型提供方和离线测试任务。
- `POST /api/runs` 接收 `prompt` 和 `mode`，返回 `run_id`。权限模式为 `approval` 或 `full`。
- `GET /api/runs/{run_id}/events` 返回 SSE 事件流。
- `POST /api/runs/{run_id}/approvals/{approval_id}` 接收 `decision`，值为 `approved` 或 `denied`。
- `GET /api/runs/{run_id}/audit` 返回工具、审批和回滚审计。
- `GET /api/runs/{run_id}/rollback` 预览最近一次可撤销的写入。
- `POST /api/runs/{run_id}/rollback` 接收 `checkpoint_id`，重新校验文件并执行撤销。
- `GET /api/runs/{run_id}/changes/{checkpoint_id}` 返回该次写入的文件差异。

每次运行使用独立的临时工作区，初始文件是 `notes.txt`。会话与审批历史随服务退出清除。

如需让 DeepSeek Flash 选择工具，在进程环境中或仓库本地的 `.env` 中配置 `DEEPSEEK_API_KEY`，然后以真实模型模式启动。

```powershell
$env:TOY_HARNESS_PROVIDER = "deepseek-flash"
uv run uvicorn app.web.server:app --host 127.0.0.1 --port 8080
```

工具和回滚的用法见[工具与回滚说明](docs/tools-and-rollback.md)。真实 DeepSeek Flash 的复跑命令见[验收文档](docs/tools-acceptance.md)。
