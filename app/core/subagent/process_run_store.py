"""``SubagentRunStore`` 的进程内实现（Web 入口使用，不写 SQLite）。

端口（``app.common.api.subagent_scheduler.SubagentRunStore``）描述的是持久化存储；
Web 模式只需要「当前进程可查询、刷新后仍在、重启后清空」的运行记录，因此这里用
``threading.RLock`` 保护一个字典，字段与 ``SubagentRunView`` 同名。

与端口方法同名，但按本仓库 Web 层的同步调用约定返回快照，不返回 Future：

- ``save_run``：先落 ``running`` 再执行（终态由 ``update_run`` 写入）；
- ``update_run``：只写终态与结果；
- ``load_run`` / ``list_runs``：返回不可变快照，调用方不能反改运行记录。

``parent_run_id``（父轮运行 ID）不存在于 ``subagent_runs`` 表结构中，由调度器写入
``context_json``；这里以只读属性暴露，便于 Web 页面按父轮查询。
"""

import json
import time
from dataclasses import dataclass
from threading import RLock
from typing import Any, Mapping, Sequence

from app.common.exception import NotFoundError, SubagentError


def now_ms() -> int:
    """Milliseconds since the epoch, matching the repository state contract."""

    return int(time.time() * 1000)


@dataclass(frozen=True)
class ProcessSubagentRun:
    """``subagent_runs`` 表一行的进程内快照。"""

    id: str
    session_id: str
    parent_task_id: str | None
    status: str
    context_json: str | None
    result_json: str | None
    created_at: int
    updated_at: int

    @property
    def parent_run_id(self) -> str | None:
        return _context_of(self).get("parent_run_id")

    @property
    def prompt(self) -> str:
        value = _context_of(self).get("prompt")
        return value if isinstance(value, str) else ""

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        value = _context_of(self).get("allowed_tools")
        return tuple(item for item in value if isinstance(item, str)) if isinstance(value, list) else ()

    @property
    def depth(self) -> int | None:
        value = _context_of(self).get("depth")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    @property
    def result(self) -> Mapping[str, Any]:
        try:
            value = json.loads(self.result_json) if self.result_json else {}
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}


def _context_of(run: ProcessSubagentRun) -> Mapping[str, Any]:
    try:
        value = json.loads(run.context_json) if run.context_json else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class ProcessSubagentRunStore:
    """In-process ``SubagentRunStore``: queryable after a refresh, cleared by a restart."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._runs: dict[str, ProcessSubagentRun] = {}

    def save_run(
        self,
        run_id: str,
        session_id: str,
        *,
        parent_task_id: str | None = None,
        status: str = "running",
        context_json: str | None = None,
    ) -> ProcessSubagentRun:
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        with self._lock:
            existing = self._runs.get(run_id)
            if existing is not None:
                # 同一 run 重复落库不重置状态（先落 running、后写终态）。
                return existing
            now = now_ms()
            run = ProcessSubagentRun(
                id=run_id,
                session_id=session_id,
                parent_task_id=parent_task_id,
                status=status,
                context_json=context_json,
                result_json=None,
                created_at=now,
                updated_at=now,
            )
            self._runs[run_id] = run
            return run

    def update_run(self, run_id: str, *, status: str, result_json: str | None = None) -> ProcessSubagentRun:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                raise NotFoundError(f"subagent run {run_id} not found")
            if not isinstance(status, str) or not status:
                raise SubagentError("subagent status must be a non-empty string")
            updated = ProcessSubagentRun(
                id=run.id,
                session_id=run.session_id,
                parent_task_id=run.parent_task_id,
                status=status,
                context_json=run.context_json,
                result_json=result_json if result_json is not None else run.result_json,
                created_at=run.created_at,
                updated_at=now_ms(),
            )
            self._runs[run_id] = updated
            return updated

    def load_run(self, run_id: str) -> ProcessSubagentRun | None:
        with self._lock:
            return self._runs.get(run_id)

    def list_runs(self, session_id: str | None = None) -> Sequence[ProcessSubagentRun]:
        with self._lock:
            rows = [run for run in self._runs.values()
                    if session_id is None or run.session_id == session_id]
        return sorted(rows, key=lambda run: (run.created_at, run.id))

    def list_for_parent(self, parent_run_id: str) -> Sequence[ProcessSubagentRun]:
        return [run for run in self.list_runs() if run.parent_run_id == parent_run_id]
