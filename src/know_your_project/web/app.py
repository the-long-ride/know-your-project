"""The admin web UI: settings, sync with live progress, failures, reset and
test queries, behind a single admin login.

Server-rendered Jinja pages with plain HTML forms; the only JavaScript is a
small static file for live progress. Everything it needs ships inside the
package so it works offline."""

import secrets
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import jinja2
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import StreamingResponse
from starlette.templating import Jinja2Templates

from know_your_project.config import AdminCredentials
from know_your_project.settings import SettingField, setting_fields

from .events import event_stream
from .security import (
    CSRF_FIELD,
    LoginThrottle,
    SecurityHeadersMiddleware,
    checked_form,
    csrf_token,
    rotate_csrf_token,
)

if TYPE_CHECKING:
    from know_your_project.control import ControlService, SyncJobManager

_HERE = Path(__file__).parent
TEMPLATES_DIR = _HERE / "templates"
STATIC_DIR = _HERE / "static"

SESSION_MAX_AGE = 8 * 60 * 60
_SESSION_COOKIE = "kyp_ui_session"
_RECENT_EVENTS = 50
_RESET_WORD = "RESET"


class ServerControl(Protocol):
    """The MCP server the UI reports on and restarts after settings change."""

    def status(self) -> dict[str, object]:
        """E.g. {"mcp": "running"|"stopped"|"error", "error": str|None, "url": str}."""
        ...

    async def restart(self) -> None:
        """Rebuild the MCP runtime from the current settings."""
        ...


class _LoginRequired(Exception):
    pass


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def path_for(request: Request, name: str, **params: Any) -> str:
    """The path of a route, including the mount prefix (root_path): links
    and redirects stay host-relative and work wherever the UI is mounted."""
    return request.url_for(name, **params).path


def _redirect(request: Request, name: str) -> RedirectResponse:
    return RedirectResponse(path_for(request, name), status_code=303)


def _flash(request: Request, level: str, message: str) -> None:
    messages = request.session.setdefault("flash", [])
    messages.append([level, message])
    request.session["flash"] = messages


def _logged_in(request: Request) -> bool:
    user = request.session.get("user")
    login_at = request.session.get("login_at")
    return (
        isinstance(user, str)
        and isinstance(login_at, int | float)
        and time.time() - login_at < SESSION_MAX_AGE
    )


def _require_login(request: Request) -> None:
    if not _logged_in(request):
        request.session.pop("user", None)
        request.session.pop("login_at", None)
        raise _LoginRequired


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _format_ts(value: object) -> str:
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    return "" if value is None else str(value)


def _format_duration(value: object) -> str:
    if isinstance(value, str) and value:
        # Sync events carry durations already formatted ("1m06s").
        return value
    if not isinstance(value, int | float) or value < 0:
        return "–"
    seconds = int(value)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def _grouped_fields() -> list[tuple[str, list[SettingField]]]:
    groups: dict[str, list[SettingField]] = {}
    for field in setting_fields():
        groups.setdefault(field.group, []).append(field)
    return list(groups.items())


def _templates() -> Jinja2Templates:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["ts"] = _format_ts
    env.filters["duration"] = _format_duration
    return Jinja2Templates(env=env)


