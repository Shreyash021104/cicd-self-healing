"""End to end: real subprocess replicas behind the real traffic proxy, with a client
hammering the proxy the whole time. This is the test that backs the README's
"zero downtime" claim with a number: every request must get a 200 through a good
upgrade, a broken release that is rolled back, and a crashed replica."""
import threading
import time

import httpx
import pytest
import uvicorn

from app.controller import Controller
from app.pod import real_pod_factory
from app.proxy import make_proxy

PROXY_PORT = 8199


@pytest.fixture
def stack(store):
    ctl = Controller(real_pod_factory, store, replicas=2, base_port=9700,
                     readiness_timeout=15, readiness_interval=0.1, smoke_attempts=2,
                     drain_seconds=0.5)
    server = uvicorn.Server(uvicorn.Config(make_proxy(ctl.backends), host="127.0.0.1",
                                           port=PROXY_PORT, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    yield ctl
    server.should_exit = True
    t.join(timeout=5)
    ctl.stop_all()


class Hammer:
    """Sends GET /work through the proxy back to back and records every answer."""

    def __init__(self):
        self.results: list[tuple[int, str]] = []
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        with httpx.Client(timeout=5) as c:
            while not self.stop.is_set():
                try:
                    r = c.get(f"http://127.0.0.1:{PROXY_PORT}/work")
                    self.results.append((r.status_code, r.headers.get("x-served-by", "")))
                except httpx.HTTPError as e:
                    self.results.append((0, e.__class__.__name__))

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.t.join(timeout=10)


def test_no_failed_requests_through_upgrade_rollback_and_crash(stack):
    ctl = stack
    assert ctl.deploy("v1")["status"] == "deployed"

    with Hammer() as h:
        assert ctl.deploy("v2")["status"] == "deployed"                       # good upgrade
        assert ctl.deploy("v3", broken_work=True)["status"] == "rolled_back"  # bad release
        ctl.pods[0].crash()                                                   # runtime crash
        ctl.monitor_once()
        time.sleep(0.3)

    codes = [c for c, _ in h.results]
    served = [v for _, v in h.results]
    failures = [r for r in h.results if r[0] != 200]
    assert len(codes) > 50, f"hammer only sent {len(codes)} requests"
    assert failures == [], f"{len(failures)} of {len(codes)} requests failed: {failures[:5]}"
    assert "v1" in served and "v2" in served
    assert "v3" not in served                       # the broken build never took traffic
    assert served[-1] == "v2"                       # still on the last good version
    print(f"\nzero-downtime: {len(codes)} requests, 0 failed, versions seen {sorted(set(served))}")
