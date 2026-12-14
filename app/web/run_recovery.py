"""Safe cross-restart continuation of durable Web turns.

A process restart leaves SQLite as the only source of truth.  Startup recovery
only performs the storage contract's destructive transition (an in-flight
``dispatched`` call without an observation becomes ``unknown`` and blocks the
session); pending approvals and provably undispatched calls stay resumable.
This module rebuilds a lost ``WebRun`` from those durable rows for an explicit
resume request:

- the turn's persisted messages (including the composed attachment prompt),
  permission, selected tools, resolved model profile and attachment metadata;
- the session's locked project-context snapshot (AGENTS.md + selected skills);
- the pending/approved call and its approval, with the raw sensitive arguments
  read from the backend-only payload table and never from public history.

Rebuilding is read-only until the caller resumes; the existing SQLite CAS
claim in ``WebState.dispatch_call`` remains the single executor gate, so a
duplicate resume (even across processes) cannot dispatch a call twice.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

from app.common.exception import ConflictError, NotFoundError, StateError
from app.common.model.runtime import ModelResponse, ToolCall, ToolResult
from app.core.loop.web_turn import WebTurnEngine
from app.state.agents.default_agents_md_loader import DefaultAgentsMdLoader
from app.state.agents.project_context import (
    SKILL_BOUNDARY,
    build_project_prefix,
    prefix_digest,
    selected_skills,
)
from app.state.cache.project_context import ProjectContextCache
from app.state.context.factory import create_context_manager
from app.state.context.history import wire_messages
from app.web.history import (
    OPEN_TURN_STATUSES,
    TERMINAL_SESSION_STATUSES,
    PersistentApprovalStore,
    PersistentTurnRecorder,
    WebState,
    _SENSITIVE_TOOL_NAMES,
    _interrupted_subagent_result,
    _public_result,
    original_call_id,
    safe_tool_arguments,
    stored_public_arguments,
)
from app.web.provider_settings import ENV_FILE, effective_config, provider_adapter
from app.web.redaction import public_text


class DurableWebState(WebState):
    """``WebState`` whose startup recovery keeps resumable turns alive."""

    def recover(self) -> None:
        for row in self.call("list_sessions", 100_000) or ():
            if row.status in TERMINAL_SESSION_STATUSES:
                continue
            last = self.call("latest_turn", row.id)
            if last is not None and last.status not in OPEN_TURN_STATUSES:
                continue
            open_state = None
            inconsistent = False
            try:
                open_state = self.call("load_open_turn", row.id)
            except StateError:
                inconsistent = True
            if last is None and open_state is None and not inconsistent:
                continue
            status = None
            if open_state is not None:
                status = str(getattr(open_state.status, "value", open_state.status))
            if not inconsistent and status in {"waiting_approval", "open"}:
                # Pending approvals and provably undispatched calls survive a
                # restart for an explicit resume.  Nothing is dispatched here.
                continue
            self._settle_failed_turn(row.id, last)
        self._recover_subagents()

    def _settle_failed_turn(self, session_id, last) -> None:
        try:
            self.call("expire_pending_approvals", session_id, actor="system:restart")
        except (ConflictError, StateError, NotFoundError):
            pass
        fresh = self.call("load_session", session_id)
        if fresh is not None and fresh.status not in TERMINAL_SESSION_STATUSES:
            try:
                self.call("update_session", session_id, status="failed",
                          finish_reason="process_restart")
            except (ConflictError, StateError, NotFoundError):
                pass
        if last is not None:
            try:
                self.call("clear_turn_payloads", session_id, last.id)
            except Exception:  # noqa: BLE001 - best-effort private payload cleanup
                pass

    def _recover_subagents(self) -> None:
        for run in self.call("list_all_runs") or ():
            if run.status not in {"running", "waiting_approval"}:
                continue
            waiting = run.status == "waiting_approval"
            result = _interrupted_subagent_result(
                run,
                status="failed",
                summary=("Subagent interrupted by a process restart while waiting "
                         "for host approval." if waiting
                         else "Subagent interrupted by a process restart."),
                approval_status="expired" if waiting else None,
            )
            detail = result.get("detail") or {}
            approval = detail.get("approval") if isinstance(detail, dict) else None
            audit = {
                "subagent_run_id": run.id,
                "status": "failed",
                "reason": "process_restart",
            }
            if isinstance(approval, dict) and approval.get("id"):
                audit["approval_id"] = approval["id"]
                audit["decision"] = approval.get("status")
            try:
                self.call(
                    "settle_interrupted_run", run.id, status="failed",
                    result_json=json.dumps(result, ensure_ascii=False),
                    audit_action=("approval_expired" if waiting
                                  else "subagent_interrupted"),
                    actor="system:restart", audit_detail=audit,
                )
            except (ConflictError, StateError, NotFoundError):
                pass


class DurableApprovalStore(PersistentApprovalStore):
    """Persistent approval store that recovers the run id from the row."""

    def _to_process(self, row):
        approval = super()._to_process(row)
        run_id = (self._run_ids.get(row.id)
                  or getattr(row, "turn_id", None)
                  or approval.run_id or "")
        if approval.run_id == run_id:
            return approval
        return replace(approval, run_id=run_id)

    def _stored_call_id(self, session_id, run_id, call_id):
        namespaced = f"{run_id}:{call_id}"
        try:
            ids = {item.id for item in self.state.list_tool_calls(session_id)}
        except Exception:  # noqa: BLE001
            return namespaced
        if namespaced in ids:
            return namespaced
        if call_id in ids:
            # Legacy/store-written rows kept the bare model call id.
            return call_id
        return namespaced

    def _stored_arguments(self, session_id, run_id, call_id, tool_name, arguments):
        stored_id = self._stored_call_id(session_id, run_id, call_id)
        row = next((item for item in self.state.list_tool_calls(session_id)
                    if item.id == stored_id), None)
        if row is not None and row.tool_name == tool_name:
            return row.arguments
        return safe_tool_arguments(tool_name, arguments, self._values(run_id))

    def request(self, *, session_id, run_id, call_id, tool_name, arguments,
                description):
        public_arguments = self._stored_arguments(
            session_id, run_id, call_id, tool_name, arguments)
        values = self._values(run_id)
        public_description = (public_text(description, values)
                              if description else description)
        stored_id = self._stored_call_id(session_id, run_id, call_id)
        row = self.state.record_approval_request(
            session_id, stored_id, tool_name,
            public_arguments, public_description)
        self._run_ids[row.id] = run_id
        return self._to_process(row)


class DurableTurnRecorder(PersistentTurnRecorder):
    """Persistent recorder that keeps raw write payloads out of public rows."""

    def _stored_id(self, call_id):
        namespaced = f"{self.run_id}:{call_id}"
        try:
            ids = {item.id for item in self.state.list_tool_calls(self.session_id)}
        except Exception:  # noqa: BLE001
            return namespaced
        if namespaced in ids:
            return namespaced
        if call_id in ids:
            # Legacy/store-written rows kept the bare model call id.
            return call_id
        return namespaced

    def record_response(self, response, model_call_id):
        payloads = {
            f"{self.run_id}:{call.id}": call.arguments
            for call in response.tool_calls
            if call.name in _SENSITIVE_TOOL_NAMES
        }
        super().record_response(response, model_call_id)
        for stored_id, arguments in payloads.items():
            self.state.call("save_tool_payload", stored_id, arguments)

    def begin_call(self, call_id):
        stored = self._stored_id(call_id)
        if stored == f"{self.run_id}:{call_id}":
            return super().begin_call(call_id)
        row = next((item for item in self.state.list_tool_calls(self.session_id)
                    if item.id == stored), None)
        if row is None:
            raise ConflictError("tool call is not persisted")
        try:
            if row.status == "pending":
                claimed = self.state.call(
                    "claim_tool_call", stored,
                    from_status="pending", to_status="dispatched")
            elif row.status == "awaiting_approval":
                self.state.call(
                    "claim_tool_call", stored,
                    from_status="awaiting_approval", to_status="approved")
                claimed = self.state.call(
                    "claim_tool_call", stored,
                    from_status="approved", to_status="dispatched")
            elif row.status == "approved":
                claimed = self.state.call(
                    "claim_tool_call", stored,
                    from_status="approved", to_status="dispatched")
            else:
                raise ConflictError("tool call is not dispatchable")
        except (ConflictError, StateError) as error:
            raise ConflictError(str(error)) from None
        if not claimed:
            raise ConflictError("another executor already dispatched this call")

    def _forget(self, call_id):
        keys = {f"{self.run_id}:{call_id}", call_id}
        for key in keys:
            try:
                self.state.call("delete_tool_payload", key)
            except Exception:  # noqa: BLE001 - cleanup cannot mask a turn result
                pass

    def finish_call(self, call_id, result):
        stored = self._stored_id(call_id)
        if stored == f"{self.run_id}:{call_id}":
            try:
                super().finish_call(call_id, result)
            finally:
                self._forget(call_id)
            return
        try:
            self.state.call(
                "finish_tool_call", stored,
                _public_result(result, self.private_values))
        except (ConflictError, StateError, NotFoundError):
            pass
        finally:
            self._forget(call_id)

    def deny_call(self, call_id, message):
        stored = self._stored_id(call_id)
        if stored == f"{self.run_id}:{call_id}":
            try:
                super().deny_call(call_id, message)
            finally:
                self._forget(call_id)
            return
        try:
            self.state.call(
                "finish_tool_call", stored,
                ToolResult("denied", public_text(message, self.private_values), False))
        except (ConflictError, StateError, NotFoundError):
            pass
        finally:
            self._forget(call_id)

    def finish(self, success, error=None):
        try:
            super().finish(success, error)
        finally:
            try:
                self.state.call("clear_turn_payloads", self.session_id, self.run_id)
            except Exception:  # noqa: BLE001 - cleanup cannot mask a turn result
                pass


# --- read-only durable state helpers -----------------------------------

def open_turn_state(runtime, session_id, *, recover=False):
    """Return the projected open turn (read-only unless ``recover=True``)."""

    method = "load_open_turn" if recover else "peek_open_turn"
    try:
        return runtime.state.call(method, session_id)
    except (StateError, ConflictError, NotFoundError):
        return None
    except Exception:  # noqa: BLE001 - an unreadable projection is not resumable
        return None


def durable_resumable(runtime, session_id, turn_id=None) -> bool:
    state = open_turn_state(runtime, session_id)
    if state is None:
        return False
    status = str(getattr(state.status, "value", state.status))
    if status not in {"waiting_approval", "open"}:
        return False
    if turn_id is not None:
        try:
            latest = runtime.state.call("latest_turn", session_id)
        except Exception:  # noqa: BLE001
            return False
        if latest is None or latest.id != turn_id:
            return False
    return True


def raw_call_arguments(runtime, call, *, for_execution: bool):
    """Return executable arguments: private payload first, public row fallback."""

    payload = None
    try:
        payload = runtime.state.call("load_tool_payload", call.id)
    except Exception:  # noqa: BLE001 - legacy database without the table
        payload = None
    if isinstance(payload, str) and payload:
        return payload
    stored = call.arguments if isinstance(call.arguments, str) else "{}"
    if (call.tool_name in _SENSITIVE_TOOL_NAMES
            and stored_public_arguments(stored) is not None):
        if for_execution:
            raise _run_conflict("tool call arguments are unavailable for resume")
    return stored


def load_turn_meta(runtime, run_id):
    try:
        row = runtime.state.call("load_turn_resume", run_id)
    except Exception:  # noqa: BLE001 - legacy database without the table
        return None
    if row is None:
        return None

    def parsed(name, default):
        raw = getattr(row, name, None)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default

    return {
        "selected_tools": parsed("selected_tools", []),
        "permission": getattr(row, "permission", None),
        "profile": parsed("profile_json", None),
        "attachments": parsed("attachments_json", []),
        "skills": parsed("skills_json", []),
        "prompt": getattr(row, "prompt", None),
    }


def _run_conflict(message):
    from app.web.runtime import RunConflict

    return RunConflict(message)


def _approval_for_call(runtime, call, open_state=None):
    row = None
    if (open_state is not None
            and getattr(open_state, "pending_call_id", None) == call.id
            and getattr(open_state, "pending_approval_id", None)):
        row = runtime.state.call("get_approval", open_state.pending_approval_id)
    if row is None:
        row = runtime.state.call("get_approval_for_call", call.id)
    if row is None:
        raise _run_conflict("approval record is missing")
    approval = runtime.approvals.get(row.id)
    if approval is None:
        raise _run_conflict("approval record is missing")
    return approval


def _response_for_call(runtime, call, calls, messages_by_id, run_id):
    siblings = ([item for item in calls if item.message_id == call.message_id]
                if call.message_id else [call])
    if call not in siblings:
        siblings = [*siblings, call]
    target_original = original_call_id(call.id, run_id) or call.id
    tool_calls = []
    for item in siblings:
        open_call = item.status in {
            "pending", "awaiting_approval", "approved", "dispatched",
        }
        text = raw_call_arguments(runtime, item, for_execution=open_call)
        tool_calls.append(ToolCall(
            original_call_id(item.id, run_id) or item.id,
            item.tool_name,
            text,
        ))
    index = next(
        (position for position, item in enumerate(tool_calls)
         if item.id == target_original),
        0,
    )
    message = messages_by_id.get(call.message_id)
    content = getattr(message, "content", None) if message is not None else None
    response = ModelResponse(
        content=content or "",
        tool_calls=tool_calls,
        finish_reason="tool_calls",
    )
    return response, index


def _skill_messages_for_names(document, names):
    if document is None or not names:
        return []
    wanted = set(names)
    messages = []
    for skill in document.skill_documents:
        if skill.name not in wanted:
            continue
        source = str(skill.source) if skill.source is not None else f"skill:{skill.name}"
        messages.append({
            "role": "user",
            "content": (
                f"[Project skill: {skill.name} | version {skill.version} | source {source}]\n"
                f"{SKILL_BOUNDARY}\n"
                "----- BEGIN PROJECT SKILL -----\n"
                f"{skill.content}\n"
                "----- END PROJECT SKILL -----"
            ),
        })
    return messages


def _restore_transcript(state, session_id, run_id, skills, project_document):
    rows = []
    after_seq = 0
    while True:
        page = state.messages(session_id, after_seq=after_seq, limit=1000)
        rows.extend(page)
        if len(page) < 1000 or not page:
            break
        next_seq = page[-1].seq
        if next_seq <= after_seq:
            break
        after_seq = next_seq
    calls = state.list_tool_calls(session_id)
    wire, sources = wire_messages(rows, calls)
    rows_by_id = {row.id: row for row in rows}
    for index, item in enumerate(wire):
        message_id = sources[index][2]
        row = rows_by_id.get(message_id)
        if row is None or getattr(row, "turn_id", None) != run_id:
            continue
        if item.get("role") == "assistant" and item.get("tool_calls"):
            for tool_call in item["tool_calls"]:
                tool_call["id"] = (original_call_id(tool_call.get("id"), run_id)
                                   or tool_call.get("id"))
        elif item.get("role") == "tool":
            item["tool_call_id"] = (original_call_id(item.get("tool_call_id"), run_id)
                                    or "")
    current_user_index = None
    for index, (_, role, _) in enumerate(sources):
        if role == "user":
            current_user_index = index
    if current_user_index is None:
        for index, item in enumerate(wire):
            if item.get("role") == "user":
                current_user_index = index
    if current_user_index is None:
        raise _run_conflict("turn has no user message to restore")
    extra = _skill_messages_for_names(project_document, skills)
    if extra:
        base_seq = 1_000_000_000
        extra_sources = [(base_seq + offset, "user", f"skill-{offset + 1}")
                         for offset in range(len(extra))]
        insert_at = current_user_index + 1
        messages = ([*wire[:insert_at], *[dict(message) for message in extra],
                     *wire[insert_at:]])
        aligned_sources = [*sources[:insert_at], *extra_sources, *sources[insert_at:]]
    else:
        messages = wire
        aligned_sources = list(sources)
    return ({
        "messages": messages,
        "sources": aligned_sources,
        "current_user_index": current_user_index,
        "calls": calls,
        "rows": rows,
        "rows_by_id": rows_by_id,
    })


def _resume_provider(runtime, tools, profile, selected_tools, has_assistant):
    """Build the provider from the turn's profile and current server config."""

    if runtime.offline and runtime._uses_default_offline_provider and has_assistant:
        from app.web.runtime import DELEGATE_TOOL, FakeProvider

        content = ("Offline delegation finished. This is the parent turn summary."
                   if DELEGATE_TOOL in set(selected_tools or ())
                   else "Offline demonstration finished. This is a scripted response.")
        provider = FakeProvider([ModelResponse(content=content)])
        try:
            provider.model = profile.get("model")
        except Exception:  # noqa: BLE001 - scripted provider may be read-only
            pass
        return provider, (), None, None
    if runtime.offline:
        return runtime._build_provider(tools, profile)

    from app.web.runtime import ProviderUnavailable

    try:
        config = effective_config(runtime.provider_env_file or ENV_FILE,
                                  profile_id=profile.get("id"))
        adapter = provider_adapter(config["provider"])
        if (not profile.get("base_url") or config["base_url"] != profile["base_url"]
                or adapter != profile.get("adapter")
                or adapter != provider_adapter(profile.get("provider"))
                or not profile.get("model")):
            raise ProviderUnavailable
    except (ValueError, OSError, TypeError):
        raise ProviderUnavailable from None
    return runtime._build_provider(tools, profile, config=config)