def create_web_app(
    *,
    control: "ControlService",
    jobs: "SyncJobManager",
    admin: AdminCredentials,
    server: ServerControl,
    root_path: str = "/ui",
) -> FastAPI:
    """The admin UI as an ASGI app, meant to be mounted at `root_path` of the
    serving app (``outer.mount(root_path, create_web_app(...))``). It has no
    lifespan of its own."""
    root_path = root_path.rstrip("/")
    templates = _templates()
    throttle = LoginThrottle()

    app = FastAPI(
        root_path=root_path,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        title="Know Your Project admin",
    )
    # Added last = outermost: headers go on every response, including the
    # session middleware's and error responses.
    app.add_middleware(
        SessionMiddleware,
        # Per process: a restart logs everyone out, and nothing to configure.
        secret_key=secrets.token_urlsafe(32),
        session_cookie=_SESSION_COOKIE,
        max_age=SESSION_MAX_AGE,
        path=root_path or "/",
        same_site="strict",
        https_only=False,
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.exception_handler(_LoginRequired)
    async def _to_login(request: Request, _: _LoginRequired) -> Response:
        return _redirect(request, "login")

    def render(
        request: Request,
        name: str,
        context: Mapping[str, object] | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        flashes = request.session.pop("flash", [])
        full: dict[str, object] = {
            "csrf_field": CSRF_FIELD,
            "csrf_token": csrf_token(request),
            "flashes": flashes,
            "user": request.session.get("user") if _logged_in(request) else None,
            "path_for": lambda route, **params: path_for(request, route, **params),
            "active": name.removesuffix(".html"),
        }
        full.update(context or {})
        return templates.TemplateResponse(request, name, full, status_code=status_code)

    # -- login ---------------------------------------------------------------

    @app.get("/login", name="login", response_class=HTMLResponse)
    async def login_form(request: Request) -> Response:
        if _logged_in(request):
            return _redirect(request, "dashboard")
        return render(request, "login.html", {"error": None, "username": ""})

    @app.post("/login", name="login_submit", response_class=HTMLResponse)
    async def login_submit(request: Request) -> Response:
        form = await checked_form(request)
        client = _client(request)
        username = str(form.get("username", ""))
        wait = throttle.locked_for(client)
        if wait > 0:
            error = f"Too many failed attempts. Try again in {int(wait) + 1} seconds."
            return render(
                request, "login.html", {"error": error, "username": username}, status_code=429
            )
        if not admin.verify(username, str(form.get("password", ""))):
            throttle.failure(client)
            error = "Invalid username or password."
            return render(
                request, "login.html", {"error": error, "username": username}, status_code=401
            )
        throttle.success(client)
        # A fresh session and token on login, so nothing from before carries over.
        request.session.clear()
        rotate_csrf_token(request)
        request.session["user"] = username
        request.session["login_at"] = time.time()
        return _redirect(request, "dashboard")

    @app.post("/logout", name="logout")
    async def logout(request: Request) -> Response:
        await checked_form(request)
        request.session.clear()
        return _redirect(request, "login")

    # -- everything else needs a login ---------------------------------------

    router = APIRouter(dependencies=[Depends(_require_login)])

    @router.get("/", name="dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request) -> Response:
        try:
            mcp: dict[str, object] = server.status()
        except Exception as exc:  # noqa: BLE001 - shown on the page
            mcp = {"mcp": "error", "error": _describe(exc), "url": None}
        status = None
        status_error = None
        try:
            status = await control.status()
        except Exception as exc:  # noqa: BLE001 - shown on the page
            status_error = _describe(exc)
        events = list(jobs.state.events)[-_RECENT_EVENTS:]
        events.reverse()
        return render(request, "dashboard.html", {
            "mcp": mcp,
            "status": status,
            "status_error": status_error,
            "sync": jobs.state.as_dict(),
            "running": jobs.running,
            "events": events,
        })

    @router.get("/events", name="events")
    async def events(request: Request) -> Response:
        return StreamingResponse(
            event_stream(jobs),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/sync/start", name="sync_start")
    async def sync_start(request: Request) -> Response:
        form = await checked_form(request)
        ref = str(form.get("ref", "")).strip() or None
        try:
            jobs.start(ref)
        except RuntimeError as exc:
            _flash(request, "error", str(exc))
        else:
            _flash(request, "ok", f"Sync started: {ref or 'everything'}.")
        return _redirect(request, "dashboard")

    @router.post("/sync/stop", name="sync_stop")
    async def sync_stop(request: Request) -> Response:
        await checked_form(request)
        if jobs.running:
            await jobs.stop()
            _flash(request, "ok", "Sync stopped. The next sync resumes where it left off.")
        else:
            _flash(request, "info", "No sync is running.")
        return _redirect(request, "dashboard")

    @router.post("/server/restart", name="server_restart")
    async def server_restart(request: Request) -> Response:
        await checked_form(request)
        try:
            await server.restart()
        except Exception as exc:  # noqa: BLE001 - shown on the page
            _flash(request, "error", f"MCP restart failed: {_describe(exc)}")
        else:
            _flash(request, "ok", "MCP server restarted.")
        return _redirect(request, "dashboard")

    # -- settings ------------------------------------------------------------

    def settings_page(
        request: Request,
        *,
        submitted: Mapping[str, str] | None = None,
        errors: Mapping[str, str] | None = None,
        checks: object = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        stored = control.settings.display_values()
        try:
            problems = control.settings.problems()
        except Exception as exc:  # noqa: BLE001 - shown on the page
            problems = {"settings": _describe(exc)}
        shown: dict[str, str] = {}
        for field in setting_fields():
            if field.secret:
                continue  # never rendered, not even masked
            if submitted is not None and field.name in submitted:
                shown[field.name] = submitted[field.name]
            else:
                shown[field.name] = stored.get(field.name) or ""
        return render(request, "settings.html", {
            "groups": _grouped_fields(),
            "values": shown,
            "is_set": {name: value is not None for name, value in stored.items()},
            "errors": dict(errors or {}),
            "problems": problems,
            "checks": checks,
        }, status_code=status_code)

    @router.get("/settings", name="settings", response_class=HTMLResponse)
    async def settings_form(request: Request) -> Response:
        return settings_page(request)

    @router.post("/settings", name="settings_save", response_class=HTMLResponse)
    async def settings_save(request: Request) -> Response:
        form = await checked_form(request)
        stored = control.settings.display_values()
        changes: dict[str, str] = {}
        unset: list[str] = []
        errors: dict[str, str] = {}
        submitted: dict[str, str] = {}
        for field in setting_fields():
            raw = str(form.get(field.name, ""))
            if not field.secret:
                raw = raw.strip()
                submitted[field.name] = raw
            if not field.required and form.get(f"reset:{field.name}"):
                if stored.get(field.name) is not None:
                    unset.append(field.name)
                continue
            if field.secret:
                if raw:  # blank keeps the stored secret
                    changes[field.name] = raw
                continue
            current = stored.get(field.name)
            if raw == (current or ""):
                continue
            if raw:
                changes[field.name] = raw
            elif field.required:
                errors[field.name] = "required; can't be cleared"
            else:
                unset.append(field.name)  # cleared: back to the default
        by_name = {field.name: field for field in setting_fields()}
        for name, value in changes.items():
            try:
                control.settings.validate_value(by_name[name], value)
            except ValueError as exc:
                errors[name] = str(exc).removeprefix(f"{name}: ")
        if not errors and changes:
            try:
                control.settings.set_many(changes)
            except ValueError as exc:
                errors["settings"] = str(exc)
        if errors:
            return settings_page(request, submitted=submitted, errors=errors, status_code=400)
        for name in unset:
            control.settings.unset(name)
        changed = sorted([*changes, *unset])
        if changed:
            _flash(request, "ok", "Saved: " + ", ".join(changed) + ".")
        else:
            _flash(request, "info", "Nothing changed.")
        if form.get("action") == "save_restart":
            try:
                await server.restart()
            except Exception as exc:  # noqa: BLE001 - shown on the page
                _flash(request, "error", f"MCP restart failed: {_describe(exc)}")
            else:
                _flash(request, "ok", "MCP server restarted.")
        return _redirect(request, "settings")

    @router.post("/settings/test", name="settings_test", response_class=HTMLResponse)
    async def settings_test(request: Request) -> Response:
        await checked_form(request)
        try:
            checks: object = await control.check_connections()
        except Exception as exc:  # noqa: BLE001 - shown on the page
            checks = [{"name": "connection check", "ok": False, "detail": _describe(exc)}]
        return settings_page(request, checks=checks)

    # -- failures ------------------------------------------------------------

    @router.get("/failures", name="failures", response_class=HTMLResponse)
    async def failures(request: Request) -> Response:
        rows: list[tuple[str, str, str, int]] = []
        error = None
        try:
            rows = await control.failures()
        except Exception as exc:  # noqa: BLE001 - shown on the page
            error = _describe(exc)
        return render(request, "failures.html", {
            "rows": rows, "error": error, "running": jobs.running,
        })

    @router.post("/failures/retry", name="failures_retry")
    async def failures_retry(request: Request) -> Response:
        await checked_form(request)
        try:
            count = await control.retry_failures()
        except Exception as exc:  # noqa: BLE001 - shown on the page
            _flash(request, "error", f"Retry failed: {_describe(exc)}")
        else:
            _flash(
                request,
                "ok",
                f"{count} failed file(s) queued for retry. The next sync picks them up.",
            )
        return _redirect(request, "failures")

    # -- reset ---------------------------------------------------------------

    def reset_word() -> str:
        return control.settings.display_values().get("azdo_project") or _RESET_WORD

    def reset_page(
        request: Request, *, error: str | None = None, status_code: int = 200
    ) -> HTMLResponse:
        return render(request, "reset.html", {
            "expected": reset_word(),
            "running": jobs.running,
            "error": error,
        }, status_code=status_code)

    @router.get("/reset", name="reset", response_class=HTMLResponse)
    async def reset_form(request: Request) -> Response:
        return reset_page(request)

    @router.post("/reset", name="reset_submit", response_class=HTMLResponse)
    async def reset_submit(request: Request) -> Response:
        form = await checked_form(request)
        graph = bool(form.get("graph"))
        state = bool(form.get("state"))
        if jobs.running:
            return reset_page(
                request, error="A sync is running. Stop it before resetting.", status_code=409
            )
        if not (graph or state):
            return reset_page(request, error="Choose what to reset.", status_code=400)
        if str(form.get("confirm", "")).strip() != reset_word():
            return reset_page(
                request,
                error="The confirmation text doesn't match; nothing was reset.",
                status_code=400,
            )
        try:
            await control.reset(state=state, graph=graph)
        except RuntimeError as exc:
            # SyncAlreadyRunningError: a sync from the CLI holds the lock.
            return reset_page(request, error=f"Not reset: {exc}.", status_code=409)
        except Exception as exc:  # noqa: BLE001 - shown on the page
            return reset_page(request, error=f"Reset failed: {_describe(exc)}", status_code=500)
        parts = [part for part, chosen in (("graph", graph), ("sync state", state)) if chosen]
        _flash(request, "ok", "Reset " + " and ".join(parts) + ". Settings were kept.")
        return _redirect(request, "dashboard")

    # -- query ---------------------------------------------------------------

    def environment_names() -> list[str] | None:
        try:
            return [environment.name for environment in control.load_settings().environments]
        except Exception:  # noqa: BLE001 - fall back to a free-text field
            return None

    def query_page(
        request: Request,
        *,
        form: Mapping[str, str] | None = None,
        results: list[dict[str, object]] | None = None,
        error: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        return render(request, "query.html", {
            "form": {"text": "", "environment": "", "release": "", **(form or {})},
            "environments": environment_names(),
            "results": results,
            "error": error,
        }, status_code=status_code)

    @router.get("/query", name="query", response_class=HTMLResponse)
    async def query_form(request: Request) -> Response:
        return query_page(request)

    @router.post("/query", name="query_submit", response_class=HTMLResponse)
    async def query_submit(request: Request) -> Response:
        form = await checked_form(request)
        values = {
            key: str(form.get(key, "")).strip() for key in ("text", "environment", "release")
        }
        if not values["text"]:
            return query_page(request, form=values, error="Enter a question.", status_code=400)
        try:
            results = await control.query(
                values["text"],
                environment=values["environment"] or None,
                release=values["release"] or None,
            )
        except Exception as exc:  # noqa: BLE001 - shown on the page
            return query_page(request, form=values, error=_describe(exc), status_code=500)
        return query_page(request, form=values, results=results)

    app.include_router(router)
    return app
