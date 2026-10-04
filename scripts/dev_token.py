"""Throwaway JWKS server + matching bearer token, for manually testing the MCP
endpoint locally without a real identity provider.

Usage:
    uv run python scripts/dev_token.py --projects payments,orders

Leave it running, then in another shell:
    export MCP_JWT_JWKS_URI=http://127.0.0.1:8081/jwks.json
    export MCP_JWT_ISSUER=http://127.0.0.1:8081/
    export MCP_JWT_AUDIENCE=know-your-project
    curl -H "Authorization: Bearer <token printed above>" http://127.0.0.1:8000/mcp

Never point this at anything but a local dev instance: the signing key is
generated fresh each run and is not a real trust anchor.
"""

import argparse
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

KID = "dev-key-1"


def _make_handler(jwks: dict) -> type[BaseHTTPRequestHandler]:
    body = json.dumps(jwks).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--audience", default="know-your-project")
    parser.add_argument("--subject", default="dev-user")
    parser.add_argument("--projects", default="", help="comma-separated projects claim")
    parser.add_argument("--scopes", default="knowledge.read")
    parser.add_argument("--ttl-minutes", type=int, default=120)
    args = parser.parse_args()

    issuer = f"http://127.0.0.1:{args.port}/"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk.update({"kid": KID, "alg": "RS256", "use": "sig"})

    server = ThreadingHTTPServer(("127.0.0.1", args.port), _make_handler({"keys": [jwk]}))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    claims = {
        "sub": args.subject,
        "iss": issuer,
        "aud": args.audience,
        "azp": "dev-token-script",
        "scope": args.scopes,
        "exp": datetime.now(UTC) + timedelta(minutes=args.ttl_minutes),
        "projects": [p.strip() for p in args.projects.split(",") if p.strip()],
    }
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": KID})

    print(f"JWKS serving at:      http://127.0.0.1:{args.port}/jwks.json")
    print()
    print("Set in .env / environment:")
    print(f"  MCP_JWT_JWKS_URI={issuer}jwks.json")
    print(f"  MCP_JWT_ISSUER={issuer}")
    print(f"  MCP_JWT_AUDIENCE={args.audience}")
    print()
    print("Bearer token (valid "
          f"{args.ttl_minutes} min, projects={claims['projects']}):")
    print(token)
    print()
    print("Keep this process running while you test - restart the app after")
    print("changing MCP_JWT_* env vars. Press Ctrl+C to stop.")

    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
