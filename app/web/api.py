import re
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from app.common.exception import NotFoundError
from app.state.persistence.workspaces import WorkspaceError
from app.web.diff_view import render_file_diff
from app.web.provider_settings import (
    ProviderSettingsError,
    add_profile,
    delete_profile,
    read_profiles,
    read_settings,
    update_profile,
    write_settings,
)
from app.web.redaction import public_data
from app.web.run_stream import stream_resume, stream_runtime
from app.web.runtime import (
    ATTACHMENT_MAX_FILES,
    ATTACHMENT_MAX_FILE_BYTES,
    ATTACHMENT_MAX_TOTAL_BYTES,
    ATTACHMENT_MEDIA_TYPES,
    ATTACHMENT_TEXT_SUFFIXES,
    AttachmentError,
    ApprovalConflict,
    ApprovalNotFound,
    CheckpointConflict,
    CheckpointNotFound,
    ModelProfileError,
    PERMISSIONS,
    ProviderUnavailable,
    RunConflict,
    RunNotFound,
    Runtime,
    ToolSelectionError,
    TurnConflict,
    validate_attachments,
)

STATIC = Path(__file__).resolve().parents[2] / "static"
LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", re.IGNORECASE)


class AttachmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=160)
    media_type: str | None = Field(default=None, max_length=128)
    content: str = Field(max_length=200_000)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    prompt: str = Field(min_length=1, max_length=8192)
    tools: list[str] | None = Field(default=None, max_length=32)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    # Stable server-managed profile id only: never a key, endpoint or model name.
    profile_id: str | None = Field(default=None, min_length=1, max_length=64)
    permission: Literal["read_only", "workspace_write", "full_access"] | None = None
    attachments: list[AttachmentRequest] | None = Field(default=None, max_length=32)
    # Optional registered workspace for the first session; the server still
    # resolves and verifies the actual directory.
    workspace_id: str | None = Field(default=None, min_length=1, max_length=128)


class RenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=200)


class WorkspaceRequest(BaseModel):
    create: bool = False
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    path: str = Field(min_length=1, max_length=4096)
    name: str | None = Field(default=None, min_length=1, max_length=120)


class WorkspaceRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)


class ProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=2048)
    provider: Literal["openai-compatible", "custom-gateway",
                      "openai", "deepseek", "claude"] | None = None


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    decision: Literal["approved", "denied"]
    actor: str | None = Field(default=None, min_length=1, max_length=128)


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    approval_id: str | None = Field(default=None, min_length=1, max_length=128)


class CheckpointRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    description: str | None = Field(default=None, max_length=200)


class RollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    actor: str | None = Field(default=None, min_length=1, max_length=128)
    plan_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class RollbackTargetRequest(RollbackRequest):
    checkpoint_id: str = Field(min_length=1, max_length=128)


def reject(status, code):
    return JSONResponse({"error": code}, status_code=status, headers={"Cache-Control": "no-store"})


