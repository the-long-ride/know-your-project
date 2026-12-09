"""An opt-in, separate-credential operator control; not an MCP tool."""

import base64
import hmac
import re
from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", re.IGNORECASE)
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def admin_endpoint(
    token: str, current: Callable[[], bool], update: Callable[[bool], None]
) -> Callable[[Request], Awaitable[Response]]:
    if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) is None:
        raise ValueError("MCP Code Mode operator token must be 32–128 URL-safe characters")
    authorization = b"Basic " + base64.b64encode(f"operator:{token}".encode())

    async def endpoint(request: Request) -> Response:
        host = request.headers.get("host", "")
        if (
            request.client is None
            or request.client.host not in {"127.0.0.1", "::1"}
            or not _HOST.fullmatch(host)
            or any(key.lower().startswith(("forwarded", "x-forwarded-")) for key in request.headers)
        ):
            return Response(status_code=404, headers=_HEADERS)
        if not hmac.compare_digest(
            request.headers.get("authorization", "").encode(), authorization
        ):
            return Response(
                status_code=401,
                headers={**_HEADERS, "WWW-Authenticate": 'Basic realm="Code Mode operator"'},
            )
        if request.method == "POST":
            if request.headers.get("origin") != f"{request.url.scheme}://{host}":
                return Response(status_code=403, headers=_HEADERS)
            if request.headers.get("content-type") != "application/x-www-form-urlencoded":
                return Response(status_code=415, headers=_HEADERS)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 32:
                    return Response(status_code=413, headers=_HEADERS)
                body.extend(chunk)
            if bytes(body) not in (b"enabled=on", b"enabled=off"):
                return Response(status_code=400, headers=_HEADERS)
            update(body == b"enabled=on")

        enabled = current()
        return HTMLResponse(
            "<!doctype html><html lang='en'><meta charset='utf-8'>"
            "<title>Know Your Project · Code Mode</title><main>"
            "<h1>Local Code Mode</h1>"
            f"<p>Status: <strong>{'On' if enabled else 'Off'}</strong></p>"
            "<p>Applies to this process only. Direct MCP tools are unchanged.</p>"
            "<form method='post' action='/admin/code-mode'>"
            "<button name='enabled' value='on'>Turn on</button> "
            "<button name='enabled' value='off'>Turn off</button></form></main></html>",
            headers=_HEADERS,
        )

    return endpoint