def _project_document(runtime, session_id, directory):
    loader = DefaultAgentsMdLoader()
    cache = None
    try:
        cache = ProjectContextCache(runtime.state.path)
    except Exception:  # noqa: BLE001 - locked prefix is still usable if load works
        cache = None
    try:
        if cache is not None:
            document, _ = cache.load_or_lock(session_id, directory, loader)
        else:
            document = loader.load(Path(directory))
    except Exception:
        document = loader.load(Path(directory))
    return document, cache


def _turn_prompt(runtime, session_id, run_id):
    try:
        rows = runtime.state.messages(session_id)
    except Exception:  # noqa: BLE001
        return ""
    for row in rows:
        if getattr(row, "turn_id", None) == run_id and row.role == "user":
            return row.content or ""
    return ""


def _pending_spec(runtime, call, turn_calls, rows_by_id, run_id, open_state):
    approval = _approval_for_call(runtime, call, open_state)
    response, index = _response_for_call(
        runtime, call, turn_calls, rows_by_id, run_id)
    raw = raw_call_arguments(runtime, call, for_execution=True)
    try:
        arguments = json.loads(raw)
    except (TypeError, ValueError):
        raise _run_conflict("tool call arguments are invalid for resume") from None
    if not isinstance(arguments, dict):
        raise _run_conflict("tool call arguments are invalid for resume")
    return (response, index, arguments, approval)


