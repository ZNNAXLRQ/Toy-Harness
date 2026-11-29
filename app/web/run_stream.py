import json
from queue import Queue
from threading import Thread

from app.common.event.runtime import MemoryEventSink
from app.core.agent import Agent
from app.web.runtime import ProviderUnavailable


def stream_runtime(runtime, prompt, tools=None):
    """Yield redacted SSE frames while preserving the normal run JSON result contract."""
    tools = runtime.tools if tools is None else tools
    if runtime.is_directory_query(prompt):
        result, events = runtime.directory_query(tools)
        for event in events:
            yield "data: " + json.dumps({"type": "event", "event": event}, ensure_ascii=False) + "\n\n"
        yield "data: " + json.dumps({"type": "result", "result": result, "events": events}, ensure_ascii=False) + "\n\n"
        return
    queue = Queue()
    sink = MemoryEventSink()

    original_publish = sink.publish

    def publish(event):
        original_publish(event)
        queue.put({"type": "event", "event": runtime.public_events([event], tools.registry.definitions)[0]})

    sink.publish = publish
    result_box = {}

    def work():
        try:
            with runtime.configured_provider_context(tools) as (provider, private_values):
                result_box["private_values"] = private_values
                result_box["result"] = Agent(provider, tools, runtime.WEB_PROMPT, sink).run_agent(prompt)
        except Exception as error:
            result_box["error"] = error
        finally:
            queue.put(None)

    Thread(target=work, daemon=True).start()
    while True:
        item = queue.get()
        if item is None:
            if "error" in result_box:
                error = result_box["error"]
                code = "provider_unavailable" if isinstance(error, ProviderUnavailable) else "internal_error"
                yield "data: " + json.dumps({"type": "error", "error": code}, ensure_ascii=False) + "\n\n"
                return
            result = result_box["result"]
            events = runtime.public_events(sink.events, tools.registry.definitions)
            public_result = {
                "run_id": result["run_id"], "success": result["success"],
                "response": runtime.public_text(result["response"], result_box["private_values"]) if result["success"] else "",
                "tokens": result["tokens"], "tool_calls": result["tool_calls"],
                "iterations": result["iterations"],
                "error": None if result["success"] else ("tool_denied" if any(e.get("approved") is False for e in events) else "run_failed"),
            }
            yield "data: " + json.dumps({"type": "result", "result": public_result, "events": events}, ensure_ascii=False) + "\n\n"
            return
        yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"