import json
from queue import Queue
from threading import Thread

from app.web.runtime import ProviderUnavailable, RunConflict, RunNotFound, TurnConflict


def _frame(payload):
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _error_code(error):
    if isinstance(error, ProviderUnavailable):
        return "provider_unavailable"
    if isinstance(error, (RunConflict, RunNotFound, TurnConflict)):
        return "not_found" if isinstance(error, RunNotFound) else "conflict"
    return "internal_error"


def _publish(queue, runtime, tools, event):
    """Project one event with the owning run's tool registry and private values."""

    view = tools
    run_id = event.get("run_id")
    if run_id is not None:
        try:
            view = runtime.find_run(run_id).tools
        except RunNotFound:
            view = tools
    queue.put({"type": "event",
               "event": runtime.public_events([event], view.registered_names, view.private_values)[0]})


def _stream_work(queue, runtime, tools, work):
    """Run blocking provider/tool work off the ASGI loop and stream each event."""

    def publish(event):
        _publish(queue, runtime, tools, event)

    result_box = {}

    def run():
        try:
            result_box["run"] = work(publish)
        except BaseException as error:
            result_box["error"] = error
        finally:
            queue.put(None)

    Thread(target=run, daemon=True).start()
    while True:
        item = queue.get()
        if item is None:
            if "error" in result_box:
                yield _frame({"type": "error", "error": _error_code(result_box["error"])})
                return
            run = result_box.get("run")
            if run is None:
                yield _frame({"type": "error", "error": "internal_error"})
                return
            yield _frame({"type": "result", **runtime.run_envelope(run)})
            return
        yield _frame(item)


def stream_runtime(runtime, prompt, tools=None, session_id=None, *, permission=None,
                   profile_id=None, attachments=None, workspace_id=None):
    """Yield redacted SSE frames while preserving the normal run JSON contract."""
    tools = runtime.tools if tools is None else tools
    permission = permission or getattr(tools, "permission", "read_only")
    if runtime.is_directory_query(prompt) and not attachments:
        result, events = runtime.directory_query(tools)
        for event in events:
            yield _frame({"type": "event", "event": event})
        yield _frame({"type": "result", "result": result, "events": events})
        return

    def work(publish):
        return runtime.start_run(prompt, tools.enabled, session_id=session_id, on_event=publish,
                                 permission=permission, profile_id=profile_id,
                                 attachments=attachments, workspace_id=workspace_id)

    yield from _stream_work(Queue(), runtime, tools, work)


def stream_resume(runtime, run_id, approval_id=None):
    """Stream the continuation of a suspended Web turn."""

    def work(publish):
        return runtime.resume_run(run_id, approval_id, on_event=publish)

    yield from _stream_work(Queue(), runtime, runtime.tools, work)
