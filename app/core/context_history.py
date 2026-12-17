"""Compare the final request with the reviewed snapshot before dispatch."""

import json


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


def active_rules(history):
    user_id = next((mid for seq, role, mid in reversed(history.sources)
                    if role == "user" and seq < 1_000_000_000), None)
    return [rule for rule in history.requirements.get("requirements", ())
            if rule["status"] == "active" and
            (rule["scope"] == "session" or
             (rule.get("task_id") and rule["task_id"] in (user_id, history.turn_id)))]


def snapshot(history, budget, reserved, prefix_hash, prepared=None, blocked=None):
    expected = active_rules(history)
    missing = missing_rules(expected, prepared.messages) if prepared else []
    data = dict(
        token_budget=budget, reserved_output_tokens=reserved, prefix_hash=prefix_hash,
        requirements_version=history.requirements.get("version", 0),
        active_requirement_ids_json=json.dumps([r["id"] for r in expected]),
        strategy="protected-blocks-v1", coverage_passed=bool(prepared) and not missing,
        missing_requirements_json=json.dumps(missing),
        blocked_reason="missing_requirements" if missing else blocked,
    )
    if prepared:
        excluded = set(prepared.excluded_seqs)
        included = [seq for seq, role, _ in history.sources
                    if seq not in excluded and role != "summary" and seq < 1_000_000_000]
        data.update(estimated_tokens=prepared.estimated_tokens,
                    included_ranges_json=json.dumps(ranges(included)),
                    excluded_ranges_json=json.dumps(ranges(sorted(excluded))),
                    selection_json=json.dumps(prepared.selection),
                    summary_included=prepared.summary_included)
    return data
