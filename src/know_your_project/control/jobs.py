import asyncio
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Literal

from know_your_project.app import reconcile_once
from know_your_project.infrastructure.logging import (
    add_audit_listener,
    audit,
    remove_audit_listener,
)

from .service import ControlService

EventCallback = Callable[[str, dict[str, object]], None]
Phase = Literal["idle", "running", "stopping", "finished", "stopped", "failed"]


async def run_sync(
    control: ControlService,
    *,
    ref: str | None = None,
    work_items: bool = True,
    on_event: EventCallback | None = None,
) -> None:
    """One sync pass: every tracked ref and the release window, or just `ref`
    (a branch or release tag) in every configured repository.

    Resumable by construction: files already applied are skipped on the next
    run by their blob fingerprint, so stopping this (Ctrl+C, the Stop button,
    a shutdown) loses at most the file in flight."""
    if on_event is not None:
        add_audit_listener(on_event)
    try:
        with control.lock():
            settings = control.load_settings()
            async with control.runtime() as runtime:
                if ref is None:
                    if work_items:
                        await reconcile_once(runtime, settings)
                    else:
                        for repository in settings.repositories:
                            await runtime.reconciliation.reconcile_refs(
                                settings.azdo_project, repository, set(settings.tracked_refs)
                            )
                else:
                    for repository in settings.repositories:
                        await runtime.reconciliation.sync_current_ref(
                            settings.azdo_project, repository, ref
                        )
    finally:
        if on_event is not None:
            remove_audit_listener(on_event)


@dataclass
class SyncState:
    phase: Phase = "idle"
    target: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    progress: dict[str, object] = field(default_factory=dict)
    events: deque[tuple[float, str, dict[str, object]]] = field(
        default_factory=lambda: deque(maxlen=300)
    )

    def as_dict(self) -> dict[str, object]:
        return {
            "phase": self.phase,
            "target": self.target,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "progress": self.progress,
        }


class SyncJobManager:
    """Runs at most one sync as a background task of the serving process, for
    the web UI's Start/Stop buttons and live progress."""

    def __init__(self, control: ControlService) -> None:
        self._control = control
        self._task: asyncio.Task[None] | None = None
        self._subscribers: set[asyncio.Queue[dict[str, object]]] = set()
        self.state = SyncState()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, ref: str | None = None) -> None:
        if self.running:
            raise RuntimeError("a sync is already running")
        self.state = SyncState(phase="running", target=ref, started_at=time.time())
        self._publish()
        self._task = asyncio.create_task(self._run(ref))

    async def stop(self) -> None:
        if not self.running or self._task is None:
            return
        self.state.phase = "stopping"
        self._publish()
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task

    async def _run(self, ref: str | None) -> None:
        try:
            await run_sync(self._control, ref=ref, on_event=self._on_event)
        except asyncio.CancelledError:
            self.state.phase = "stopped"
            audit("sync_stopped", target=ref)
            raise
        except Exception as exc:  # noqa: BLE001 - reported in the UI
            self.state.phase = "failed"
            self.state.error = f"{type(exc).__name__}: {exc}"
        else:
            self.state.phase = "finished"
        finally:
            self.state.finished_at = time.time()
            self._publish()

    def _on_event(self, event: str, fields: dict[str, object]) -> None:
        self.state.events.append((time.time(), event, dict(fields)))
        if event in {"sync_started", "sync_progress", "sync_finished"}:
            self.state.progress = {"event": event, **fields}
        self._publish({"event": event, **fields})

    def subscribe(self) -> asyncio.Queue[dict[str, object]]:
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=500)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, object]]) -> None:
        self._subscribers.discard(queue)

    def _publish(self, event: dict[str, object] | None = None) -> None:
        message: dict[str, object] = {"state": self.state.as_dict()}
        if event is not None:
            message["event"] = event
        for queue in tuple(self._subscribers):
            # A slow browser tab drops old updates rather than growing memory.
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(message)
