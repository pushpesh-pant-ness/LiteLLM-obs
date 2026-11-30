"""router/readiness.py: the decision API's readiness for health checks that cannot send its token."""

from __future__ import annotations

import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import ROUTER_DIR

sys.path.insert(0, str(ROUTER_DIR))
import readiness  # noqa: E402

TOKEN = "test-only-preview-token"
SECRET_BODY = b'{"ready": false, "phase": "loading_model_deployments", "token": "do-not-leak"}'


@contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def fake_decision_api(status: int, seen: list, location: str = ""):
    """The Router's management API: /ready answers `status` to the right token only."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append((self.path, self.headers.get("Authorization")))
            code = status if self.headers.get("Authorization") == f"Bearer {TOKEN}" else 401
            self.send_response(code)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(SECRET_BODY)))
            self.end_headers()
            self.wfile.write(SECRET_BODY)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def get(url: str, method: str = "GET"):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method=method), timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


@pytest.mark.parametrize("status, ready", [(200, True), (503, False), (500, False)])
def test_ready_only_when_the_decision_api_says_so(status, ready):
    seen: list = []
    with serving(fake_decision_api(status, seen)) as api:
        assert readiness.router_ready(api, TOKEN) is ready
    assert seen == [("/ready", f"Bearer {TOKEN}")]


def test_wrong_token_is_not_ready():
    with serving(fake_decision_api(200, [])) as api:
        assert readiness.router_ready(api, "not-the-token") is False


def test_no_token_is_never_ready_and_sends_nothing():
    seen: list = []
    with serving(fake_decision_api(200, seen)) as api:
        assert readiness.router_ready(api, "") is False
    assert seen == []


def test_unreachable_decision_api_is_not_ready():
    server = fake_decision_api(200, [])
    port = server.server_address[1]
    server.server_close()  # nothing listens there any more
    assert readiness.router_ready(f"http://127.0.0.1:{port}", TOKEN, timeout=1) is False


def test_redirects_are_not_followed():
    # The token must never travel to another address.
    elsewhere: list = []
    with serving(fake_decision_api(200, elsewhere)) as other:
        with serving(fake_decision_api(302, [], location=f"{other}/ready")) as api:
            assert readiness.router_ready(api, TOKEN) is False
    assert elsewhere == []


@pytest.mark.parametrize("status, expected", [(200, 200), (503, 503)])
def test_server_answers_with_a_status_only(status, expected):
    with serving(fake_decision_api(status, [])) as api:
        with serving(readiness.make_server(0, api, TOKEN, address="127.0.0.1")) as ready_url:
            code, body = get(f"{ready_url}/ready")
            head_code, head_body = get(f"{ready_url}/ready", method="HEAD")
    assert code == expected and head_code == expected
    assert body in (b"ready\n", b"not ready\n") and head_body == b""
    assert TOKEN.encode() not in body and b"do-not-leak" not in body


def test_server_serves_only_ready_and_healthy():
    with serving(fake_decision_api(200, [])) as api:
        with serving(readiness.make_server(0, api, TOKEN, address="127.0.0.1")) as ready_url:
            for path in ("/", "/health", "/api/v1/routing/preview", "/ready/../config"):
                assert get(f"{ready_url}{path}")[0] == 404, path
            assert get(f"{ready_url}/ready?probe=alb")[0] == 200
            assert get(f"{ready_url}/healthy")[0] == 200


def test_healthy_waits_for_the_first_ready():
    # A loading Router must stay out of Cloud Map: /healthy is /ready until then.
    seen: list = []
    with serving(fake_decision_api(503, seen)) as api:
        with serving(readiness.make_server(0, api, TOKEN, address="127.0.0.1")) as ready_url:
            assert get(f"{ready_url}/healthy")[0] == 503
    assert seen == [("/ready", f"Bearer {TOKEN}")]


def test_healthy_is_liveness_once_ready():
    # A busy Router that answers /ready slowly or with 503 must not be replaced
    # by ECS: after the first ready, /healthy only needs the port to accept.
    status = {"ready": 200}
    seen: list = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.path)
            self.send_response(status["ready"])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    api_server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    with serving(api_server) as api:
        with serving(readiness.make_server(0, api, TOKEN, address="127.0.0.1")) as ready_url:
            assert get(f"{ready_url}/healthy")[0] == 200  # first ready
            status["ready"] = 503  # busy or degraded
            seen.clear()
            assert get(f"{ready_url}/healthy")[0] == 200
            assert seen == [], "liveness must not call /ready"
            assert get(f"{ready_url}/ready")[0] == 503, "the ALB still sees readiness"
    # The Router is gone: nothing listens on its port any more.
    port = int(api.rsplit(":", 1)[1])
    assert readiness.router_listening(f"http://127.0.0.1:{port}", timeout=1) is False


def test_listening_check_needs_no_token():
    with serving(fake_decision_api(200, [])) as api:
        assert readiness.router_listening(api) is True


def test_defaults_match_the_router_config(router_config):
    assert readiness.DEFAULT_DECISION_API.endswith(f":{router_config['global']['services']['management_api']['port']}")
    assert readiness.UPSTREAM_TIMEOUT_S < 5, "must answer within the ALB health check timeout"
