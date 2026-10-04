"""`kyp serve`: one HTTP server hosting the MCP endpoint (and its webhook
route) at the root and the admin web UI under /ui, plus the periodic
background sync."""

import asyncio
from contextlib import AsyncExitStack, suppress
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Mount
from starlette.types import ASGIApp, Receive, Scope, Send

from know_your_project.app import Runtime, build_runtime, close_runtime
from know_your_project.config import AdminCredentials
from know_your_project.control import ControlService, SyncJobManager
from know_your_project.infrastructure.logging import audit

UI_PATH = "/ui"


class ServerRuntime:
    """The MCP half of the server, which can only run once the settings are
    complete and must be rebuilt when they change; the web UI stays up
    throughout, so a first-time setup can be done entirely from it."""

    def __init__(self, control: ControlService, *, host: str, port: int) -> None:
        self._control = control
        self._host = host
        self._port = port
        self._runtime: Runtime | None = None
        self._app: ASGIApp | None = None
        self._stack: AsyncExitStack | None = None
        self._error: str | None = None
        self._lock = asyncio.Lock()

    @property
    def app(self) -> ASGIApp | None:
        return self._app

    def status(self) -> dict[str, object]:
        state = "running" if self._app is not None else ("error" if self._error else "stopped")
        return {"mcp": state, "error": self._error, "url": f"http://{self._host}:{self._port}/mcp"}

    async def start(self) -> None:
        async with self._lock:
            await self._start()

    async def restart(self) -> None:
        async with self._lock:
            await self._stop()
            await self._start()

    async def stop(self) -> None:
        async with self._lock:
            await self._stop()

    async def _start(self) -> None:
        try:
            settings = self._control.load_settings()
            runtime = await build_runtime(settings, self._control.state_db)
        except Exception as exc:  # noqa: BLE001 - reported on the dashboard
            self._error = f"{type(exc).__name__}: {exc}"
            audit("mcp_not_started", error_type=type(exc).__name__)
            return
        app = runtime.mcp.streamable_http_app(
            streamable_http_path="/mcp",
            json_response=True,
            stateless_http=True,
            host=self._host,
        )
        stack = AsyncExitStack()
        try:
            # Mounted apps don't get lifespan events from uvicorn; the MCP
            # session manager only runs inside this context.
            await stack.enter_async_context(app.router.lifespan_context(app))
        except Exception as exc:  # noqa: BLE001 - reported on the dashboard
            await stack.aclose()
            await close_runtime(runtime)
            self._error = f"{type(exc).__name__}: {exc}"
            return
        self._runtime, self._app, self._stack, self._error = runtime, app, stack, None
        audit("mcp_started")

    async def _stop(self) -> None:
        app_stack, runtime = self._stack, self._runtime
        self._app = self._stack = self._runtime = None
        if app_stack is not None:
            await app_stack.aclose()
        if runtime is not None:
            await close_runtime(runtime)


class Dispatcher:
    """Routes /ui to the web UI and everything else to the current MCP app,
    which can be swapped at runtime."""

    def __init__(self, web: ASGIApp, mcp: ServerRuntime) -> None:
        # A real Mount, so root_path and path are what the web app's
        # url_for expects.
        self._web = Starlette(routes=[Mount(UI_PATH, app=web)])
        self._mcp = mcp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            # Lifespans of both halves are driven by `serve` itself.
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        path: str = scope.get("path", "")
        if path == "/health" and scope["type"] == "http":
            # Always answers, so a container stays healthy during first-time
            # setup, while the MCP half isn't running yet.
            body = {"status": "healthy", "service": "know-your-project", **self._mcp.status()}
            await JSONResponse(body)(scope, receive, send)
            return
        if path == "/" and scope["type"] == "http":
            await RedirectResponse(f"{UI_PATH}/")(scope, receive, send)
            return
        if path == UI_PATH or path.startswith(f"{UI_PATH}/"):
            await self._web(scope, receive, send)
            return
        app = self._mcp.app
        if app is None:
            if scope["type"] == "http":
                response = JSONResponse(
                    {"error": "MCP server not running; finish setup in the web UI"},
                    status_code=503,
                )
                await response(scope, receive, send)
            return
        await app(scope, receive, send)


async def _periodic_sync(control: ControlService, jobs: SyncJobManager) -> None:
    while True:
        try:
            interval = control.load_settings().reconciliation_interval_seconds
        except Exception:  # noqa: BLE001 - settings not complete yet
            interval = 60
        else:
            if not jobs.running:
                try:
                    jobs.start()
                except RuntimeError:
                    pass
        await asyncio.sleep(interval)


async def serve(
    control: ControlService,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    ui: bool = True,
    background_sync: bool = True,
) -> None:
    from know_your_project.web import create_web_app

    jobs = SyncJobManager(control)
    mcp = ServerRuntime(control, host=host, port=port)
    web: ASGIApp
    if ui:
        admin = AdminCredentials.from_env()
        web = create_web_app(control=control, jobs=jobs, admin=admin, server=mcp, root_path=UI_PATH)
    else:
        web = JSONResponse({"error": "web UI disabled"}, status_code=404)
    await mcp.start()
    sync_task = asyncio.create_task(_periodic_sync(control, jobs)) if background_sync else None
    config: Any = uvicorn.Config(
        Dispatcher(web, mcp), host=host, port=port, log_level="info", lifespan="on",
        # Open live-progress (SSE) streams would otherwise hold shutdown.
        timeout_graceful_shutdown=5,
    )
    try:
        await uvicorn.Server(config).serve()
    finally:
        if sync_task is not None:
            sync_task.cancel()
            with suppress(asyncio.CancelledError):
                await sync_task
        await jobs.stop()
        await mcp.stop()
