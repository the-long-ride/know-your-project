import asyncio
import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Mount

from know_your_project.config import AdminCredentials, SettingsStore
from know_your_project.web import create_web_app

USERNAME = "admin"
PASSWORD = "correct-horse-battery"
SECRET_TOKEN = "stored-pat-token-do-not-render"


class FakeCipher:
    def encrypt(self, value: str) -> str:
        return "enc:" + value[::-1]

    def decrypt(self, token: str) -> str:
        return token.removeprefix("enc:")[::-1]


@dataclass
class FakeCheck:
    name: str
    ok: bool
    detail: str


@dataclass
class FakeStatus:
    project: str | None
    problems: dict[str, str]
    releases: list[dict[str, object]] = field(default_factory=list)
    checkpoints: list[tuple[str, str, str]] = field(default_factory=list)
    failures: int = 0


class FakeControl:
    def __init__(self, settings: SettingsStore) -> None:
        self.settings = settings
        self.reset_calls: list[dict[str, bool]] = []
        self.reset_error: Exception | None = None
        self.retried = 0

    def load_settings(self) -> Any:
        return self.settings.load()

    async def status(self) -> FakeStatus:
        return FakeStatus(
            project=self.settings.display_values().get("azdo_project"),
            problems=self.settings.problems(),
            releases=[{
                "release_id": "rel-1", "tag": "refs/tags/v1.0.0",
                "effective_at": "2026-01-01T00:00:00+00:00", "status": "complete",
                "environments": ["PROD"],
            }],
            checkpoints=[("repo-a", "refs/heads/main", "0123456789abcdef")],
        )

    async def failures(self) -> list[tuple[str, str, str, int]]:
        return [("repo-a", "refs/heads/main", "src/app.py", 3)]

    async def retry_failures(self) -> int:
        self.retried += 1
        return 1

    async def reset(self, *, state: bool = True, graph: bool = True) -> None:
        if self.reset_error is not None:
            raise self.reset_error
        self.reset_calls.append({"state": state, "graph": graph})

    async def check_connections(self) -> list[FakeCheck]:
        return [FakeCheck("settings", True, "complete"), FakeCheck("neo4j", False, "refused")]

    async def query(
        self, text: str, *, environment: str | None = None, release: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, object]]:
        return [{
            "id": "r1", "kind": "fact", "summary": f"answer to {text}", "score": 0.5,
            "valid_from": None, "valid_to": None,
            "provenance": [{"source_kind": "code", "reference_id": "ref:abc", "release_id": None}],
        }]


@dataclass
class FakeState:
    phase: str = "idle"
    target: str | None = None
    progress: dict[str, object] = field(default_factory=dict)
    events: deque[tuple[float, str, dict[str, object]]] = field(default_factory=deque)

    def as_dict(self) -> dict[str, object]:
        return {
            "phase": self.phase, "target": self.target, "started_at": None,
            "finished_at": None, "error": None, "progress": self.progress,
        }


class FakeJobs:
    def __init__(self) -> None:
        self.state = FakeState()
        self.started: list[str | None] = []
        self.stopped = 0
        self.subscribers: set[asyncio.Queue[dict[str, object]]] = set()

    @property
    def running(self) -> bool:
        return self.state.phase == "running"

    def start(self, ref: str | None = None) -> None:
        if self.running:
            raise RuntimeError("a sync is already running")
        self.started.append(ref)
        self.state.phase = "running"

    async def stop(self) -> None:
        self.stopped += 1
        self.state.phase = "stopped"

    def subscribe(self) -> asyncio.Queue[dict[str, object]]:
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, object]]) -> None:
        self.subscribers.discard(queue)


class FakeServer:
    def __init__(self) -> None:
        self.restarts = 0

    def status(self) -> dict[str, object]:
        return {"mcp": "running", "error": None, "url": "http://127.0.0.1:8000/mcp"}

    async def restart(self) -> None:
        self.restarts += 1


@dataclass
class Harness:
    client: TestClient
    control: FakeControl
    jobs: FakeJobs
    server: FakeServer
    store: SettingsStore


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    store = SettingsStore(tmp_path / "state.db", cipher_factory=lambda key_id: FakeCipher())
    store.set_many({"azdo_project": "Demo", "azdo_token": SECRET_TOKEN})
    control = FakeControl(store)
    jobs = FakeJobs()
    server = FakeServer()
    web = create_web_app(
        control=control,  # type: ignore[arg-type]
        jobs=jobs,  # type: ignore[arg-type]
        admin=AdminCredentials(USERNAME, PASSWORD),
        server=server,
    )
    # Mounted the way the serving app mounts it, next to /mcp.
    outer = Starlette(routes=[Mount("/ui", app=web)])
    with TestClient(outer, base_url="http://testserver") as client:
        yield Harness(client, control, jobs, server, store)


_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')


def csrf(html: str) -> str:
    match = _CSRF.search(html)
    assert match is not None, "page has no CSRF field"
    return match.group(1)


def login(client: TestClient) -> str:
    """Logs in and returns the session's CSRF token."""
    token = csrf(client.get("/ui/login").text)
    response = client.post(
        "/ui/login",
        data={"csrf_token": token, "username": USERNAME, "password": PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return csrf(client.get("/ui/").text)
