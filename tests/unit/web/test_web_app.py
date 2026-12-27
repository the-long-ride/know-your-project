import asyncio
import json

from know_your_project.web.events import event_stream
from know_your_project.web.security import LoginThrottle

from .support import PASSWORD, SECRET_TOKEN, USERNAME, FakeJobs, Harness, csrf, login


def test_pages_redirect_to_login_when_logged_out(harness: Harness) -> None:
    for path in ("/ui/", "/ui/settings", "/ui/failures", "/ui/reset", "/ui/query"):
        response = harness.client.get(path, follow_redirects=False)
        assert response.status_code == 303, path
        assert response.headers["location"] == "/ui/login"


def test_post_while_logged_out_redirects_and_does_nothing(harness: Harness) -> None:
    response = harness.client.post("/ui/sync/start", data={}, follow_redirects=False)
    assert response.status_code == 303
    assert harness.jobs.started == []


def test_login_page_sets_security_headers_and_mount_relative_links(harness: Harness) -> None:
    response = harness.client.get("/ui/login")
    assert response.status_code == 200
    headers = response.headers
    assert "default-src 'self'" in headers["content-security-policy"]
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "no-store"
    assert 'href="/ui/static/app.css"' in response.text
    assert 'action="/ui/login"' in response.text
    assert "<script>" not in response.text  # CSP: no inline scripts


def test_static_files_are_served(harness: Harness) -> None:
    assert harness.client.get("/ui/static/app.js").status_code == 200
    assert harness.client.get("/ui/static/app.css").status_code == 200


def test_bad_login_is_rejected(harness: Harness) -> None:
    token = csrf(harness.client.get("/ui/login").text)
    response = harness.client.post(
        "/ui/login", data={"csrf_token": token, "username": USERNAME, "password": "wrong"}
    )
    assert response.status_code == 401
    assert "Invalid username or password" in response.text
    assert harness.client.get("/ui/", follow_redirects=False).status_code == 303


def test_repeated_bad_logins_lock_the_client_out(harness: Harness) -> None:
    token = csrf(harness.client.get("/ui/login").text)
    for _ in range(5):
        harness.client.post(
            "/ui/login", data={"csrf_token": token, "username": USERNAME, "password": "wrong"}
        )
    # Even the right password is refused while locked out.
    response = harness.client.post(
        "/ui/login", data={"csrf_token": token, "username": USERNAME, "password": PASSWORD}
    )
    assert response.status_code == 429
    assert "Too many failed attempts" in response.text


def test_throttle_lockout_grows_and_clears_on_success() -> None:
    now = [1000.0]
    throttle = LoginThrottle(clock=lambda: now[0])
    for _ in range(4):
        throttle.failure("c")
    assert throttle.locked_for("c") == 0
    throttle.failure("c")
    assert throttle.locked_for("c") == 30
    now[0] += 31
    throttle.failure("c")
    assert throttle.locked_for("c") == 60
    throttle.success("c")
    assert throttle.locked_for("c") == 0


def test_good_login_reaches_the_dashboard(harness: Harness) -> None:
    login(harness.client)
    response = harness.client.get("/ui/")
    assert response.status_code == 200
    assert "Dashboard" in response.text
    assert "running" in response.text  # MCP status
    assert "refs/tags/v1.0.0" in response.text  # release table
    assert 'data-events-url="/ui/events"' in response.text


def test_post_without_or_with_wrong_csrf_token_is_forbidden(harness: Harness) -> None:
    login(harness.client)
    assert harness.client.post("/ui/sync/start", data={}).status_code == 403
    response = harness.client.post("/ui/sync/start", data={"csrf_token": "forged"})
    assert response.status_code == 403
    assert harness.jobs.started == []


def test_login_itself_requires_csrf(harness: Harness) -> None:
    harness.client.get("/ui/login")
    response = harness.client.post(
        "/ui/login", data={"username": USERNAME, "password": PASSWORD}
    )
    assert response.status_code == 403