def restore_durable_run(runtime, run_id, *, on_event=None):
    """Rebuild and register one lost ``WebRun`` from durable SQLite rows."""

    from app.web.runtime import (
        AVAILABLE_TOOLS,
        DEFAULT_PERMISSION,
        PERMISSIONS,
        READ_TOOLS,
        ProviderUnavailable,
        RunConflict,
        RunNotFound,
        WEB_PROMPT,
        WebRun,
    )

    turn = runtime.state.find_turn(run_id)
    if turn is None:
        raise RunNotFound(run_id)
    session_id = turn.session_id
    session = runtime.state.load_session(session_id)
    if session is None:
        raise RunNotFound(run_id)
    if session.status in TERMINAL_SESSION_STATUSES:
        raise RunConflict("session is not runnable")
    with runtime._runs_lock:
        active_id = runtime._active.get(session_id)
        if active_id and active_id != run_id:
            active = runtime._runs.get(active_id)
            if active is not None and active.status in {"running", "waiting_approval"}:
                raise RunConflict("session already has an active turn")
    try:
        latest = runtime.state.call("latest_turn", session_id)
    except Exception:  # noqa: BLE001
        latest = None
    if latest is None or latest.id != run_id:
        raise RunConflict("run is not the active turn")
    try:
        open_state = runtime.state.call("load_open_turn", session_id)
    except (StateError, ConflictError, NotFoundError):
        raise RunConflict("session turn state is inconsistent") from None
    if open_state is None:
        raise RunConflict("run is not resumable")
    status = str(getattr(open_state.status, "value", open_state.status))
    if status not in {"waiting_approval", "open"}:
        raise RunConflict("run is not resumable")
    try:
        directory = runtime.state.session_directory(session_id)
    except Exception:
        raise RunConflict("session directory is unavailable") from None

    calls = runtime.state.list_tool_calls(session_id)
    turn_calls = [call for call in calls if getattr(call, "turn_id", None) == run_id]
    calls_by_id = {call.id: call for call in calls}
    meta = load_turn_meta(runtime, run_id)
    if meta is not None:
        selected_tools = list(meta["selected_tools"] or [])
        permission = meta["permission"]
        profile = meta["profile"]
        attachments = list(meta["attachments"] or [])
        skills = list(meta["skills"] or [])
        prompt = meta["prompt"]
        if permission not in PERMISSIONS:
            raise RunConflict("stored permission is invalid")
        if (not isinstance(selected_tools, list)
                or not set(selected_tools) <= set(AVAILABLE_TOOLS)):
            raise RunConflict("stored tool selection is invalid")
        if not isinstance(profile, dict):
            raise RunConflict("stored model config is invalid")
    else:
        if not runtime.offline:
            # A legacy turn is still browsable, but cannot prove where a live
            # provider continuation would send its transcript.
            raise ProviderUnavailable
        selected_tools = sorted({
            call.tool_name for call in turn_calls
            if call.tool_name in AVAILABLE_TOOLS
        })
        if not selected_tools:
            selected_tools = sorted(READ_TOOLS)
        permission = DEFAULT_PERMISSION
        profile = runtime.profile_for(None)
        attachments = []
        skills = []
        prompt = None
    try:
        tools = runtime.tools_for(selected_tools, permission, workspace=directory)
    except ValueError:
        raise RunConflict("stored tool selection is invalid") from None
    provider, private_values, client, connection = _resume_provider(
        runtime, tools, profile, selected_tools,
        has_assistant=bool(getattr(open_state, "iteration", 0)),
    )
    try:
        session_values = runtime._remember_private_values(session_id, private_values)
        tools.private_values = session_values
        project_document, cache = _project_document(runtime, session_id, directory)
        prefix = build_project_prefix(WEB_PROMPT, project_document)
        prefix_hash = prefix_digest(prefix, tools.schemas)
        if cache is not None:
            try:
                cache.record_prefix(session_id, prefix_hash)
            except Exception:  # noqa: BLE001 - locked snapshot still runs
                pass
        try:
            runtime.state.update_session(
                session_id, agents_md_version=project_document.version,
                prefix_hash=prefix_hash)
        except (StateError, ConflictError, NotFoundError):
            pass
        if prompt is None:
            prompt = _turn_prompt(runtime, session_id, run_id)
        if meta is None:
            skills = [skill.name for skill in selected_skills(prompt or "", project_document)]
        transcript = _restore_transcript(
            runtime.state, session_id, run_id, skills, project_document)
        messages = transcript["messages"]
        sources = transcript["sources"]
        current_user_index = transcript["current_user_index"]
        rows_by_id = transcript["rows_by_id"]

        model_calls = runtime.state.model_calls(session_id, turn_id=run_id)
        tokens = sum(
            call.total_tokens for call in model_calls
            if isinstance(getattr(call, "total_tokens", None), int)
            and not isinstance(getattr(call, "total_tokens", None), bool)
        )
        tool_call_count = sum(
            1 for call in turn_calls if call.status in {"completed", "failed", "denied"})
        used_ids = [
            original_call_id(call.id, run_id) or call.id for call in turn_calls
        ]
        raw_approvals = runtime.state.call("list_approvals", session_id) or ()
        consumed = []
        for row in raw_approvals:
            if getattr(row, "turn_id", None) != run_id:
                continue
            call = calls_by_id.get(row.call_id)
            if call is not None and call.status != "awaiting_approval":
                consumed.append(row.id)

        pending_spec = None
        restored_response = None
        restored_index = 0
        run_status = "running"
        if status == "waiting_approval":
            call = calls_by_id.get(getattr(open_state, "pending_call_id", None))
            if call is None:
                raise RunConflict("pending call is missing")
            pending_spec = _pending_spec(
                runtime, call, turn_calls, rows_by_id, run_id, open_state)
            run_status = "waiting_approval"
        else:
            open_calls = [
                calls_by_id[identifier]
                for identifier in (getattr(open_state, "open_call_ids", ()) or ())
                if identifier in calls_by_id
            ]
            first = None
            for call in open_calls:
                if call.status in {"pending", "awaiting_approval", "approved"}:
                    first = call
                    break
                if call.status == "dispatched":
                    raise RunConflict("tool call is no longer resumable")
            if first is not None:
                if first.status in {"awaiting_approval", "approved"}:
                    state_hint = (open_state if getattr(
                        open_state, "pending_call_id", None) == first.id else None)
                    pending_spec = _pending_spec(
                        runtime, first, turn_calls, rows_by_id, run_id, state_hint)
                    if first.status == "approved":
                        approval = pending_spec[3]
                        if getattr(approval, "status", None) != "approved":
                            raise RunConflict("approval required")
                    run_status = "waiting_approval"
                else:
                    restored_response, restored_index = _response_for_call(
                        runtime, first, turn_calls, rows_by_id, run_id)

        context = create_context_manager(budget=None)
        summary_sink = lambda text: runtime.state.append_message(
            session_id, "summary", text, session_values)
        runtime._bind_write_compensation(tools, session_id, run_id, directory)
        recorder = DurableTurnRecorder(
            runtime.state, session_id, run_id, runtime._provider_name(provider),
            runtime._resolved_model(provider, profile), session_values)
        engine = WebTurnEngine(
            run_id=run_id,
            session_id=session_id,
            provider=provider,
            tools=tools,
            approvals=runtime.approvals,
            system_prompt=WEB_PROMPT,
            on_event=on_event,
            subagents=runtime.subagents,
            recorder=recorder,
            context=context,
            context_prefix=prefix,
            history_messages=messages,
            history_sources=sources,
            extra_messages=[],
            token_budget=context.budget,
            summary_sink=summary_sink,
            prefix_hash=prefix_hash,
        )
        engine.restore(
            messages=messages,
            history_sources=sources,
            current_user_index=current_user_index,
            iteration=getattr(open_state, "iteration", 0) or 0,
            used_ids=used_ids,
            tokens=tokens,
            tool_calls=tool_call_count,
            consumed_approval_ids=consumed,
            pending=pending_spec,
            restored_response=restored_response,
            restored_index=restored_index,
        )
        now = int(time.time() * 1000)
        run = WebRun(
            run_id, session_id, prompt or "", tools, engine, provider, client,
            session_values, run_status, now, now, outcome=None, on_event=on_event,
            permission=permission, profile=profile, attachments=attachments,
            restored=True,
        )
        tools.delegator = lambda call_id, arguments: runtime.subagents.delegate(
            session_id=run.session_id,
            parent_run_id=run.id,
            parent_call_id=call_id,
            arguments=arguments,
            tools=tools,
            on_event=lambda kind, payload: engine.emit(kind, **payload),
            provider_factory=lambda: runtime._build_subagent_provider(profile, connection),
        )
        with runtime._runs_lock:
            existing = runtime._runs.get(run_id)
            if existing is not None:
                runtime._discard_client(client)
                return existing
            active_id = runtime._active.get(session_id)
            if active_id and active_id != run_id:
                active = runtime._runs.get(active_id)
                if active is not None and active.status in {"running", "waiting_approval"}:
                    runtime._discard_client(client)
                    raise RunConflict("session already has an active turn")
            runtime._runs[run_id] = run
            runtime._active[session_id] = run_id
        return run
    except BaseException:
        runtime._discard_client(client)
        raise
