import inspect
import json
import re
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from uuid import uuid4

from app.common.api.runtime import LLMProvider
from app.common.model.runtime import ModelResponse, ToolCall, ToolResult
from app.core.loop import (
    ApprovalConflict,
    ApprovalNotFound,
    ProcessApprovalStore,
    TurnConflict,
    WebTurnEngine,
)
from app.core.provider import FakeProvider, OpenAIProvider, normalize_base_url
from app.core.subagent import DELEGATABLE_TOOLS, WorkspaceClaims
from app.tools.registry import create_builtin_registry, validate_arguments
from app.tools.workspace import Workspace

from app.web.redaction import WEB_PROMPT, public_data, public_text as _public_text
from app.web.subagents import DELEGATE_SCHEMA, DELEGATE_TOOL, SubagentService, public_subagent

READ_TOOLS = frozenset({"read_file", "list_files"})
APPROVAL_TOOLS = frozenset({"write_file"})
AVAILABLE_TOOLS = READ_TOOLS | APPROVAL_TOOLS | {DELEGATE_TOOL}

_TARGET_FIELDS = {
    "read_file": "file_path",
    "write_file": "file_path",
    "list_files": "directory",
}



def create_web_client(env_file=None):
    """Build a per-turn Web client from the settings snapshot.

    Unlike the CLI factory this never loads values into ``os.environ``.  The
    settings page may therefore be applied on the next Web turn without
    changing the process-wide CLI/redaction configuration.
    """
    from openai import OpenAI
    from app.web.provider_settings import effective_config

    config = effective_config(env_file or Path(__file__).resolve().parents[2] / ".env")
    client = OpenAI(
        api_key=config["api_key"],
        base_url=normalize_base_url(config["base_url"], append_default=False),
        timeout=60.0,
        max_retries=0,
    )
    client._harness_model = config["model"]
    client._harness_api_key = config["api_key"]
    client._harness_base_url = config["base_url"]
    return client


# Compatibility seam for existing Web tests/integrations.  This is an alias to
# the one Web factory above, not the CLI factory from app.core.provider.
create_client = create_web_client


class _ClosableProvider:
    """Wrap the configured provider so subagent runs close their own client."""

    def __init__(self, provider, client):
        self._provider = provider
        self._client = client

    def complete(self, messages, tools):
        return self._provider.complete(messages, tools)

    def close(self):
        self._client.close()
        self._client = None


def public_text(text, private_values=()):
    """Compatibility seam: the Web redaction helpers live in app.web.redaction."""
    return _public_text(text, private_values)



class _CallGate:
    """Registry approval adapter: only explicitly approved call ids may run."""

    def __init__(self, tools):
        self.tools = tools

    def approve(self, request):
        with self.tools._lock:
            return request.call_id in self.tools.approved


