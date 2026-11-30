#!/usr/bin/env python3
"""Unauthenticated health checks for the Router: GET :8081/ready and /healthy.

The Router's only interface is its decision API (:8080), and that API's
/ready needs the bearer token, which a health check cannot send. This small
server answers with a status code only:

  GET /ready    200 when the decision API reports ready (decision model loaded),
                503 otherwise. For the ALB target group of the decision API.
  GET /healthy  Before the Router has first been ready: the same as /ready.
                After that: 200 while the decision API port accepts connections.
                For the ECS container health check (which also gates the
                bundled LiteLLM's Cloud Map lookups) and docker-compose.
  anything else 404

Why two: ECS replaces a task whose container health check fails. /ready needs
the Router to answer within 3 s, which a Router busy with long CPU decisions
may not do, so a readiness-based container check would replace busy, working
tasks under load and push their traffic onto the rest. /healthy keeps new
tasks out of Cloud Map until the decision model is loaded, then only fails if
the Router stops listening (a TCP connect, which the kernel accepts even when
the Router is busy).

Nothing from the Router's answer is passed on, and the token never leaves this
process.

Started in the background by router/entrypoint.sh. Standard library only (it
runs on the Router image's python3).

Environment:
  ROUTER_PREVIEW_TOKEN   the decision API token (without it, never ready)
  ROUTER_READY_PORT      port to listen on (default 8081)
  ROUTER_DECISION_API    the decision API's base URL (default http://127.0.0.1:8080)
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 8081
DEFAULT_DECISION_API = "http://127.0.0.1:8080"
# Below the ALB health check timeout (5 s).
UPSTREAM_TIMEOUT_S = 3.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never follow: the token must stay on this host
        return None


# No proxy: the decision API is on this host, and the token must not leave it.
_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def router_ready(decision_api: str, token: str, timeout: float = UPSTREAM_TIMEOUT_S) -> bool:
    """True only when the decision API answers /ready with HTTP 200."""
    if not token:
        return False
    request = urllib.request.Request(f"{decision_api.rstrip('/')}/ready", method="GET")
    request.add_header("Authorization", f"Bearer {token}")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def router_listening(decision_api: str, timeout: float = UPSTREAM_TIMEOUT_S) -> bool:
    """True when the decision API's port accepts a TCP connection (liveness).

    The kernel completes the handshake from the listen backlog, so this stays
    true while the Router is busy, and turns false when the process is gone.
    """
    parts = urllib.parse.urlsplit(decision_api)
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
        with socket.create_connection((parts.hostname or "127.0.0.1", port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def make_server(port: int, decision_api: str, token: str, address: str = "0.0.0.0") -> ThreadingHTTPServer:
    # Set once the Router has been ready; from then on /healthy checks liveness only.
    been_ready = threading.Event()

    def ready() -> bool:
        if router_ready(decision_api, token):
            been_ready.set()
            return True
        return False

    def healthy() -> bool:
        return router_listening(decision_api) if been_ready.is_set() else ready()

    class Handler(BaseHTTPRequestHandler):
        server_version = "smart-router-readiness"
        sys_version = ""

        def _answer(self, with_body: bool) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/ready":
                status, body = (200, b"ready\n") if ready() else (503, b"not ready\n")
            elif path == "/healthy":
                status, body = (200, b"healthy\n") if healthy() else (503, b"not healthy\n")
            else:
                status, body = 404, b"not found\n"
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if with_body:
                self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - http.server naming
            self._answer(with_body=True)

        def do_HEAD(self) -> None:  # noqa: N802
            self._answer(with_body=False)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            pass  # one request every few seconds from each health checker: not worth a log line

    return ThreadingHTTPServer((address, port), Handler)


def main() -> int:
    try:
        port = int(os.environ.get("ROUTER_READY_PORT", "").strip() or DEFAULT_PORT)
    except ValueError:
        print("readiness: ROUTER_READY_PORT must be a port number", file=sys.stderr)
        return 1
    decision_api = os.environ.get("ROUTER_DECISION_API", "").strip() or DEFAULT_DECISION_API
    token = os.environ.get("ROUTER_PREVIEW_TOKEN", "").strip()
    if not token:
        print("readiness: ROUTER_PREVIEW_TOKEN is empty; /ready and /healthy will always answer 503", file=sys.stderr)
    try:
        server = make_server(port, decision_api, token)
    except OSError as error:
        # router/entrypoint.sh restarts this process; say why it stopped.
        print(f"readiness: cannot listen on :{port}: {error}", file=sys.stderr)
        return 1
    print(f"readiness: GET :{port}/ready (readiness) and /healthy (container health) are up", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
