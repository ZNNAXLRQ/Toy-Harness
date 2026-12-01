import re
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from app.common.exception import NotFoundError
from app.web.provider_settings import ProviderSettingsError, read_settings, write_settings
from app.web.run_stream import stream_resume, stream_runtime
from app.web.runtime import (
    ApprovalConflict,
    ApprovalNotFound,
    ProviderUnavailable,
    RunConflict,
    RunNotFound,
    Runtime,
    ToolSelectionError,
    TurnConflict,
)

STATIC = Path(__file__).resolve().parents[2] / "static"
LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", re.IGNORECASE)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    prompt: str = Field(min_length=1, max_length=8192)
    tools: list[str] | None = Field(default=None, max_length=32)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)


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
        return {"approval": runtime.approval_view(approval), "resume_required": True}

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
        return {"session_id": session_id, "approval": runtime.approval_view(approval),
                "resume_required": True}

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
        return {"run_id": run_id, "approval": runtime.approval_view(approval),
                "resume_required": True}

    @app.post("/api/runs")
    def run(body: RunRequest):
        # A synchronous route runs the blocking Provider and Agent in a worker thread.
        try:
            status, result = runtime.run(body.prompt, body.tools, session_id=body.session_id)
            return JSONResponse(result, status_code=status)
        except ProviderUnavailable:
            return reject(503, "provider_unavailable")
        except ToolSelectionError:
            return reject(422, "invalid_request")
        except RunConflict:
            return reject(409, "conflict")
        except Exception:
            return reject(500, "internal_error")

    @app.post("/api/runs/stream")
    def run_stream(body: RunRequest):
        try:
            tools = runtime.tools_for(body.tools)
            return StreamingResponse(
                stream_runtime(runtime, body.prompt, tools, body.session_id),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            )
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
