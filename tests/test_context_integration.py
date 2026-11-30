"""Exercise the production context and persistence factories through the normal loop."""

from app.common.api.llm_provider import ModelResponse
from app.core.config.container import Components, build_container, _load_context
from app.core.config.settings import HarnessSettings
from app.state.persistence.factory import create_stores
from tests.fakes.fake_context_events import RecordingEventPublisher
from tests.fakes.fake_provider import ScriptedProvider
from tests.fakes.fake_tools import FakeApprovalService, FakeToolRegistry


def setup_loop(settings, provider):
    state, runs = create_stores(settings)
    components = Components(
        state,
        runs,
        FakeToolRegistry(),
        FakeApprovalService(state),
        _load_context(settings),
        RecordingEventPublisher(),
    )
    return build_container(settings, components, provider=provider)


async def test_confirmed_rule_survives_two_compressions_and_reopen(tmp_path):
    settings = HarnessSettings()
    settings.database.path = str(tmp_path / "context.db")
    settings.agent.token_budget = 4096
    provider = ScriptedProvider([ModelResponse(content="done")] * 2)
    app = setup_loop(settings, provider)
    sid = (await app.state.create_session()).id
    source = await app.state.append_message(sid, "user", "不要改测试。")
    review = await app.state.review_requirements(
        sid,
        base_version=0,
        reviewed_seqs=[source.seq],
        changes=[
            dict(
                source_seq=source.seq,
                exact_text="不要改测试",
                kind="constraint",
                scope="session",
            )
        ],
    )
    rule_id = review["requirements"][0]["id"]
    for i in range(2):
        await app.state.append_message(sid, "assistant", f"历史记录{i}" + "x" * 5000)
        app = setup_loop(settings, provider)
        result = await app.loop.run_turn(sid, user_content="继续")
        assert result.status.value == "completed"
        sent = provider.requests[-1].messages
        assert any(
            rule_id in m["content"] and "不要改测试" in m["content"] for m in sent
        )
        assert all("x" * 5000 not in m["content"] for m in sent)
    rows = await app.state.list_messages(sid)
    assert len([r for r in rows if r.role == "summary"]) == 2
    assert len([r for r in rows if "x" * 5000 in r.content]) == 2


async def test_protected_overflow_can_resume(tmp_path):
    settings = HarnessSettings()
    settings.database.path = str(tmp_path / "context.db")
    settings.agent.token_budget = 2048
    provider = ScriptedProvider([ModelResponse(content="done")])
    app = setup_loop(settings, provider)
    sid = (await app.state.create_session()).id
    result = await app.loop.run_turn(sid, user_content="x" * 5000)
    assert result.status.value == "open" and result.error
    assert not provider.requests
    settings.agent.token_budget = 16000
    app = setup_loop(settings, provider)
    assert (await app.loop.resume_turn(sid)).status.value == "completed"
