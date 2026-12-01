import re
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from app.common.exception import NotFoundError
from app.web.provider_settings import (
    ProviderSettingsError,
    add_profile,
    delete_profile,
    read_profiles,
    read_settings,
    update_profile,
    write_settings,
)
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


class ProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=2048)
    provider: Literal["openai-compatible", "custom-gateway"] | None = None


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    decision: Literal["approved", "denied"]
    actor: str | None = Field(default=None, min_length=1, max_length=128)


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    approval_id: str | None = Field(default=None, min_length=1, max_length=128)


def reject(status, code):
    return JSONResponse({"error": code}, status_code=status, headers={"Cache-Control": "no-store"})


def create_app(workspace, *, offline=False, fake_provider_factory=None, provider_env_file=None,
               fake_subagent_factory=None):
    runtime = Runtime(workspace, offline, fake_provider_factory, provider_env_file,
                      fake_subagent_factory=fake_subagent_factory)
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
            if request.method == "POST":
                if request.url.query:
                    return reject(422, "invalid_request")
                types = request.headers.getlist("content-type")
                optional_body = request.url.path.endswith(("/resume", "/resume/stream"))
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
    def sessions():
        status, result = runtime.unavailable("sessions")
        return JSONResponse(result, status_code=status)

    @app.get("/api/sessions/search")
    def search_sessions():
        status, result = runtime.unavailable("session_search")
        return JSONResponse(result, status_code=status)

    @app.get("/api/sessions/{session_id}")
    def session(session_id: str):
        snapshot = runtime.session_snapshot(session_id)
        if snapshot is not None:
            return snapshot
        status, result = runtime.unavailable("sessions")
        return JSONResponse(result, status_code=status)

    @app.get("/api/sessions/{session_id}/approvals")
    def session_approvals(session_id: str, pending: str | None = None):
        if not runtime.session_exists(session_id):
            status, result = runtime.unavailable("session_approvals")
            return JSONResponse(result, status_code=status)
        return {
            "session_id": session_id,
            "approvals": runtime.list_approvals(
                session_id, pending_only=(pending or "").lower() in {"1", "true", "yes"}),
        }

    @app.get("/api/sessions/{session_id}/audit")
    @app.get("/api/sessions/{session_id}/audits")
    def session_audit(session_id: str, limit: int = 100):
        if limit < 1 or limit > 1000:
            return reject(422, "invalid_request")
        if not runtime.session_exists(session_id):
            status, result = runtime.unavailable("session_audit")
            return JSONResponse(result, status_code=status)
        audits = runtime.list_audits(session_id, limit=limit)
        return {"session_id": session_id, "audits": audits, "events": audits}

    @app.get("/api/sessions/{session_id}/subagents")
    def session_subagents(session_id: str):
        # Session-scoped read model: another session never sees these rows.
        return {"session_id": session_id, "subagents": runtime.subagent_rows(session_id)}

    @app.get("/api/sessions/{session_id}/{resource}")
    def session_resource(session_id: str, resource: str):
        capabilities = {
            "messages": "session_messages",
            "tool-calls": "session_tool_calls",
        }
        status, result = runtime.unavailable(capabilities.get(resource, "sessions"))
        return JSONResponse(result, status_code=status)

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
            run = runtime.find_run(run_id)
        except RunNotFound:
            return reject(404, "not_found")
        return {"run_id": run_id, "subagents": runtime.subagent_rows(run.session_id, parent_run_id=run.id)}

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
            run = runtime.find_run(run_id)
            approval = runtime.approvals.get(approval_id)
            if approval is None:
                return reject(404, "not_found")
            if approval.run_id != run.id:
                return reject(409, "conflict")
            approval = runtime.decide_approval(
                approval_id, body.decision, actor=body.actor or "web-user", session_id=run.session_id)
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
                attachments=attachments)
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
                               attachments=attachments),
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
            run = runtime.find_run(run_id)
        except RunNotFound:
            return reject(404, "not_found")
        only_pending = (pending or "").lower() in {"1", "true", "yes"}
        rows = runtime.approvals.list_pending(run.session_id) if only_pending else runtime.approvals.list_all(run.session_id)
        return {"run_id": run_id, "approvals": [runtime.approval_view(row) for row in rows]}

    def _resume(run_id: str, body: ResumeRequest | None):
        try:
            run = runtime.resume_run(run_id, body.approval_id if body else None)
        except RunNotFound:
            return reject(404, "not_found")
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
