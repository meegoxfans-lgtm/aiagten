"""Server-sent events for the durable task and Harness outbox."""
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

import task_queue
from harness import SSE_HEARTBEAT_SECONDS, SSE_POLL_SECONDS

router = APIRouter(prefix="/api/events", tags=["System Events"])


@router.get("/stream")
async def stream(request: Request, topic: Literal["tasks", "harness"] | None = None,
                 after: str | None = None, format: Literal["named", "legacy"] | None = None) -> StreamingResponse:
    return StreamingResponse(
        task_queue.event_bus.subscribe_sse(after, request.headers.get("last-event-id"), topic=topic,
                                           named=(format == "named" if format is not None else topic is not None), poll=SSE_POLL_SECONDS,
                                           heartbeat=SSE_HEARTBEAT_SECONDS),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
