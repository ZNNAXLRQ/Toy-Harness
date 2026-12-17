"""A suspendable model/tool turn for the Web entry point.

The existing :class:`app.core.agent.Agent` loop is deliberately synchronous: a
sensitive tool is approved (or denied) inside the same call.  Web approval must
outlive one HTTP request, so this engine exposes two entry points:

``start``
    Run from the user prompt until the model needs no more tools, fails, or a
    sensitive tool requires approval.  A waiting turn returns without executing
    the tool and without emitting ``agent_end``.

``resume``
    Consume exactly one already-decided approval, execute the approved tool at
    most once, then continue the *same* message history and the same model turn.

Consumption is guarded by the owning run's lock (see ``app.web.runtime``) and
by the ``consumed_approval_ids`` set here.  A single model turn may queue more
than one approval (one per sensitive call), so consumption is tracked per
approval id rather than per turn.  The underlying registry also requires the
call id to be explicitly marked approved before dispatch, so a bug in the
suspend path cannot silently bypass the approval gate.
"""

from __future__ import annotations

import asyncio
from app.core.context_history import snapshot
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import RLock
from typing import Any, Callable

from app.common.api.context_manager import ContextBudgetExceeded, HistoryInfo
from app.common.exception import ConflictError, StateError
from app.common.model.runtime import ModelResponse, ToolResult
from app.common.security import redact, redact_value
from app.core.loop.approval_store import (
    APPROVED,
    DENIED,
    PENDING,
    ProcessApproval,
    ProcessApprovalStore,
)

WAITING_APPROVAL = "waiting_approval"
COMPLETED = "completed"
FAILED = "failed"
RUNNING = "running"
OPEN_RESTORED = "open_restored"


class TurnConflict(Exception):
    """The turn is not waiting, or the approval belongs to another turn."""


@dataclass(frozen=True)
class TurnOutcome:
    status: str
    content: str = ""
    error: str | None = None
    tokens: int = 0
    tool_calls: int = 0
    iterations: int = 0
    pending_call_id: str | None = None
    pending_approval_id: str | None = None


@dataclass
class _Pending:
    response: ModelResponse
    index: int
    arguments: dict[str, Any]
    approval: ProcessApproval


