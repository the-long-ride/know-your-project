"""Server-Sent Events for the dashboard's live sync progress."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Protocol


class _State(Protocol):
    def as_dict(self) -> dict[str, object]: ...


class EventSource(Protocol):
    """The part of `SyncJobManager` the event stream needs."""

    @property
    def state(self) -> _State: ...

    def subscribe(self) -> asyncio.Queue[dict[str, object]]: ...

    def unsubscribe(self, queue: asyncio.Queue[dict[str, object]]) -> None: ...


def format_event(message: dict[str, object]) -> str:
    # json.dumps escapes newlines, so one message is always one `data:` line.
    return f"data: {json.dumps(message, default=str)}\n\n"


async def event_stream(jobs: EventSource, *, heartbeat: float = 15.0) -> AsyncIterator[str]:
    """The current sync state, then every published update, with a comment
    line every `heartbeat` seconds of silence so proxies and the browser keep
    the connection open. Unsubscribes however the stream ends; the response
    cancels it when the client disconnects."""
    queue = jobs.subscribe()
    try:
        yield format_event({"state": jobs.state.as_dict()})
        while True:
            try:
                message = await asyncio.wait_for(queue.get(), timeout=heartbeat)
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            yield format_event(message)
    finally:
        jobs.unsubscribe(queue)