class ReadOnlyTools:
    """Request-scoped Web tool view.

    The default selection stays read-only.  ``write_file`` can only be added by
    an explicit request/tool preference; even then the registry sees it as a
    sensitive tool and dispatches it only after :meth:`approve_call` marks the
    exact call id approved by the local queue.

    ``delegate_task`` is a Web-level tool (not a builtin registry tool): it is
    available only when the request explicitly enables it, and it always runs
    through :class:`app.web.subagents.SubagentService` with the tools enabled in
    this same turn.  Parent and subagent calls on the same normalized workspace
    path share one ``WorkspaceClaims`` instance, so conflicting reads/writes are
    serialized by the server rather than by model promises.
    """

    def __init__(self, workspace, enabled=None, *, subagents=None, claims=None):
        self._lock = RLock()
        self.approved: set[str] = set()
        self.scope = Workspace(workspace)
        self.registry = create_builtin_registry(workspace, approval=_CallGate(self))
        self.private_values = ()
        self.subagents = subagents
        self.claims = claims if claims is not None else WorkspaceClaims()
        self.delegator = None
        if enabled is None:
            self.enabled = set(READ_TOOLS)
        else:
            selected = set(enabled)
            if len(selected) != len(enabled) or not selected <= AVAILABLE_TOOLS:
                raise ToolSelectionError("Invalid Web tool selection")
            self.enabled = selected

    @property
    def approval_tools(self):
        return APPROVAL_TOOLS

    @property
    def all_schemas(self):
        """Every tool the Web surface can offer; ``enabled`` decides execution."""

        schemas = list(self.registry.schemas)
        if self.subagents is not None:
            schemas.append(DELEGATE_SCHEMA)
        return schemas

    @property
    def schemas(self):
        return [schema for schema in self.all_schemas if schema["function"]["name"] in self.enabled]

    @property
    def registered_names(self):
        """Names safe to project in public events (never the raw schema)."""

        return set(self.registry.definitions) | {DELEGATE_TOOL}

    def approve_call(self, call_id):
        with self._lock:
            self.approved.add(call_id)


    def validate(self, name, arguments):
        """Validate schema/signature/workspace before queueing an approval.

        Returns ``None`` when the call is ready for approval, or a stable error
        message that is safe to feed back to the model.
        """

        try:
            if name not in self.registry.definitions:
                raise ValueError("Unknown tool")
            validate_arguments(arguments, self.registry.definitions[name]["parameters"])
            inspect.signature(self.registry.functions[name]).bind(**arguments)
            if name in {"write_file", "run_python"}:
                self.scope.resolve(arguments["file_path"])
        except Exception:
            return "Tool arguments are invalid for this workspace."
        return None

    def _path_target(self, name, arguments):
        """Normalized workspace path for path-based tools (``None`` otherwise)."""

        field = _TARGET_FIELDS.get(name)
        if field is None or not isinstance(arguments, dict):
            return None
        value = arguments.get(field)
        if not isinstance(value, str) or not value:
            return None
        try:
            return str(self.scope.resolve(value))
        except (OSError, TypeError, ValueError):
            return None

    @staticmethod
    def _claim_is_recursive(name):
        """``list_files`` walks the whole subtree below its directory target."""

        return name == "list_files"

    def execute(self, call_id, name, arguments):
        if name not in self.enabled:
            return ToolResult("denied", "Tool is not available in this Web request.", False)
        if name == DELEGATE_TOOL:
            if self.delegator is None:
                return ToolResult("error", "Subagent delegation is not available in this process.")
            try:
                return self.delegator(call_id, arguments)
            except Exception:
                return ToolResult("error", "Subagent delegation failed.")
        if name in APPROVAL_TOOLS:
            with self._lock:
                if call_id not in self.approved:
                    return ToolResult("denied", "Operation requires approval before dispatch.", False)
        target = self._path_target(name, arguments)
        guard = (self.claims.claim(target, subtree=self._claim_is_recursive(name))
                 if target is not None else nullcontext())
        try:
            with guard:
                result = self.registry.execute(call_id, name, arguments)
                if result.status != "error":
                    return ToolResult(result.status, public_data(result.data, self.private_values),
                                      result.approved)
        except TimeoutError:
            return ToolResult("error", "Workspace target is busy; retry after the other operation.")
        except Exception:
            pass
        finally:
            if name in APPROVAL_TOOLS:
                with self._lock:
                    self.approved.discard(call_id)
        # Keep registry diagnostics, which can include paths and exceptions, out of the model history too.
        return ToolResult("error", "Read operation failed." if name in READ_TOOLS else "Tool operation failed.")


class ProviderUnavailable(Exception):
    pass


class ToolSelectionError(ValueError):
    pass


NOT_CONNECTED = "not_connected"


@contextmanager
def configured_provider(env_file=None):
    try:
        client = create_client() if env_file is None else create_client(env_file)
    except Exception:
        raise ProviderUnavailable from None
    with client:
        yield (OpenAIProvider(client, getattr(client, "_harness_model", None) or "deepseek-flash"),
               tuple(value for value in (getattr(client, "_harness_api_key", None),
                                          getattr(client, "_harness_base_url", None)) if value))


