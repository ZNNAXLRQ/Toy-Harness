"""Compare the final request with the reviewed snapshot before dispatch."""

import json

from app.common.api.context_manager import ContextBudgetExceeded, HistoryInfo


def ranges(sequences):
    result = []
    for seq in sequences:
        if result and result[-1][1] + 1 == seq:
            result[-1][1] = seq
        else:
            result.append([seq, seq])
    return result


def missing_rules(expected, messages):
    if not expected:
        return []
    header = messages[0] if messages else {}
    label = "用户已确认的有效要求\n"
    text = header.get("content") or ""
    actual = []
    if header.get("role") == "user" and text.startswith(label):
        try:
            actual = json.loads(text[len(label) :])
        except ValueError:
            pass
    if not isinstance(actual, list):
        actual = []
    return [rule["id"] for rule in expected if rule not in actual]


async def prepare_request(engine, sid, prefix, messages, sources, requirements, tools):
    budget = engine.config.token_budget
    state = engine.state
    turn_id = (
        await state.current_turn_id(sid) if hasattr(state, "current_turn_id") else None
    )
    user_id = next((mid for _, role, mid in reversed(sources) if role == "user"), None)
    expected = [
        rule
        for rule in requirements.get("requirements", [])
        if rule["status"] == "active"
        and (rule["scope"] == "session" or rule["task_id"] in (user_id, turn_id))
    ]
    snapshot = dict(
        token_budget=budget,
        reserved_output_tokens=max(1, budget // 8),
        requirements_version=requirements.get("version", 0),
        active_requirement_ids_json=json.dumps([r["id"] for r in expected]),
        strategy="protected-blocks-v1",
        summary_included=False,
        missing_requirements_json="[]",
        coverage_passed=None,
    )
    try:
        prepared = await engine.context.prepare(
            sid,
            prefix,
            messages,
            budget=budget,
            history=HistoryInfo(sources, requirements, tools, turn_id),
        )
        excluded = set(prepared.excluded_seqs)
        included = [
            seq for seq, role, _ in sources if seq not in excluded and role != "summary"
        ]
        missing = missing_rules(expected, prepared.messages)
        snapshot.update(
            estimated_tokens=prepared.estimated_tokens,
            included_ranges_json=json.dumps(ranges(included)),
            excluded_ranges_json=json.dumps(ranges(sorted(excluded))),
            selection_json=json.dumps(prepared.selection),
            summary_included=prepared.summary_included,
            coverage_passed=not missing,
            missing_requirements_json=json.dumps(missing),
        )
        if missing:
            raise ContextBudgetExceeded("有效要求缺失或内容不符，已暂停发送。")
        if prepared.summary:
            summary = await state.append_message(sid, "summary", prepared.summary)
            snapshot["summary_message_id"] = summary.id
        elif excluded:
            snapshot["summary_message_id"] = next(
                (mid for _, role, mid in reversed(sources) if role == "summary"), None
            )
        return prepared, snapshot
    except ContextBudgetExceeded as error:
        error.snapshot = snapshot
        raise