def test_logout_ends_the_session(harness: Harness) -> None:
    token = login(harness.client)
    response = harness.client.post(
        "/ui/logout", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.headers["location"] == "/ui/login"
    assert harness.client.get("/ui/", follow_redirects=False).status_code == 303


def test_settings_page_never_renders_secret_values(harness: Harness) -> None:
    login(harness.client)
    response = harness.client.get("/ui/settings")
    assert response.status_code == 200
    assert SECRET_TOKEN not in response.text
    assert "********" not in response.text
    assert "unchanged — type to replace" in response.text
    assert 'value="Demo"' in response.text  # non-secret prefilled


def test_settings_save_keeps_blank_secret_and_stores_changes(harness: Harness) -> None:
    token = login(harness.client)
    response = harness.client.post(
        "/ui/settings",
        data={
            "csrf_token": token,
            "azdo_project": "Renamed",
            "azdo_token": "",
            "neo4j_user": "graph",
            "action": "save",
        },
    )
    assert response.status_code == 200
    assert "Saved" in response.text
    assert SECRET_TOKEN not in response.text
    values = harness.store.values()
    assert values["azdo_token"] == SECRET_TOKEN
    assert values["azdo_project"] == "Renamed"
    assert values["neo4j_user"] == "graph"
    assert harness.server.restarts == 0


def test_settings_save_replaces_typed_secret_and_restarts(harness: Harness) -> None:
    token = login(harness.client)
    harness.client.post(
        "/ui/settings",
        data={
            "csrf_token": token,
            "azdo_project": "Demo",
            "azdo_token": "a-brand-new-token",
            "action": "save_restart",
        },
    )
    assert harness.store.values()["azdo_token"] == "a-brand-new-token"
    assert harness.server.restarts == 1


def test_settings_save_shows_field_errors_and_saves_nothing(harness: Harness) -> None:
    token = login(harness.client)
    response = harness.client.post(
        "/ui/settings",
        data={
            "csrf_token": token,
            "azdo_project": "Changed",
            "azdo_release_limit": "zero",
            "azdo_token": "short",
        },
    )
    assert response.status_code == 400
    assert "has-error" in response.text
    assert 'value="short"' not in response.text  # secrets are never echoed back
    values = harness.store.values()
    assert values["azdo_project"] == "Demo"
    assert values["azdo_token"] == SECRET_TOKEN


def test_settings_reset_to_default_unsets(harness: Harness) -> None:
    harness.store.set("neo4j_user", "custom")
    token = login(harness.client)
    harness.client.post(
        "/ui/settings",
        data={
            "csrf_token": token, "azdo_project": "Demo", "neo4j_user": "custom",
            "reset:neo4j_user": "1",
        },
    )
    assert "neo4j_user" not in harness.store.values()


def test_test_connections_lists_results(harness: Harness) -> None:
    token = login(harness.client)
    response = harness.client.post("/ui/settings/test", data={"csrf_token": token})
    assert response.status_code == 200
    assert "neo4j" in response.text
    assert "refused" in response.text


def test_start_and_stop_sync_call_the_manager(harness: Harness) -> None:
    token = login(harness.client)
    response = harness.client.post(
        "/ui/sync/start", data={"csrf_token": token, "ref": " refs/tags/v1.0.0 "},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/ui/"
    assert harness.jobs.started == ["refs/tags/v1.0.0"]
    harness.client.post("/ui/sync/stop", data={"csrf_token": token})
    assert harness.jobs.stopped == 1
    harness.client.post("/ui/sync/start", data={"csrf_token": token, "ref": ""})
    assert harness.jobs.started == ["refs/tags/v1.0.0", None]


def test_start_while_running_shows_error(harness: Harness) -> None:
    token = login(harness.client)
    harness.jobs.state.phase = "running"
    response = harness.client.post("/ui/sync/start", data={"csrf_token": token})
    assert "already running" in response.text
    assert harness.jobs.started == []


def test_restart_button_restarts_mcp(harness: Harness) -> None:
    token = login(harness.client)
    response = harness.client.post("/ui/server/restart", data={"csrf_token": token})
    assert "MCP server restarted" in response.text
    assert harness.server.restarts == 1


def test_reset_requires_matching_confirmation(harness: Harness) -> None:
    token = login(harness.client)
    page = harness.client.get("/ui/reset")
    assert 'data-expected="Demo"' in page.text
    response = harness.client.post(
        "/ui/reset", data={"csrf_token": token, "graph": "1", "state": "1", "confirm": "nope"}
    )
    assert response.status_code == 400
    assert harness.control.reset_calls == []
    response = harness.client.post(
        "/ui/reset", data={"csrf_token": token, "state": "1", "confirm": "Demo"}
    )
    assert response.status_code == 200
    assert harness.control.reset_calls == [{"state": True, "graph": False}]


def test_reset_refused_while_sync_runs(harness: Harness) -> None:
    token = login(harness.client)
    harness.jobs.state.phase = "running"
    response = harness.client.post(
        "/ui/reset", data={"csrf_token": token, "graph": "1", "confirm": "Demo"}
    )
    assert response.status_code == 409
    assert harness.control.reset_calls == []


def test_reset_lock_error_is_shown(harness: Harness) -> None:
    token = login(harness.client)
    harness.control.reset_error = RuntimeError("a sync or reset is already running")
    response = harness.client.post(
        "/ui/reset", data={"csrf_token": token, "graph": "1", "confirm": "Demo"}
    )
    assert response.status_code == 409
    assert "already running" in response.text


def test_failures_and_retry(harness: Harness) -> None:
    token = login(harness.client)
    assert "src/app.py" in harness.client.get("/ui/failures").text
    response = harness.client.post("/ui/failures/retry", data={"csrf_token": token})
    assert harness.control.retried == 1
    assert "next sync picks them up" in response.text


def test_query_shows_results_and_escapes(harness: Harness) -> None:
    token = login(harness.client)
    response = harness.client.post(
        "/ui/query", data={"csrf_token": token, "text": "<b>where</b>"}
    )
    assert response.status_code == 200
    assert "answer to &lt;b&gt;where&lt;/b&gt;" in response.text
    assert "<b>where</b>" not in response.text


async def test_event_stream_yields_state_then_events_and_unsubscribes() -> None:
    jobs = FakeJobs()
    stream = event_stream(jobs, heartbeat=0.01)  # type: ignore[arg-type]
    first = await anext(stream)
    assert first.startswith("data: ")
    assert json.loads(first.removeprefix("data: "))["state"]["phase"] == "idle"
    assert len(jobs.subscribers) == 1
    assert await anext(stream) == ": heartbeat\n\n"
    queue = next(iter(jobs.subscribers))
    queue.put_nowait({"event": {"event": "sync_progress", "percent": 42}})
    message = await asyncio.wait_for(anext(stream), timeout=1)
    assert json.loads(message.removeprefix("data: "))["event"]["percent"] == 42
    await stream.aclose()
    assert jobs.subscribers == set()


def test_dashboard_renders_when_status_fails(harness: Harness) -> None:
    login(harness.client)

    async def broken() -> None:
        raise OSError("database unavailable")

    harness.control.status = broken  # type: ignore[assignment,method-assign]
    response = harness.client.get("/ui/")
    assert response.status_code == 200
    assert "database unavailable" in response.text


def test_stop_button_asks_for_confirmation_and_durations_render(harness: Harness) -> None:
    login(harness.client)
    harness.jobs.state.progress = {"done": 3, "total": 9, "elapsed": "1m06s", "eta": "17d03h05m"}
    text = harness.client.get("/ui/").text
    stop_form = text.split('action="/ui/sync/stop"')[1].split(">")[0]
    assert "data-confirm=" in stop_form
    assert "1m06s" in text
    assert "17d03h05m" in text


def test_dashboard_lists_settings_problems_and_recent_events(harness: Harness) -> None:
    login(harness.client)
    harness.jobs.state.events.append((0.0, "sync_progress", {"done": 3, "total": 9}))
    response = harness.client.get("/ui/")
    assert "Fix settings" in response.text  # the fixture's settings are incomplete
    assert "done=3" in response.text
