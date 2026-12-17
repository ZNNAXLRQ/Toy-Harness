"""契约测试的共享 fixture —— 实现方的「接入点」。

C 交付 SQLite 实现时**只需要改这个文件里的一处**：把 ``_sqlite_store`` 从 skip 换成
构造你的实现，其余全部用例一行都不用改。用例红转绿 = 验收通过。

交付检查清单：
1. 把 ``_sqlite_store`` 改成 ``return SqliteStore(db_path)``；
2. 跑 ``uv run pytest tests/contracts -q``，61 条 StateStore + 5 条 SubagentRunStore（memory + sqlite 各一遍）全绿；
3. 若有用例红：先看是契约读不懂，还是实现少了事务/幂等语义——**不要改测试来迁就实现**，
   改契约要先通知 A 并同步更新这份用例。
"""

import pytest

from app.state.persistence.store import SqliteStore

from tests.fakes.memory_state_store import MemoryStateStore


def _sqlite_store(path):
    return SqliteStore(path)


@pytest.fixture(params=["memory", "sqlite"])
async def store(request, tmp_path):
    if request.param == "memory":
        return MemoryStateStore()
    return _sqlite_store(tmp_path / "state.db")


def _sqlite_subagent_store(path):
    """SQLite 侧的 SubagentRunStore 由同一个 SqliteStore 提供。"""
    return SqliteStore(path)


@pytest.fixture(params=["memory", "sqlite"])
async def subagent_store(request, tmp_path):
    from tests.fakes.fake_subagent_store import MemorySubagentRunStore

    if request.param == "memory":
        return MemorySubagentRunStore()
    return _sqlite_subagent_store(tmp_path / "state.db")
