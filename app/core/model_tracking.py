"""Record the provider boundary shared by parent and delegated requests."""

import asyncio


async def tracked_completion(
    store, session_id, provider, request, *, run_id=None, snapshot=None
):
    if not hasattr(store, "begin_model"):
        return await provider.complete(request), None
    call_id = await store.begin_model(
        session_id,
        provider.provider_name,
        getattr(provider, "model", None),
        run_id=run_id,
        snapshot=snapshot,
    )
    try:
        response = await provider.complete(request)
    except (Exception, asyncio.CancelledError) as exc:
        await store.finish_model(call_id, error=type(exc).__name__)
        raise
    error = (
        response.finish_reason
        if response.finish_reason in {"length", "content_filter"}
        else None
    )
    # Successful main responses commit with the assistant message and tool requests.
    if run_id or error:
        await store.finish_model(call_id, response, error)
    return response, call_id