class WebTurnEngine:
    def __init__(
        self,
        *,
        run_id: str,
        session_id: str,
        provider,
        tools,
        approvals: ProcessApprovalStore,
        system_prompt: str,
        on_event: Callable[[dict], None] | None = None,
        max_iterations: int = 15,
        subagents=None,
        recorder=None,
        context=None,
        context_prefix=None,
        history_messages=None,
        history_sources=None,
        extra_messages=None,
        token_budget: int | None = None,
        summary_sink: Callable[[str], None] | None = None,
        prefix_hash: str | None = None,
    ) -> None:
        if not isinstance(max_iterations, int) or isinstance(max_iterations, bool) or max_iterations < 1:
            raise ValueError("max_iterations must be a positive integer")
        self.run_id = run_id
        self.session_id = session_id
        self.provider = provider
        self.tools = tools
        self.approvals = approvals
        self.system_prompt = system_prompt
        self.on_event = on_event
        self.max_iterations = max_iterations
        self.subagents = subagents
        self.recorder = recorder
        # The stable prefix never changes inside one run.  Project instructions
        # and the skill catalog live here; selectable skill bodies stay in
        # user-role messages so they cannot masquerade as system instructions.
        self.context = context
        self.context_prefix = list(context_prefix) if context_prefix else [
            {"role": "system", "content": system_prompt}
        ]
        self.prefix = self.context_prefix
        self.prefix_hash = prefix_hash
        self.token_budget = token_budget
        self.summary_sink = summary_sink
        self.history_messages = list(history_messages or ())
        self.history_sources = [tuple(source) for source in (history_sources or ())]
        if history_sources is not None and len(self.history_sources) != len(self.history_messages):
            raise ValueError("history sources must match history messages")
        self._persisted_count = 0
        self.extra_messages = list(extra_messages or ())
        self.last_prepared = None
        self._persisted_summaries: set[str] = set()
        self._effective_summary: str | None = None
        for (_, role, _), message in zip(self.history_sources, self.history_messages):
            if role != "summary":
                # A user prompt that merely starts with the summary marker is
                # ordinary input; only persisted summary metadata counts.
                continue
            content = str(message.get("content") or "")
            if content.startswith("[历史摘要]"):
                content = content[len("[历史摘要]"):].lstrip(" ")
            self._persisted_summaries.add(content)
            self._effective_summary = content
        self._current_user_index: int | None = None
        self.messages: list[dict] = []
        self.trace: list[dict] = []
        self.tokens = 0
        self.tool_calls = 0
        self.iteration = 0
        self.used_ids: set[str] = set()
        self.status = "idle"
        self.pending: _Pending | None = None
        self.consumed_approval_ids: set[str] = set()
        self.restored_response: ModelResponse | None = None
        self.restored_index = 0
        self._emit_lock = RLock()
        self._joined_subagents = False
        # Monotonic count of background observations appended to ``messages``.
        # The closing branch compares it with the count taken just before the
        # model request, so a result that landed while the answer was generated
        # is never silently dropped (and nothing is re-asked without one).
        self._merged_results = 0

    # --- public entry points ------------------------------------------
    def start(self, prompt: str) -> TurnOutcome:
        if self.status != "idle":
            raise TurnConflict("turn is not idle")
        history = [dict(message) for message in self.history_messages]
        if not history or history[-1].get("role") != "user":
            # Standalone use or a history that does not yet include the persisted
            # current prompt.  ``start_turn`` normally wrote it before the engine
            # was built, so this branch must not duplicate the same user message.
            history.append({"role": "user", "content": prompt})
        self._current_user_index = len(history) - 1
        self._persisted_count = len(self.history_sources)
        if self.extra_messages:
            # Explicit project-skill bodies follow the current user prompt as
            # reference data, never as a system/prefix instruction.
            history.extend(dict(message) for message in self.extra_messages)
        self.messages = history
        self.status = RUNNING
        self.emit("user_query", content=prompt)
        return self._drive()

    def resume(self, approval_id: str | None = None) -> TurnOutcome:
        if self.status != WAITING_APPROVAL or self.pending is None:
            raise TurnConflict("turn is not waiting for approval")
        pending = self.pending
        approval = self.approvals.get(pending.approval.id)
        if approval is None:
            raise TurnConflict("approval record is missing")
        if approval_id is not None and approval.id != approval_id:
            raise TurnConflict("approval does not belong to the pending call")
        if approval.call_id != pending.approval.call_id or approval.session_id != self.session_id:
            raise TurnConflict("approval does not belong to this turn")
        if approval.run_id != self.run_id:
            raise TurnConflict("approval belongs to another run")
        # Only the *current* approval may be consumed; earlier approvals in the
        # same turn were already dispatched by an earlier resume.
        if approval.id in self.consumed_approval_ids:
            raise TurnConflict("approval was already consumed")
        if approval.status == PENDING:
            raise TurnConflict("approval is not decided")
        if approval.status == DENIED:
            self.pending = None
            self.emit("approval_decided", approval_id=approval.id, call_id=approval.call_id,
                      name=approval.tool_name, decision=approval.status,
                      actor=approval.decided_by or "web-user")
            self._deny_pending_calls(pending.response, pending.index, pending.arguments)
            return self._finish(False, "", "Tool approval denied")
        if approval.status != APPROVED:
            raise TurnConflict("approval has an unknown status")
        self.consumed_approval_ids.add(approval.id)
        self.status = RUNNING
        self.pending = None
        self.emit("approval_decided", approval_id=approval.id, call_id=approval.call_id,
                  name=approval.tool_name, decision=approval.status,
                  actor=approval.decided_by or "web-user")
        try:
            call = pending.response.tool_calls[pending.index]
            try:
                self._begin_call(call.id)
            except (ConflictError, StateError):
                # The durable CAS claim lost: another executor already
                # dispatched this call (or the turn is no longer dispatchable).
                # Do not execute and do not settle the shared turn as a local
                # failure; report a conflict to this caller instead.
                self.pending = pending
                self.status = WAITING_APPROVAL
                self.consumed_approval_ids.discard(approval.id)
                raise TurnConflict("tool call is no longer dispatchable")
            except Exception:
                return self._finish(False, "", "Tool approval denied")
            self.emit("tool_start", iteration=self.iteration, call_id=call.id,
                      name=call.name, raw_arguments=call.arguments)
            started = time.monotonic()
            self.tool_calls += 1
            self.tools.approve_call(call.id)
            result = self.tools.execute(call.id, call.name, pending.arguments)
            self._finish_call(call.id, result)
            self._record_result(call, pending.arguments, result, started)
            if result.status == "denied":
                self._deny_pending_calls(pending.response, pending.index, pending.arguments)
                return self._finish(False, "", "Tool approval denied")
            outcome = self._process_calls(pending.response, pending.index + 1)
            return outcome if outcome is not None else self._drive()
        except Exception as error:
            return self._finish(False, "", redact(f"{type(error).__name__}: {error}"))

    # --- durable restore ----------------------------------------------
    def restore(
        self,
        *,
        messages: list[dict],
        history_sources: list[tuple[int, str, str]],
        current_user_index: int,
        iteration: int = 0,
        used_ids=(),
        tokens: int = 0,
        tool_calls: int = 0,
        consumed_approval_ids=(),
        pending: tuple[ModelResponse, int, dict[str, Any], ProcessApproval] | None = None,
        restored_response: ModelResponse | None = None,
        restored_index: int = 0,
    ) -> None:
        """Rehydrate a durable turn reconstructed from SQLite after a restart.

        The caller has already rebuilt the provider, tool view, stable prefix
        and wire transcript.  A turn parked on approval is restored into the
        regular ``resume`` path; a turn that crashed before/after an
        undispatched call is restored into ``resume_restored`` so an explicit
        resume call claims and continues it without re-running the model turn.
        """

        if len(history_sources) != len(messages):
            raise ValueError("history sources must match history messages")
        self.messages = [dict(message) for message in messages]
        self.history_messages = list(self.messages)
        self.history_sources = [tuple(source) for source in history_sources]
        self.extra_messages = []
        self._persisted_count = len(self.messages)
        self._current_user_index = current_user_index
        self.iteration = iteration
        self.used_ids = set(used_ids)
        self.tokens = tokens
        self.tool_calls = tool_calls
        self.consumed_approval_ids = set(consumed_approval_ids)
        if pending is not None:
            response, index, arguments, approval = pending
            self.pending = _Pending(response, index, arguments, approval)
            self.restored_response = None
            self.restored_index = 0
            self.status = WAITING_APPROVAL
        else:
            self.pending = None
            self.restored_response = restored_response
            self.restored_index = restored_index
            self.status = OPEN_RESTORED

    def resume_restored(self, approval_id: str | None = None) -> TurnOutcome:
        """Continue a turn restored from SQLite in an explicit resume call."""

        if self.status == WAITING_APPROVAL and self.pending is not None:
            return self.resume(approval_id)
        if self.status != OPEN_RESTORED:
            raise TurnConflict("turn is not restored")
        self.status = RUNNING
        try:
            outcome = None
            if self.restored_response is not None:
                outcome = self._process_calls(self.restored_response, self.restored_index)
            self.restored_response = None
            return outcome if outcome is not None else self._drive()
        except TurnConflict:
            raise
        except Exception as error:
            return self._finish(False, "", redact(f"{type(error).__name__}: {error}"))

    # --- persistence hooks --------------------------------------------
    def _begin_call(self, call_id: str) -> None:
        if self.recorder is not None:
            self.recorder.begin_call(call_id)

    def _finish_call(self, call_id: str, result: ToolResult) -> None:
        if self.recorder is not None:
            self.recorder.finish_call(call_id, result)

    def _deny_call(self, call_id: str, message: str) -> None:
        if self.recorder is not None:
            self.recorder.deny_call(call_id, message)

    def _record_response(self, response: ModelResponse, model_call_id: str | None) -> None:
        if self.recorder is not None and model_call_id is not None:
            self.recorder.record_response(response, model_call_id)

    def _fail_model(self, model_call_id: str | None) -> None:
        if self.recorder is not None and model_call_id is not None:
            try:
                self.recorder.fail_model(model_call_id)
            except Exception:  # noqa: BLE001 - the turn failure is reported below
                pass

    # --- context ------------------------------------------------------
    def _context_sources(self) -> HistoryInfo:
        """Synthetic source metadata for the current in-memory transcript.

        Durable rows remain the source of truth at the start of a turn.  Inside
        a turn newly appended messages have no persisted seq yet, so monotonic
        indexes are used.  Every user message from an earlier turn is marked
        reviewed (droppable with a summary) while the current user prompt and
        explicitly selected skill bodies stay protected.
        """

        sources = []
        reviewed = set()
        protected = self._current_user_index
        persisted = min(self._persisted_count, len(self.history_sources), len(self.messages))
        temp_base = 1_000_000_000
        for index, message in enumerate(self.messages):
            if index < persisted:
                seq, role, message_id = self.history_sources[index]
            else:
                # In-turn messages have no persisted row yet.  They get an
                # independent temporary source whose id and sequence can never
                # be mistaken for a stored message sequence.
                seq = temp_base + (index - persisted)
                role = str(message.get("role") or "user")
                message_id = f"turn-{index - persisted + 1}"
            sources.append((seq, role, message_id))
            if role == "user" and protected is not None and index < protected:
                reviewed.add(seq)
        loader = getattr(self.recorder, "requirements", None)
        requirements = loader() if loader else {}
        reviewed.update(requirements.get("reviewed_seqs", ()))
        return HistoryInfo(tuple(sources), {**requirements, "reviewed_seqs": sorted(reviewed)},
                           tuple(self.tools.schemas), self.run_id)

    def _prepare_context(self) -> list[dict]:
        if self.context is None:
            return [*self.prefix, *self.messages]
        history = self._context_sources()
        budget = self.token_budget or getattr(self.context, "budget", 32000)
        reserved = max(1, budget // getattr(self.context, "reserved_ratio", 8))
        try:
            prepared = self._select_context(history)
        except ContextBudgetExceeded:
            if hasattr(self.recorder, "blocked_context"):
                self.recorder.blocked_context(snapshot(history, budget, reserved, self.prefix_hash,
                                                       blocked="budget_exceeded"))
            raise
        self.context_snapshot = snapshot(history, budget, reserved, self.prefix_hash, prepared)
        if not self.context_snapshot["coverage_passed"]:
            if hasattr(self.recorder, "blocked_context"):
                self.recorder.blocked_context(self.context_snapshot)
            raise ContextBudgetExceeded("有效要求缺失或内容不符，已停止发送。")
        self.last_prepared = prepared
        self._persist_summary(prepared)
        return [*prepared.prefix, *prepared.messages]

    def _select_context(self, history):
        prepare_sync = getattr(self.context, "prepare_sync", None)
        if callable(prepare_sync):
            prepared = prepare_sync(
                self.session_id, self.prefix, self.messages,
                budget=self.token_budget, history=history,
            )
        else:
            coroutine = self.context.prepare(
                self.session_id, self.prefix, self.messages,
                budget=self.token_budget, history=history,
            )
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                prepared = asyncio.run(coroutine)
            else:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    prepared = pool.submit(asyncio.run, coroutine).result()
        return prepared

    def _persist_summary(self, prepared):
        if (prepared.summary and self.summary_sink is not None
                and prepared.summary != self._effective_summary
                and prepared.summary not in self._persisted_summaries):
            try:
                row = self.summary_sink(prepared.summary)
                self.context_snapshot["summary_message_id"] = getattr(row, "id", None)
            except Exception as error:  # noqa: BLE001 - history is still usable
                self.emit("context_summary_failed",
                          error=redact(f"{type(error).__name__}: {error}"))
            else:
                self._persisted_summaries.add(prepared.summary)
                self._effective_summary = prepared.summary

    # --- model/tool drive ---------------------------------------------
    def _drive(self) -> TurnOutcome:
        try:
            for iteration in range(self.iteration + 1, self.max_iterations + 1):
                self.iteration = iteration
                self._merge_subagent_results()
                observed = self._merged_results
                model_call_id = None
                try:
                    request_messages = self._prepare_context()
                    if self.recorder is not None:
                        if self.context is not None and hasattr(self.recorder, "blocked_context"):
                            model_call_id = self.recorder.begin_model(self.context_snapshot)
                        else:
                            model_call_id = self.recorder.begin_model()
                except ContextBudgetExceeded as error:
                    self._fail_model(model_call_id)
                    return self._finish(False, "", redact(str(error)))
                except Exception:
                    self._fail_model(model_call_id)
                    raise
                try:
                    response = self.provider.complete(request_messages, self.tools.schemas)
                except Exception:
                    self._fail_model(model_call_id)
                    raise
                self.tokens += response.tokens
                if self.context is not None:
                    self.context.record_usage(response.tokens)
                serial_calls = [call.to_message() for call in response.tool_calls]
                self.emit("model_response", iteration=iteration, content=response.content,
                          finish_reason=response.finish_reason, tool_calls=serial_calls)
                if response.finish_reason in {"length", "content_filter"}:
                    self._record_response(response, model_call_id)
                    return self._finish(False, response.content or "", "Incomplete model response")
                if not response.tool_calls:
                    self._record_response(response, model_call_id)
                    self.messages.append({"role": "assistant", "content": response.content or ""})
                    # A background run may finish while the parent model is
                    # composing its answer.  Join once (bounded, waiting-approval
                    # runs excluded); when that added results the model saw no
                    # part of, spend one remaining iteration on a final answer
                    # that includes them.
                    self._join_subagents()
                    if self._merged_results > observed and iteration < self.max_iterations:
                        # The next round may delegate again: allow the closing
                        # branch (and ``_finish``) to join those new runs too.
                        self._joined_subagents = False
                        continue
                    return self._finish(True, response.content or "")
                ids = [call.id for call in response.tool_calls]
                if any(not identifier or identifier in self.used_ids for identifier in ids) or len(set(ids)) != len(ids):
                    raise ValueError("Tool call IDs must be non-empty and unique within a run")
                self.used_ids.update(ids)
                self._record_response(response, model_call_id)
                assistant = {"role": "assistant", "content": response.content, "tool_calls": serial_calls}
                if response.reasoning_content is not None:
                    assistant["reasoning_content"] = response.reasoning_content
                self.messages.append(assistant)
                outcome = self._process_calls(response, 0)
                if outcome is not None:
                    return outcome
            return self._finish(False, "", "Maximum iterations reached without completion")
        except TurnConflict:
            raise
        except Exception as error:
            return self._finish(False, "", redact(f"{type(error).__name__}: {error}"))

    def _process_calls(self, response: ModelResponse, start: int) -> TurnOutcome | None:
        for index in range(start, len(response.tool_calls)):
            call = response.tool_calls[index]
            try:
                arguments = json.loads(call.arguments)
                if not isinstance(arguments, dict):
                    raise TypeError("Tool arguments must be a JSON object")
            except Exception as error:
                self.emit("tool_start", iteration=self.iteration, call_id=call.id,
                          name=call.name, raw_arguments=call.arguments)
                started = time.monotonic()
                self.tool_calls += 1
                result = ToolResult("error", f"Tool error ({type(error).__name__}): {error}")
                try:
                    self._begin_call(call.id)
                except Exception:
                    pass
                else:
                    self._finish_call(call.id, result)
                self._record_result(call, None, result, started)
                continue
            decide = getattr(self.tools, "approval_decision", None)
            decision = (decide(call.name, arguments) if callable(decide)
                        else ("approval" if call.name in self.tools.approval_tools
                              and call.name in self.tools.enabled else "direct"))
            if decision == "deny":
                # An unavailable tool or an unauthorized target.  The registry
                # never sees it and no approval is queued, whatever the
                # permission mode selected for this turn.
                self.emit("tool_start", iteration=self.iteration, call_id=call.id,
                          name=call.name, raw_arguments=call.arguments)
                started = time.monotonic()
                self.tool_calls += 1
                result = ToolResult(
                    "denied",
                    "Tool target is not available or outside the server-authorized workspace; "
                    "the operation was refused.",
                    False,
                )
                self._deny_call(call.id, "Tool target is not available or outside the "
                                         "server-authorized workspace.")
                self._record_result(call, arguments, result, started)
                self._skip_remaining(response, index)
                return self._finish(False, "Operation refused; the turn was stopped without using another tool.",
                                    "Tool approval denied")
            if call.name in self.tools.approval_tools and call.name in self.tools.enabled:
                problem = self.tools.validate(call.name, arguments)
                if problem is not None:
                    self.emit("tool_start", iteration=self.iteration, call_id=call.id,
                              name=call.name, raw_arguments=call.arguments)
                    started = time.monotonic()
                    self.tool_calls += 1
                    result = ToolResult("error", problem)
                    try:
                        self._begin_call(call.id)
                    except Exception:
                        pass
                    else:
                        self._finish_call(call.id, result)
                    self._record_result(call, arguments, result, started)
                    continue
                if decision == "approval":
                    approval = self.approvals.request(
                        session_id=self.session_id,
                        run_id=self.run_id,
                        call_id=call.id,
                        tool_name=call.name,
                        arguments=call.arguments,
                        description=(f"{call.name}: {arguments.get('file_path', '')}"
                                     if isinstance(arguments.get("file_path"), str) else call.name),
                    )
                    self.pending = _Pending(response, index, arguments, approval)
                    self.status = WAITING_APPROVAL
                    self.emit("approval_required", iteration=self.iteration, call_id=call.id,
                              name=call.name, approval_id=approval.id, status=PENDING)
                    return TurnOutcome(
                        status=WAITING_APPROVAL,
                        tokens=self.tokens,
                        tool_calls=self.tool_calls,
                        iterations=self.iteration,
                        pending_call_id=call.id,
                        pending_approval_id=approval.id,
                    )
                # The selected permission policy releases this tool for this
                # enabled, authorized, canonical-workspace call only.  The
                # registry still needs the exact call id marked once.
                approve = getattr(self.tools, "approve_call", None)
                if callable(approve):
                    approve(call.id)
            self._begin_call(call.id)
            self.emit("tool_start", iteration=self.iteration, call_id=call.id,
                      name=call.name, raw_arguments=call.arguments)
            started = time.monotonic()
            self.tool_calls += 1
            result = self.tools.execute(call.id, call.name, arguments)
            self._finish_call(call.id, result)
            self._record_result(call, arguments, result, started)
            if result.status == "denied":
                self._skip_remaining(response, index)
                return self._finish(False, "Operation refused; the turn was stopped without using another tool.",
                                    "Tool approval denied")
        return None

    def _record_result(self, call, arguments, result: ToolResult, started: float) -> None:
        if result.approved is not None:
            self.emit("approval_result", call_id=call.id, name=call.name, approved=result.approved)
        self.emit("tool_end", call_id=call.id, name=call.name, arguments=arguments,
                  status=result.status, result=result.to_dict(),
                  elapsed_seconds=round(time.monotonic() - started, 4))
        self.messages.append({"role": "tool", "content": result.to_content(), "tool_call_id": call.id})

    def _skip_remaining(self, response: ModelResponse, index: int) -> None:
        for call in response.tool_calls[index + 1:]:
            result = ToolResult("denied", "Skipped because an earlier operation was refused.", False)
            self._deny_call(call.id, "Skipped because an earlier operation was refused.")
            self.emit("tool_skipped", call_id=call.id, name=call.name, status=result.status)
            self.messages.append({"role": "tool", "content": result.to_content(), "tool_call_id": call.id})

    def _deny_pending_calls(self, response: ModelResponse, index: int, arguments) -> None:
        """Deny the waiting call and every later call without dispatching any."""

        for call in response.tool_calls[index:]:
            result = ToolResult("denied", "Operation denied by the approver.", False)
            self._deny_call(call.id, "Operation denied by the approver.")
            self.emit("tool_skipped", call_id=call.id, name=call.name, status=result.status)
            self.messages.append({"role": "tool", "content": result.to_content(), "tool_call_id": call.id})

    # --- subagent result merging --------------------------------------
    def _merge_subagent_results(self) -> int:
        """Append newly finished background results to the model input.

        Results are merged once per run: a refresh just re-reads the process-local
        records, so it can never re-dispatch a subagent.  Returns how many new
        observations the model has not seen yet.
        """

        if self.subagents is None:
            return 0
        try:
            observations = self.subagents.take_finished(self.run_id)
        except Exception:  # noqa: BLE001 - 汇合失败不能拖垮父轮
            return 0
        for observation in observations:
            self.messages.append({
                "role": "system",
                "content": "Background subagent result: " + observation,
            })
        self._merged_results += len(observations)
        return len(observations)

    def _join_subagents(self) -> int:
        """Bounded wait for background runs before the parent turn finalizes.

        ``waiting_approval`` runs are suspended and intentionally not joined: the
        parent must return so the approval can be decided from the Web queue.
        Each observation is merged once (``take_finished`` pops it), and the flag
        only suppresses a second wait inside the same closing step, so a re-asked
        answer can still join runs started by that later model request.
        """

        if self.subagents is None or self._joined_subagents:
            return 0
        self._joined_subagents = True
        try:
            self.subagents.wait_for_parent(self.run_id)
        except Exception:  # noqa: BLE001 - 汇合失败不能拖垮父轮
            return 0
        return self._merge_subagent_results()

    def trace_events(self) -> list[dict]:
        """Snapshot the event trace; a background subagent may emit concurrently."""

        with self._emit_lock:
            return list(self.trace)

    # --- events / finish ----------------------------------------------
    def emit(self, kind: str, **details) -> None:
        with self._emit_lock:
            event = redact_value({
                "seq": len(self.trace) + 1,
                "run_id": self.run_id,
                "timestamp": time.time(),
                "kind": kind,
                **details,
            })
            self.trace.append(event)
            if self.on_event is not None:
                self.on_event(event)

    def _finish(self, success: bool, content: str, error: str | None = None) -> TurnOutcome:
        self.status = COMPLETED if success else FAILED
        self.pending = None
        self._join_subagents()
        if self.recorder is not None:
            try:
                self.recorder.finish(success, error)
            except Exception as sink_error:  # noqa: BLE001 - history cannot mask the turn result
                success = False
                error = redact(f"State persistence failed: {type(sink_error).__name__}: {sink_error}")
                self.status = FAILED
        try:
            self.emit("agent_end", success=success, content=content, error=error)
        except Exception as sink_error:
            success = False
            self.status = FAILED
            error = redact(f"Event delivery failed: {type(sink_error).__name__}: {sink_error}")
        return TurnOutcome(
            status=self.status,
            content=content,
            error=error,
            tokens=self.tokens,
            tool_calls=self.tool_calls,
            iterations=self.iteration,
        )