def offline_provider(selected=None):
    """Build the scripted provider using only the tools visible in this turn.

    ``write_file`` is never scripted implicitly: the default read-only turn
    stays exactly as before.  When the caller explicitly enables the
    approval-gated write tool, the scripted turn demonstrates a real
    suspend/decision/resume cycle against the configured workspace.
    """

    responses = []
    delegating = selected is not None and DELEGATE_TOOL in selected
    if delegating:
        responses.append(ModelResponse(
            tool_calls=[ToolCall(
                "offline-delegate", DELEGATE_TOOL,
                json.dumps({"prompt": "Review the workspace and summarize what you find."}),
            )],
            finish_reason="tool_calls",
        ))
    elif selected is not None and "write_file" in selected:
        responses.append(ModelResponse(
            tool_calls=[ToolCall(
                "offline-write-approval", "write_file",
                json.dumps({"file_path": "approval-demo.txt",
                            "content": "Offline approval demonstration."}),
            )],
            finish_reason="tool_calls",
        ))
    if not delegating and (selected is None or "list_files" in selected):
        responses.append(ModelResponse(
            tool_calls=[ToolCall("offline-list", "list_files", '{"directory":"."}')],
            finish_reason="tool_calls",
        ))
    responses.append(ModelResponse(
        content="Offline delegation finished. This is the parent turn summary." if delegating
        else "Offline demonstration finished. This is a scripted response."
    ))
    if delegating:
        # The parent joins the finished subagent at its answer boundary; a real
        # provider would simply be asked again with that result in context.  Keep
        # the scripted demo on the same path (same summary prefix) instead of
        # exhausting the script and failing the turn.
        responses.append(ModelResponse(
            content="Offline delegation finished. This is the parent turn summary. "
                    "Subagent: Offline subagent review complete."
        ))
    return FakeProvider(responses)


def offline_subagent_provider():
    """Scripted background subagent turn used by ``--offline`` Web mode."""

    return FakeProvider([
        ModelResponse(
            tool_calls=[ToolCall("offline-subagent-list", "list_files", '{"directory":"."}')],
            finish_reason="tool_calls",
            tokens=5,
        ),
        ModelResponse(content="Offline subagent review complete.", tokens=7),
    ])


def public_events(events, registered_names, private_values=()):
    # Project the in-memory events; never serialize prompts, model drafts, tool arguments/results or errors.
    fields = ("seq", "run_id", "timestamp", "kind", "iteration", "status", "approved", "success",
              "approval_id", "call_id", "decision", "actor", "subagent_run_id", "task_id", "depth",
              "tokens", "steps", "tools", "approval_status")
    projected = []
    for event in list(events):
        item = {field: event[field] for field in fields if field in event}
        if "summary" in event:
            item["summary"] = public_text(str(event["summary"] or ""), private_values)
        if "name" in event:
            item["name"] = event["name"] if event["name"] in registered_names else "unknown"
            if event.get("kind") in {"approval_required", "approval_decided"}:
                item["tool_name"] = item["name"]
        projected.append(item)
    return projected


def public_approval(approval, private_values=()):
    """Project one approval row without raw files, prompts or credentials."""

    try:
        arguments = json.loads(approval.arguments) if approval.arguments else None
    except (TypeError, ValueError):
        arguments = None
    if isinstance(arguments, dict) and approval.tool_name == "write_file":
        # The queue needs the target path, not the full file body.  Keeping the
        # body out of the Web read model is stricter than pattern redaction.
        arguments = {
            "file_path": public_text(str(arguments.get("file_path", "")), private_values),
            "content": "[REDACTED]",
            "content_characters": len(arguments.get("content", ""))
            if isinstance(arguments.get("content"), str) else 0,
        }
    else:
        arguments = public_data(arguments, private_values)
    return {
        "id": approval.id,
        "session_id": approval.session_id,
        "run_id": approval.run_id,
        "call_id": approval.call_id,
        "tool_name": approval.tool_name,
        "description": public_text(approval.description, private_values) if approval.description else None,
        "arguments": arguments,
        "status": approval.status,
        "decided_by": public_text(approval.decided_by, private_values) if approval.decided_by else None,
        "created_at": approval.created_at,
        "decided_at": approval.decided_at,
    }


