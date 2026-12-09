"""The traffic proxy, against small real HTTP upstreams (stdlib servers in threads)."""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.testclient import TestClient

from app.proxy import make_proxy


def _upstream(name: str):
    class H(BaseHTTPRequestHandler):
        def _reply(self, extra=None):
            n = int(self.headers.get("content-length") or 0)
            body = json.dumps({
                "name": name, "method": self.command, "path": self.path,
                "body": self.rfile.read(n).decode() if n else "",
                "xff": self.headers.get("x-forwarded-for"),
            }).encode()
            self.send_response(201 if self.command == "POST" else 200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.send_header("x-app", name)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_DELETE = _reply

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def ups():
    a, b = _upstream("a"), _upstream("b")
    yield a, b
    a.shutdown()
    b.shutdown()


def test_round_robin_across_live_replicas(ups):
    a, b = ups
    live = [("v1", a.server_address[1]), ("v1", b.server_address[1])]
    with TestClient(make_proxy(lambda: live)) as c:
        names = [c.get("/x").json()["name"] for _ in range(6)]
    assert names.count("a") == 3 and names.count("b") == 3


def test_forwards_method_path_query_body_and_headers(ups):
    a, _ = ups
    with TestClient(make_proxy(lambda: [("v7", a.server_address[1])])) as c:
        r = c.post("/orders?id=5", content=b'{"qty":2}', headers={"x-forwarded-for": "10.0.0.1"})
    d = r.json()
    assert r.status_code == 201
    assert d["method"] == "POST" and d["path"] == "/orders?id=5" and d["body"] == '{"qty":2}'
    assert d["xff"].startswith("10.0.0.1, ")          # client appended, not replaced
    assert r.headers["x-served-by"] == "v7"           # which version answered
    assert r.headers["x-app"] == "a"                  # upstream headers pass through


def test_dead_replica_fails_over_to_a_live_one(ups):
    a, _ = ups
    live = [("v1", _free_port()), ("v1", a.server_address[1])]   # first one refuses connections
    with TestClient(make_proxy(lambda: live)) as c:
        codes = {c.get("/").status_code for _ in range(4)}
        assert c.post("/", content=b"x").status_code == 201        # connect errors retry POST too
    assert codes == {200}


def test_no_live_version_is_503_and_all_dead_is_502():
    with TestClient(make_proxy(lambda: [])) as c:
        assert c.get("/").status_code == 503
    with TestClient(make_proxy(lambda: [("v1", _free_port())])) as c:
        assert c.get("/").status_code == 502


def test_oversized_body_is_rejected(ups):
    a, _ = ups
    with TestClient(make_proxy(lambda: [("v1", a.server_address[1])], max_body=10)) as c:
        assert c.post("/", content=b"x" * 11).status_code == 413


def test_backends_are_read_per_request(ups):
    a, b = ups
    live = [("v1", a.server_address[1])]
    with TestClient(make_proxy(lambda: live)) as c:
        assert c.get("/").headers["x-served-by"] == "v1"
        live[:] = [("v2", b.server_address[1])]          # controller switched versions
        assert c.get("/").headers["x-served-by"] == "v2"
