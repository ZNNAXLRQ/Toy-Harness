"""Run both implementations against the same persistence contracts."""

import pytest

from app.state.persistence.store import SqliteStore

from tests.fakes.memory_state_store import MemoryStateStore


@pytest.fixture(params=["memory", "sqlite"])
async def store(request, tmp_path):
    if request.param == "memory":
        return MemoryStateStore()
    return SqliteStore(tmp_path / "state.db")


@pytest.fixture(params=["memory", "sqlite"])
async def subagent_store(request, tmp_path):
    from tests.fakes.fake_subagent_store import MemorySubagentRunStore

    if request.param == "memory":
        return MemorySubagentRunStore()
    return SqliteStore(tmp_path / "state.db")
