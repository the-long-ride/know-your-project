"""Request hardening for the admin UI: security headers, CSRF tokens and a
failed-login throttle. All state is in memory; the UI is a single process."""

import hmac
import secrets
import time
from collections.abc import Callable

from fastapi import HTTPException, Request
from starlette.datastructures import FormData, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CSRF_FIELD = "csrf_token"
_CSRF_SESSION_KEY = "csrf"

# No inline scripts or styles anywhere: all JS and CSS are static files.
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)
_HEADERS = {
    "Content-Security-Policy": _CSP,
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Opener-Policy": "same-origin",
}


class SecurityHeadersMiddleware:
    """Adds the security headers to every response, and `no-store` to pages
    so a shared machine's browser cache never keeps admin views."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _HEADERS.items():
                    headers[name] = value
                if headers.get("content-type", "").startswith("text/html"):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_headers)


def csrf_token(request: Request) -> str:
    """The session's CSRF token, created on first use."""
    token = request.session.get(_CSRF_SESSION_KEY)
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        request.session[_CSRF_SESSION_KEY] = token
    return token


def rotate_csrf_token(request: Request) -> None:
    request.session[_CSRF_SESSION_KEY] = secrets.token_urlsafe(32)


async def checked_form(request: Request) -> FormData:
    """The request's form, after verifying its CSRF token; 403 otherwise."""
    form = await request.form()
    expected = request.session.get(_CSRF_SESSION_KEY)
    provided = form.get(CSRF_FIELD)
    if (
        not isinstance(expected, str)
        or not isinstance(provided, str)
        or not hmac.compare_digest(provided.encode(), expected.encode())
    ):
        raise HTTPException(status_code=403, detail="CSRF token missing or invalid")
    return form


class LoginThrottle:
    """Locks a client out after repeated failed logins. The first few
    failures are free; after that each failure doubles the lockout, up to a
    cap. A successful login clears the record."""

    def __init__(
        self,
        *,
        free_attempts: int = 5,
        base_lockout: float = 30.0,
        max_lockout: float = 900.0,
        max_clients: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._free = free_attempts
        self._base = base_lockout
        self._max = max_lockout
        self._max_clients = max_clients
        self._clock = clock
        self._failures: dict[str, tuple[int, float]] = {}

    def locked_for(self, client: str) -> float:
        """Seconds until `client` may try again; 0 when it may now."""
        _, locked_until = self._failures.get(client, (0, 0.0))
        return max(0.0, locked_until - self._clock())

    def failure(self, client: str) -> None:
        count, _ = self._failures.get(client, (0, 0.0))
        count += 1
        locked_until = 0.0
        if count >= self._free:
            lockout = min(self._max, self._base * 2 ** (count - self._free))
            locked_until = self._clock() + lockout
        if client not in self._failures and len(self._failures) >= self._max_clients:
            # Bounded memory: forget the oldest record rather than grow.
            self._failures.pop(next(iter(self._failures)))
        self._failures[client] = (count, locked_until)

    def success(self, client: str) -> None:
        self._failures.pop(client, None)