def public_audit(entry):
    return {
        "id": entry.id,
        "session_id": entry.session_id,
        "actor": entry.actor,
        "action": entry.action,
        "detail": entry.detail,
        "created_at": entry.created_at,
    }


class RunConflict(Exception):
    """The requested run/session is not in a resumable state."""


class RunNotFound(Exception):
    """No Web run exists for the requested id."""


@dataclass
class WebRun:
    id: str
    session_id: str
    prompt: str
    tools: ReadOnlyTools
    engine: WebTurnEngine
    provider: object
    client: object | None
    private_values: tuple
    status: str
    created_at: int
    updated_at: int
    lock: RLock = field(default_factory=RLock)
    outcome: object | None = None
    on_event: Callable[[dict], None] | None = None

    def close_provider(self):
        client = self.client
        self.client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


class Runtime:
    def __init__(self, workspace, offline=False, fake_provider_factory: Callable[[], LLMProvider] | None = None,
                 provider_env_file=None, fake_subagent_factory: Callable[[], LLMProvider] | None = None):
        if fake_provider_factory is not None and not offline:
            raise ValueError("A fake provider factory requires offline mode")
        if fake_subagent_factory is not None and not offline:
            raise ValueError("A fake subagent provider factory requires offline mode")
        self.workspace = workspace
        self.offline = offline
        self.fake_provider_factory = fake_provider_factory or offline_provider
        self.fake_subagent_factory = fake_subagent_factory
        self.provider_env_file = provider_env_file
        self._uses_default_offline_provider = fake_provider_factory is None
        self.WEB_PROMPT = WEB_PROMPT
        self.approvals = ProcessApprovalStore()
        self.claims = WorkspaceClaims()
        self.subagents = SubagentService(self._build_subagent_provider, approvals=self.approvals,
                                         claims=self.claims)
        self.tools = ReadOnlyTools(workspace, subagents=self.subagents, claims=self.claims)
        self._runs: dict[str, WebRun] = {}
        self._active: dict[str, str] = {}
        self._runs_lock = RLock()

    @contextmanager
    def configured_provider_context(self, tools):
        if self.offline:
            provider = (self.fake_provider_factory(tools.enabled)
                        if self._uses_default_offline_provider else self.fake_provider_factory())
            yield provider, ()
            return
        with configured_provider(self.provider_env_file) as (provider, private_values):
            tools.private_values = private_values
            yield provider, private_values

    def _build_provider(self, tools):
        """Create the per-run provider without changing process-wide settings."""

        if self.offline:
            provider = (self.fake_provider_factory(tools.enabled)
                        if self._uses_default_offline_provider else self.fake_provider_factory())
            return provider, (), None
        try:
            client = (create_client() if self.provider_env_file is None
                      else create_client(self.provider_env_file))
        except Exception:
            raise ProviderUnavailable from None
        private_values = tuple(value for value in (getattr(client, "_harness_api_key", None),
                                                  getattr(client, "_harness_base_url", None)) if value)
        tools.private_values = private_values
        provider = OpenAIProvider(client, getattr(client, "_harness_model", None) or "deepseek-flash")
        return provider, private_values, client

    def _build_subagent_provider(self):
        """Create an isolated provider for one subagent run (fresh script/connection)."""

        if self.offline:
            factory = self.fake_subagent_factory or offline_subagent_provider
            return factory()
        try:
            client = (create_client() if self.provider_env_file is None
                      else create_client(self.provider_env_file))
        except Exception:
            raise ProviderUnavailable from None
        provider = OpenAIProvider(client, getattr(client, "_harness_model", None) or "deepseek-flash")
        return _ClosableProvider(provider, client)

    def directory(self):
        return self.directory_for(self.tools)

    @staticmethod
    def directory_for(tools):
        return [{"schema": schema,
                 "enabled": schema["function"]["name"] in tools.enabled,
                 "selectable": schema["function"]["name"] in AVAILABLE_TOOLS,
                 "delegatable": schema["function"]["name"] in DELEGATABLE_TOOLS}
                for schema in tools.all_schemas]

    def tools_for(self, selected):
        return ReadOnlyTools(self.workspace, selected, subagents=self.subagents, claims=self.claims)

    @staticmethod
    def public_text(text, private_values=()):
        return public_text(text, private_values)

    @staticmethod
    def public_events(events, registered_names, private_values=()):
        return public_events(events, registered_names, private_values)

    # --- subagent read models -----------------------------------------
    def subagent_rows(self, session_id=None, *, parent_run_id=None):
        return [public_subagent(row, self._private_values_for(row.session_id))
                for row in self.subagents.list_rows(session_id, parent_run_id=parent_run_id)]

    def subagent_row(self, run_id):
        row = self.subagents.get_row(run_id)
        return public_subagent(row, self._private_values_for(row.session_id)) if row is not None else None

    def cancel_subagent(self, run_id):
        """Request cancellation of one process-local subagent run."""

        row = self.subagents.cancel(run_id)
        return public_subagent(row, self._private_values_for(row.session_id))

    def directory_query(self, tools):
        run_id = uuid4().hex
        entries = [item["schema"]["function"] for item in self.directory_for(tools)
                   if item["schema"]["function"]["name"] in tools.enabled]
        names = [item["name"] for item in entries]
        response = "本轮可用工具：" + ("、".join(names) if names else "无")
        events = [
            {"seq": 1, "run_id": run_id, "kind": "directory_query_start", "success": True},
            {"seq": 2, "run_id": run_id, "kind": "directory_query_end", "success": True},
        ]
        return {"run_id": run_id, "success": True, "response": response, "tokens": 0,
                "tool_calls": 0, "iterations": 0, "error": None}, events

    @staticmethod
    def is_directory_query(prompt):
        normalized = re.sub(r"\s+", " ", prompt.strip().lower())
        normalized = re.sub(r"[？?!！。；;，,、]+$", "", normalized).strip()
        normalized = re.sub(r"^(?:请问|请|麻烦|能否|可以|could you|can you|please)\s*", "", normalized)
        chinese = re.fullmatch(
            r"(?:列出|显示|查看|告诉我)?(?:(?:本轮|当前|已启用)?可用工具|(?:本轮|当前|已启用)工具)(?:列表|目录)?(?:有哪些|是什么)?",
            normalized,
        )
        chinese = chinese or re.fullmatch(r"(?:你现在有什么|你有哪些)(?:本轮|当前|已启用)?可用工具", normalized)
        english = re.fullmatch(
            r"(?:what\s+tools\s+are\s+available|which\s+tools\s+are\s+available|(?:list|show|display)\s+(?:the\s+)?(?:available\s+)?tools|available\s+tools|tool\s+directory)",
            normalized,
            re.IGNORECASE,
        )
        return bool(chinese or english)

    @staticmethod
    def unavailable(capability):
        """Return the stable response for read models not wired to Web yet."""
        return 501, {"error": NOT_CONNECTED, "capability": capability}

    # --- public projections -------------------------------------------
    def public_result(self, run):
        outcome = run.outcome
        if outcome is None:
            error, success = "run_failed", False
            content, tokens, calls, iterations = "", 0, 0, 0
        else:
            success = outcome.status == "completed"
            content = outcome.content
            tokens = outcome.tokens
            calls = outcome.tool_calls
            iterations = outcome.iterations
            if success:
                error = None
            elif outcome.status == "waiting_approval":
                error = "approval_required"
            elif outcome.error == "Tool approval denied":
                error = "tool_denied"
            else:
                error = "run_failed"
        return {
            "run_id": run.id,
            "success": success,
            "response": public_text(content, run.private_values) if success else "",
            "tokens": tokens,
            "tool_calls": calls,
            "iterations": iterations,
            "error": error,
        }

    def pending_approval_for_run(self, run):
        if run.status != "waiting_approval":
            return None
        with run.lock:
            pending = run.engine.pending
        approval = self.approvals.get(pending.approval.id) if pending is not None else None
        return self.approval_view(approval) if approval is not None else None

    def run_envelope(self, run):
        envelope = {
            "result": self.public_result(run),
            "events": public_events(run.engine.trace_events(), run.tools.registered_names,
                                    run.private_values),
            "subagents": self.subagent_rows(run.session_id, parent_run_id=run.id),
            "session_id": run.session_id,
            "run_status": run.status,
            "status": run.status,
        }
        pending = self.pending_approval_for_run(run)
        if pending is not None:
            envelope["pending_approval"] = pending
            envelope["approval"] = pending
            envelope["approvals"] = [pending]
            envelope["pending_approval_id"] = pending["id"]
            envelope["pending_call_id"] = pending["call_id"]
        return envelope

    @staticmethod
    def http_status(run):
        if run.status in {"waiting_approval", "completed"}:
            return 200
        if run.outcome is not None and run.outcome.error == "Tool approval denied":
            return 403
        return 502

    def run(self, prompt, selected_tools=None, *, session_id=None):
        """Compatibility entry point used by the synchronous JSON route."""

        tools = self.tools_for(selected_tools)
        if self.is_directory_query(prompt):
            result, events = self.directory_query(tools)
            return 200, {"result": result, "events": events}
        run = self.start_run(prompt, selected_tools, session_id=session_id)
        return self.http_status(run), self.run_envelope(run)

    def approval_view(self, approval):
        view = public_approval(approval, self._private_values_for(approval.session_id))
        # A subagent approval is released by the background approval gate; only a
        # parent Web run has a suspended turn that ``/resume`` can continue.
        with self._runs_lock:
            view["resume_required"] = approval.run_id in self._runs
        return view

    def list_approvals(self, session_id=None, *, pending_only=False):
        rows = self.approvals.list_pending(session_id) if pending_only else self.approvals.list_all(session_id)
        return [self.approval_view(row) for row in rows]

    def _private_values_for(self, session_id):
        with self._runs_lock:
            for run in self._runs.values():
                if run.session_id == session_id:
                    return run.private_values
        return ()

    def list_audits(self, session_id=None, *, limit=100):
        return [public_audit(row) for row in self.approvals.list_audits(session_id, limit=limit)]

    # --- run lifecycle -------------------------------------------------
    def start_run(self, prompt, selected_tools=None, *, session_id=None, on_event=None):
        tools = self.tools_for(selected_tools)
        run_id = uuid4().hex
        session_id = session_id or run_id
        with self._runs_lock:
            active_id = self._active.get(session_id)
            if active_id is not None:
                active = self._runs.get(active_id)
                if active is not None and active.status in {"running", "waiting_approval"}:
                    raise RunConflict("session already has an active turn")
            provider, private_values, client = self._build_provider(tools)
            engine = WebTurnEngine(
                run_id=run_id,
                session_id=session_id,
                provider=provider,
                tools=tools,
                approvals=self.approvals,
                system_prompt=WEB_PROMPT,
                on_event=on_event,
                subagents=self.subagents,
            )
            now = int(time.time() * 1000)
            run = WebRun(run_id, session_id, prompt, tools, engine, provider, client,
                         private_values, "running", now, now, outcome=None, on_event=on_event)
            tools.delegator = lambda call_id, arguments: self.subagents.delegate(
                session_id=run.session_id,
                parent_run_id=run.id,
                parent_call_id=call_id,
                arguments=arguments,
                tools=tools,
                on_event=lambda kind, payload: engine.emit(kind, **payload),
            )
            self._runs[run_id] = run
            self._active[session_id] = run_id
        try:
            outcome = engine.start(prompt)
        except Exception:
            with run.lock:
                run.status = "failed"
                run.close_provider()
                with self._runs_lock:
                    if self._active.get(session_id) == run.id:
                        self._active.pop(session_id, None)
            raise
        with run.lock:
            run.outcome = outcome
            run.status = outcome.status
            run.updated_at = int(time.time() * 1000)
            if outcome.status not in {"waiting_approval"}:
                run.close_provider()
        return run

    def resume_run(self, run_id, approval_id=None, *, on_event=None):
        with self._runs_lock:
            run = self._runs.get(run_id)
        if run is None:
            raise RunNotFound(run_id)
        with run.lock:
            if run.status != "waiting_approval":
                raise RunConflict("run is not waiting for approval")
            if on_event is not None:
                run.engine.on_event = on_event
            try:
                outcome = run.engine.resume(approval_id)
            except TurnConflict:
                raise
            except Exception:
                run.status = "failed"
                run.close_provider()
                with self._runs_lock:
                    if self._active.get(run.session_id) == run.id:
                        self._active.pop(run.session_id, None)
                raise
            if outcome is None:
                raise RunConflict("resume produced no outcome")
            run.outcome = outcome
            run.status = outcome.status
            run.updated_at = int(time.time() * 1000)
            if outcome.status != "waiting_approval":
                run.close_provider()
                with self._runs_lock:
                    if self._active.get(run.session_id) == run.id:
                        self._active.pop(run.session_id, None)
            return run

    def decide_approval(self, approval_id, decision, *, actor="web-user", session_id=None):
        approval = self.approvals.get(approval_id)
        if approval is None:
            raise ApprovalNotFound(approval_id)
        if session_id is not None and approval.session_id != session_id:
            raise ApprovalConflict("approval belongs to another session")
        return self.approvals.decide(approval_id, decision, actor=actor or "web-user")

    def find_run(self, run_id):
        with self._runs_lock:
            run = self._runs.get(run_id)
        if run is None:
            raise RunNotFound(run_id)
        return run

    def waiting_run_for_session(self, session_id):
        with self._runs_lock:
            candidates = [run for run in self._runs.values()
                          if run.session_id == session_id and run.status == "waiting_approval"]
        return max(candidates, key=lambda run: run.updated_at) if candidates else None

    def resume_session(self, session_id, approval_id=None, *, on_event=None):
        if approval_id is not None:
            approval = self.approvals.get(approval_id)
            if approval is not None and approval.session_id != session_id:
                raise ApprovalConflict("approval belongs to another session")
        run = self.waiting_run_for_session(session_id)
        if run is None:
            if not self.session_exists(session_id):
                raise RunNotFound(session_id)
            raise RunConflict("session has no waiting turn")
        return self.resume_run(run.id, approval_id, on_event=on_event)

    def session_exists(self, session_id):
        with self._runs_lock:
            return any(run.session_id == session_id for run in self._runs.values())

    def session_runs(self, session_id):
        with self._runs_lock:
            return sorted((run for run in self._runs.values() if run.session_id == session_id),
                          key=lambda run: run.created_at)

    def run_snapshot(self, run_id):
        run = self.find_run(run_id)
        snapshot = {
            "run": {
                "run_id": run.id,
                "session_id": run.session_id,
                "status": run.status,
                "run_status": run.status,
                "created_at": run.created_at,
                "updated_at": run.updated_at,
            },
            "result": self.public_result(run),
            "events": public_events(run.engine.trace_events(), run.tools.registered_names,
                                    run.private_values),
            "subagents": self.subagent_rows(run.session_id, parent_run_id=run.id),
            "approvals": self.list_approvals(run.session_id),
            "audits": self.list_audits(run.session_id),
        }
        pending = self.pending_approval_for_run(run)
        if pending is not None:
            snapshot["pending_approval"] = pending
        return snapshot

    def session_snapshot(self, session_id):
        if not self.session_exists(session_id):
            return None
        runs = self.session_runs(session_id)
        latest = runs[-1] if runs else None
        return {
            "session": {
                "id": session_id,
                "status": latest.status if latest else "idle",
                "created_at": runs[0].created_at if runs else None,
                "updated_at": latest.updated_at if latest else None,
            },
            "runs": [
                {"run_id": run.id, "status": run.status, "created_at": run.created_at,
                 "updated_at": run.updated_at, "result": self.public_result(run)}
                for run in runs
            ],
            "approvals": self.list_approvals(session_id),
            "audits": self.list_audits(session_id),
            "subagents": self.subagent_rows(session_id),
        }