def create_app(workspace, *, offline=False, fake_provider_factory=None, provider_env_file=None,
               fake_subagent_factory=None, database_path=None, tool_config=None):
    runtime = Runtime(workspace, offline, fake_provider_factory, provider_env_file,
                      fake_subagent_factory=fake_subagent_factory,
                      database_path=database_path, tool_config=tool_config)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or not LOCAL_HOST.fullmatch(hosts[0]):
            return reject(403, "invalid_host")
        if request.url.path.startswith("/api/"):
            origins = request.headers.getlist("origin")
            fetch_sites = request.headers.getlist("sec-fetch-site")
            authority = hosts[0].lower()
            scheme = request.scope["scheme"]
            default_port = ":443" if scheme == "https" else ":80"
            expected_origin = f"{scheme}://{authority.removesuffix(default_port)}"
            if ((origins and origins != [expected_origin])
                    or (fetch_sites and fetch_sites not in (["same-origin"], ["none"]))):
                return reject(403, "cross_origin")
            if request.method in {"POST", "PATCH"}:
                if request.url.query:
                    return reject(422, "invalid_request")
                types = request.headers.getlist("content-type")
                optional_body = request.url.path.endswith(
                    ("/resume", "/resume/stream", "/checkpoints", "/rollback"))
                if not types and optional_body:
                    pass
                elif len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
                    return reject(415, "json_required")
            if request.method == "PUT" and request.url.path == "/api/provider-settings":
                if origins != [expected_origin]:
                    return reject(403, "origin_required")
                types = request.headers.getlist("content-type")
                if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
                    return reject(415, "json_required")
            if request.url.path.startswith("/api/model-profiles") and request.method in {"POST", "PUT", "DELETE"}:
                if origins != [expected_origin]:
                    return reject(403, "origin_required")
                if request.method in {"POST", "PUT"}:
                    types = request.headers.getlist("content-type")
                    if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
                        return reject(415, "json_required")
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            return response
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        return reject(422, "invalid_request")

    @app.get("/", include_in_schema=False)
    def index():
        return RedirectResponse("/html/index.html?mode=web")

    @app.get("/api/runtime")
    def capabilities():
        return {
            "provider_mode": "offline" if runtime.offline else "configured",
            "capabilities": {
                "single_turn": True, "tool_policy": "read_only",
                "event_delivery": "with_result", "session_resume": False,
                "approval_queue": True, "approval_resume": True, "audit": True,
                "subagents": True, "subagent_write": True, "subagent_background": True,
                "model_profiles": True,
                "permissions": [dict(PERMISSIONS[key]) for key in
                                ("read_only", "workspace_write", "full_access")],
                "authorization": {
                    "scope": "workspace_root",
                    "extra_directories": [],
                    "outside_workspace": "rejected",
                    "note": ("当前 Web 只授权启动参数指定的工作区根目录，没有额外授权目录；"
                             "区外路径始终拒绝，工作区放权不会扩展到根目录之外。"),
                },
                "attachments": {
                    "max_files": ATTACHMENT_MAX_FILES,
                    "max_file_bytes": ATTACHMENT_MAX_FILE_BYTES,
                    "max_total_bytes": ATTACHMENT_MAX_TOTAL_BYTES,
                    "media_types": list(ATTACHMENT_MEDIA_TYPES),
                    "text_extensions": sorted(ATTACHMENT_TEXT_SUFFIXES),
                    "note": "当前 Provider 只接受文本/代码附件；媒体附件会被拒绝，也不会外连。",
                },
                "managed_tools": runtime.tools.capability_view(),
            },
        }

    @app.get("/api/provider-settings")
    def provider_settings():
        try:
            return read_settings(provider_env_file) if provider_env_file else read_settings()
        except (ProviderSettingsError, ValueError, TypeError):
            return reject(422, "invalid_provider_settings")

    @app.put("/api/provider-settings")
    async def update_provider_settings(request: Request):
        try:
            payload = await request.json()
            return write_settings(payload, provider_env_file) if provider_env_file else write_settings(payload)
        except (ProviderSettingsError, ValueError, TypeError):
            return reject(422, "invalid_provider_settings")

    def profiles_path():
        return provider_env_file

    @app.get("/api/model-profiles")
    def model_profiles():
        try:
            path = profiles_path()
            return read_profiles(path, offline=runtime.offline) if path else read_profiles(offline=runtime.offline)
        except (ProviderSettingsError, ValueError, TypeError):
            return reject(422, "invalid_provider_settings")

    @app.post("/api/model-profiles")
    def create_model_profile(body: ProfileRequest):
        try:
            path = profiles_path()
            profile = (add_profile(body.model_dump(), path, offline=runtime.offline) if path
                       else add_profile(body.model_dump(), offline=runtime.offline))
        except (ProviderSettingsError, ValueError, TypeError):
            return reject(422, "invalid_model_profile")
        return {"profile": profile}

    @app.put("/api/model-profiles/{profile_id}")
    def edit_model_profile(profile_id: str, body: ProfileRequest):
        try:
            path = profiles_path()
            profile = (update_profile(profile_id, body.model_dump(), path, offline=runtime.offline) if path
                       else update_profile(profile_id, body.model_dump(), offline=runtime.offline))
        except (ProviderSettingsError, ValueError, TypeError):
            return reject(422, "invalid_model_profile")
        return {"profile": profile}

    @app.delete("/api/model-profiles/{profile_id}")
    def remove_model_profile(profile_id: str):
        try:
            path = profiles_path()
            result = (delete_profile(profile_id, path, offline=runtime.offline) if path
                      else delete_profile(profile_id, offline=runtime.offline))
        except (ProviderSettingsError, ValueError, TypeError):
            return reject(422, "invalid_model_profile")
        return result

    @app.get("/api/tools")
    def tools():
        return {"tools": runtime.directory()}

    @app.get("/api/sessions")
    def sessions(workspace_id: str | None = None, limit: int = 50):
        if limit < 1 or limit > 1000:
            return reject(422, "invalid_request")
        try:
            rows = runtime.list_sessions(workspace_id=workspace_id, limit=limit)
        except NotFoundError:
            return reject(404, "not_found")
        return {"sessions": rows}

    @app.get("/api/sessions/overview")
    def overview(workspace_id: str | None = None, limit: int = 100):
        if not 1 <= limit <= 1000:
            return reject(422, "invalid_request")
        rows = runtime.state.call("list_session_overviews", workspace_id=workspace_id, limit=limit)
        return {"sessions": [public_data(vars(row), runtime._private_values_for(row.id)) for row in rows]}

    @app.get("/api/sessions/search")
    def search_sessions(query: str = "", scope: str = "workspace",
                        session_id: str | None = None,
                        workspace_id: str | None = None, limit: int = 50):
        if limit < 1 or limit > 1000 or scope not in {"workspace", "session"}:
            return reject(422, "invalid_request")
        try:
            results = runtime.search_sessions(query, scope, session_id,
                                              workspace_id=workspace_id, limit=limit)
        except NotFoundError:
            return reject(404, "not_found")
        return {"results": results}

    @app.get("/api/workspaces")
    def workspaces():
        return {"workspaces": runtime.list_workspaces()}

    def workspace_error(error):
        """Map one registry rejection to its stable public status and code."""

        return reject(getattr(error, "http_status", 409),
                      getattr(error, "code", "workspace_error"))

    @app.post("/api/workspaces")
    def register_workspace(body: WorkspaceRequest):
        try:
            row = runtime.register_workspace(body.path, body.name, create=body.create)
        except NotFoundError:
            return reject(404, "not_found")
        except WorkspaceError as error:
            return workspace_error(error)
        return {"workspace": row}

    @app.patch("/api/workspaces/{workspace_id}")
    def rename_workspace(workspace_id: str, body: WorkspaceRenameRequest):
        try:
            row = runtime.rename_workspace(workspace_id, body.name)
        except NotFoundError:
            return reject(404, "not_found")
        except WorkspaceError as error:
            return workspace_error(error)
        return {"workspace": row}

    @app.post("/api/workspaces/{workspace_id}/default")
    def set_default_workspace(workspace_id: str):
        try:
            row = runtime.set_default_workspace(workspace_id)
        except NotFoundError:
            return reject(404, "not_found")
        except WorkspaceError as error:
            return workspace_error(error)
        return {"workspace": row}

    @app.delete("/api/workspaces/{workspace_id}/default")
    def clear_default_workspace(workspace_id: str):
        try:
            return runtime.clear_default_workspace(workspace_id)
        except NotFoundError:
            return reject(404, "not_found")
        except WorkspaceError as error:
            return workspace_error(error)

    @app.get("/api/sessions/{session_id}")
    def session(session_id: str):
        snapshot = runtime.session_snapshot(session_id)
        if snapshot is None:
            return reject(404, "not_found")
        return snapshot

    @app.patch("/api/sessions/{session_id}")
    @app.post("/api/sessions/{session_id}/rename")
    def rename_session(session_id: str, body: RenameRequest):
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        try:
            row = runtime.rename_session(session_id, body.title)
        except (NotFoundError, ValueError):
            return reject(422, "invalid_request")
        return {"session": row}

    @app.get("/api/sessions/{session_id}/messages")
    def session_messages(session_id: str, after_seq: int = 0, limit: int = 100):
        if after_seq < 0 or limit < 1 or limit > 1000:
            return reject(422, "invalid_request")
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        messages = runtime.session_messages(session_id, after_seq=after_seq, limit=limit)
        cursor = messages[-1]["seq"] if messages else after_seq
        return {"session_id": session_id, "messages": messages, "next_cursor": cursor,
                "has_more": len(messages) == limit}

    @app.get("/api/sessions/{session_id}/contexts")
    def contexts(session_id: str, turn_id: str | None = None):
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        rows = runtime.state.call("list_context_history", session_id, turn_id=turn_id)
        return {"session_id": session_id, "contexts": public_data(
            [vars(row) for row in rows], runtime._private_values_for(session_id))}

    @app.get("/api/sessions/{session_id}/requirements")
    def requirements(session_id: str, version: int | None = None):
        try:
            data = runtime.state.call("load_requirements", session_id, version=version)
        except NotFoundError:
            return reject(404, "not_found")
        return public_data(data, runtime._private_values_for(session_id))

    @app.get("/api/sessions/{session_id}/model-calls")
    def model_calls(session_id: str, turn_id: str | None = None):
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        rows = runtime.state.model_calls(session_id, turn_id=turn_id)
        fields = ("id", "turn_id", "step_id", "subagent_run_id", "provider", "model", "status",
                  "started_at", "finished_at", "input_tokens", "output_tokens", "total_tokens",
                  "cached_input_tokens", "error_code")
        return {"session_id": session_id, "model_calls": public_data(
            [{k: getattr(row, k) for k in fields} for row in rows], runtime._private_values_for(session_id))}

    @app.get("/api/sessions/{session_id}/turns/{turn_id}/steps")
    def steps(session_id: str, turn_id: str):
        if not runtime.state.call("get_turn", session_id, turn_id):
            return reject(404, "not_found")
        rows = runtime.state.call("list_steps", turn_id)
        return {"session_id": session_id, "steps": public_data(
            [vars(row) for row in rows], runtime._private_values_for(session_id))}

    @app.get("/api/sessions/{session_id}/tools")
    @app.get("/api/sessions/{session_id}/tool-calls")
    def session_tool_calls(session_id: str, turn_id: str | None = None):
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        return {"session_id": session_id,
                "tool_calls": [row for row in runtime.session_tool_calls(session_id)
                               if turn_id is None or row["turn_id"] == turn_id]}

    @app.get("/api/sessions/{session_id}/turns")
    def session_turns(session_id: str, after_turn_no: int = 0, limit: int = 100):
        if after_turn_no < 0 or limit < 1 or limit > 1000:
            return reject(422, "invalid_request")
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        turns = runtime.session_turns(session_id, after_turn_no=after_turn_no, limit=limit)
        return {"session_id": session_id, "turns": turns,
                "next_cursor": turns[-1]["turn_no"] if turns else after_turn_no,
                "has_more": len(turns) == limit}

    @app.get("/api/sessions/{session_id}/usage")
    def session_usage(session_id: str):
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        return runtime.session_usage(session_id)

    @app.get("/api/sessions/{session_id}/events/history")
    def session_events(session_id: str, after_event_seq: int = 0, limit: int = 100, turn_id: str | None = None):
        if after_event_seq < 0 or limit < 1 or limit > 1000:
            return reject(422, "invalid_request")
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        events, more = runtime.session_events(session_id, after_event_seq=after_event_seq, turn_id=turn_id,
                                              limit=limit)
        cursor = events[-1]["seq"] if events else after_event_seq
        return {"session_id": session_id, "events": events, "next_cursor": cursor,
                "has_more": more}

    @app.get("/api/sessions/{session_id}/approvals")
    def session_approvals(session_id: str, pending: str | None = None, turn_id: str | None = None):
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        rows = runtime.list_approvals(session_id, pending_only=(pending or "").lower() in {"1", "true", "yes"})
        if turn_id is not None:
            ids = {r.id for r in runtime.state.call("list_subagent_runs", session_id) if r.turn_id == turn_id}
            rows = [r for r in rows if r.get("run_id") == turn_id or r.get("run_id") in ids]
        return {"session_id": session_id, "approvals": rows}

    @app.get("/api/sessions/{session_id}/audit")
    @app.get("/api/sessions/{session_id}/audits")
    def session_audit(session_id: str, limit: int = 100):
        if limit < 1 or limit > 1000:
            return reject(422, "invalid_request")
        if not runtime.session_exists(session_id):
            return reject(404, "not_found")
        audits = runtime.list_audits(session_id, limit=limit)
        return {"session_id": session_id, "audits": audits, "events": audits}

    @app.get("/api/sessions/{session_id}/checkpoints")
    def session_checkpoints(session_id: str):
        try:
            checkpoints = runtime.list_checkpoints(session_id)
        except CheckpointNotFound:
            return reject(404, "not_found")
        return {"session_id": session_id, "checkpoints": checkpoints}

    @app.post("/api/sessions/{session_id}/checkpoints")
    def create_session_checkpoint(session_id: str, body: CheckpointRequest | None = None):
        try:
            checkpoint = runtime.create_checkpoint(
                session_id, body.description if body else None)
        except CheckpointNotFound:
            return reject(404, "not_found")
        return {"session_id": session_id, "checkpoint": checkpoint}

    @app.get("/api/sessions/{session_id}/checkpoints/{checkpoint_id}/preview")
    @app.get("/api/sessions/{session_id}/checkpoints/{checkpoint_id}/rollback")
    def preview_session_checkpoint(session_id: str, checkpoint_id: str):
        return _rollback_call(
            lambda: runtime.preview_rollback(session_id, checkpoint_id))

    @app.post("/api/sessions/{session_id}/checkpoints/{checkpoint_id}/rollback")
    def rollback_session_checkpoint(session_id: str, checkpoint_id: str,
                                    body: RollbackRequest | None = None):
        return _rollback_call(
            lambda: runtime.execute_rollback(
                session_id, checkpoint_id,
                actor=body.actor if body and body.actor else "web-user",
                plan_id=body.plan_id if body else None))

    @app.get("/api/sessions/{session_id}/rollback")
    def preview_session_rollback(session_id: str, checkpoint_id: str):
        return _rollback_call(
            lambda: runtime.preview_rollback(session_id, checkpoint_id))

    @app.get("/api/sessions/{session_id}/file-changes/{compensation_id}")
    def session_file_change(session_id: str, compensation_id: str, view: Literal["html", "json"] = "json"):
        change = runtime.rollback.file_change(session_id, compensation_id)
        if change is None:
            return reject(404, "not_found")
        headers = {"Cache-Control": "no-store"}
        if view == "html":
            headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
            return HTMLResponse(render_file_diff(change), headers=headers)
        return JSONResponse(change, headers=headers)

    @app.post("/api/sessions/{session_id}/rollback")
    def rollback_session(session_id: str, body: RollbackTargetRequest):
        return _rollback_call(
            lambda: runtime.execute_rollback(
                session_id, body.checkpoint_id, actor=body.actor or "web-user",
                plan_id=body.plan_id))

    def _rollback_call(operation):
        try:
            return operation()
        except CheckpointNotFound:
            return reject(404, "not_found")
        except CheckpointConflict as error:
            return reject(409, error.code or "conflict")
        except RunConflict:
            return reject(409, "active_turn")
        except Exception:
            return reject(500, "internal_error")

    @app.get("/api/sessions/{session_id}/subagents")
    def session_subagents(session_id: str):
        # Session-scoped read model: another session never sees these rows.
        return {"session_id": session_id, "subagents": runtime.subagent_rows(session_id)}


    @app.get("/api/subagents")
    def subagents(session_id: str | None = None):
        return {"subagents": runtime.subagent_rows(session_id)}

    @app.get("/api/subagents/{run_id}")
    def subagent(run_id: str):
        row = runtime.subagent_row(run_id)
        if row is None:
            return reject(404, "not_found")
        return {"subagent": row}

    @app.post("/api/subagents/{run_id}/cancel")
    def cancel_subagent(run_id: str):
        try:
            return {"subagent": runtime.cancel_subagent(run_id)}
        except NotFoundError:
            return reject(404, "not_found")

    @app.get("/api/runs/{run_id}/subagents")
    def run_subagents(run_id: str):
        try:
            session_id = runtime.run_session_id(run_id)
        except RunNotFound:
            return reject(404, "not_found")
        return {"run_id": run_id, "subagents": runtime.subagent_rows(session_id, parent_run_id=run_id)}

    @app.get("/api/approvals")
    def approvals(session_id: str | None = None, pending: str | None = None):
        return {
            "approvals": runtime.list_approvals(
                session_id, pending_only=(pending or "").lower() in {"1", "true", "yes"}),
        }

    @app.get("/api/audit")
    def audit(session_id: str | None = None, limit: int = 100):
        if limit < 1 or limit > 1000:
            return reject(422, "invalid_request")
        audits = runtime.list_audits(session_id, limit=limit)
        return {"audits": audits, "events": audits}

    @app.post("/api/approvals/{approval_id}")
    @app.post("/api/approvals/{approval_id}/decision")
    def decide_approval(approval_id: str, body: DecisionRequest):
        try:
            approval = runtime.decide_approval(approval_id, body.decision, actor=body.actor or "web-user")
        except ApprovalNotFound:
            return reject(404, "not_found")
        except ApprovalConflict:
            return reject(409, "conflict")
        view = runtime.approval_view(approval)
        return {"approval": view, "resume_required": view["resume_required"]}

    @app.post("/api/sessions/{session_id}/approvals/{approval_id}")
    @app.post("/api/sessions/{session_id}/approvals/{approval_id}/decision")
    def decide_session_approval(session_id: str, approval_id: str, body: DecisionRequest):
        try:
            approval = runtime.decide_approval(
                approval_id, body.decision, actor=body.actor or "web-user", session_id=session_id)
        except ApprovalNotFound:
            return reject(404, "not_found")
        except ApprovalConflict:
            return reject(409, "conflict")
        view = runtime.approval_view(approval)
        return {"session_id": session_id, "approval": view,
                "resume_required": view["resume_required"]}

    @app.post("/api/runs/{run_id}/approvals/{approval_id}")
    @app.post("/api/runs/{run_id}/approvals/{approval_id}/decision")
    def decide_run_approval(run_id: str, approval_id: str, body: DecisionRequest):
        try:
            run_id_value = runtime.run_session_id(run_id)
            approval = runtime.find_approval(approval_id)
            if approval is None:
                return reject(404, "not_found")
            if approval.run_id != run_id:
                return reject(409, "conflict")
            approval = runtime.decide_approval(
                approval_id, body.decision, actor=body.actor or "web-user",
                session_id=run_id_value)
        except RunNotFound:
            return reject(404, "not_found")
        except ApprovalNotFound:
            return reject(404, "not_found")
        except ApprovalConflict:
            return reject(409, "conflict")
        view = runtime.approval_view(approval)
        return {"run_id": run_id, "approval": view,
                "resume_required": view["resume_required"]}

    @app.post("/api/runs")
    def run(body: RunRequest):
        # A synchronous route runs the blocking Provider and Agent in a worker thread.
        try:
            attachments = validate_attachments(
                [item.model_dump() for item in body.attachments] if body.attachments else None)
        except AttachmentError as error:
            return reject(422, str(error))
        try:
            status, result = runtime.run(
                body.prompt, body.tools, session_id=body.session_id,
                permission=body.permission or "read_only", profile_id=body.profile_id,
                attachments=attachments, workspace_id=body.workspace_id)
            return JSONResponse(result, status_code=status)
        except ProviderUnavailable:
            return reject(503, "provider_unavailable")
        except ModelProfileError as error:
            return reject(422, str(error) or "unknown_model_profile")
        except ToolSelectionError:
            return reject(422, "invalid_request")
        except RunConflict:
            return reject(409, "conflict")
        except Exception:
            return reject(500, "internal_error")

    @app.post("/api/runs/stream")
    def run_stream(body: RunRequest):
        try:
            attachments = validate_attachments(
                [item.model_dump() for item in body.attachments] if body.attachments else None)
        except AttachmentError as error:
            return reject(422, str(error))
        try:
            permission = body.permission or "read_only"
            runtime.profile_for(body.profile_id)
            tools = runtime.tools_for(body.tools, permission)
            return StreamingResponse(
                stream_runtime(runtime, body.prompt, tools, body.session_id,
                               permission=permission, profile_id=body.profile_id,
                               attachments=attachments,
                               workspace_id=body.workspace_id),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            )
        except ModelProfileError as error:
            return reject(422, str(error) or "unknown_model_profile")
        except ToolSelectionError:
            return reject(422, "invalid_request")
        except ProviderUnavailable:
            return reject(503, "provider_unavailable")
        except Exception:
            return reject(500, "internal_error")

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        try:
            return runtime.run_snapshot(run_id)
        except RunNotFound:
            return reject(404, "not_found")

    @app.get("/api/runs/{run_id}/approvals")
    def run_approvals(run_id: str, pending: str | None = None):
        try:
            session_id = runtime.run_session_id(run_id)
        except RunNotFound:
            return reject(404, "not_found")
        only_pending = (pending or "").lower() in {"1", "true", "yes"}
        rows = runtime.list_approvals(session_id, pending_only=only_pending)
        return {"run_id": run_id, "approvals": rows}

    def _resume(run_id: str, body: ResumeRequest | None):
        try:
            run = runtime.resume_run(run_id, body.approval_id if body else None)
        except RunNotFound:
            return reject(404, "not_found")
        except ProviderUnavailable:
            return reject(503, "provider_unavailable")
        except ModelProfileError as error:
            return reject(422, str(error) or "unknown_model_profile")
        except (RunConflict, TurnConflict):
            return reject(409, "conflict")
        return JSONResponse(runtime.run_envelope(run), status_code=runtime.http_status(run))

    @app.post("/api/runs/{run_id}/resume")
    def resume_run(run_id: str, body: ResumeRequest | None = None):
        return _resume(run_id, body)

    @app.post("/api/sessions/{session_id}/resume")
    def resume_session(session_id: str, body: ResumeRequest | None = None):
        try:
            run = runtime.resume_session(session_id, body.approval_id if body else None)
        except (RunNotFound, ApprovalNotFound):
            return reject(404, "not_found")
        except ProviderUnavailable:
            return reject(503, "provider_unavailable")
        except ModelProfileError as error:
            return reject(422, str(error) or "unknown_model_profile")
        except (RunConflict, TurnConflict, ApprovalConflict):
            return reject(409, "conflict")
        return JSONResponse(runtime.run_envelope(run), status_code=runtime.http_status(run))

    @app.post("/api/runs/{run_id}/resume/stream")
    def resume_run_stream(run_id: str, body: ResumeRequest | None = None):
        return StreamingResponse(
            stream_resume(runtime, run_id, body.approval_id if body else None),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    for directory in ("html", "css", "js"):
        app.mount(f"/{directory}", StaticFiles(directory=STATIC / directory), name=directory)
    return app
