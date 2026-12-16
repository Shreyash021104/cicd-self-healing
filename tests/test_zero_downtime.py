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
from app.pod import flaky_pod_factory, real_pod_factory, slow_pod_factory
from app.proxy import TrafficStats, make_proxy
from app.spec import Canary

PROXY_PORT = 8199


@pytest.fixture
def stack(store):
    ctl = Controller(real_pod_factory, store, replicas=2, base_port=9700,
                     readiness_timeout=15, readiness_interval=0.1, smoke_attempts=2,
                     drain_seconds=0.5, stats=TrafficStats(), canary_interval=0.05)
    proxy = make_proxy(ctl.backends, routes=ctl.routes, stats=ctl.stats)
    server = uvicorn.Server(uvicorn.Config(proxy, host="127.0.0.1",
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

    def __init__(self, new_visitors: bool = False):
        # new_visitors: drop cookies before each request, so every request is a new
        # user with a random canary bucket (otherwise one client = one sticky user).
        self.new_visitors = new_visitors
        self.results: list[tuple[int, str]] = []
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        with httpx.Client(timeout=5) as c:
            while not self.stop.is_set():
                if self.new_visitors:
                    c.cookies.clear()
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


def test_flaky_release_canary_limits_the_blast_radius(stack):
    """A build where 1 in 3 requests fails passes readiness AND the smoke test. With a
    plain rolling deploy it takes all traffic; as a canary it only reaches a slice of
    users for a few seconds and is then rolled back."""
    ctl = stack
    assert ctl.deploy("v1")["status"] == "deployed"
    plan = Canary(steps=[25, 50], step_seconds=6, max_error_rate=0.05, min_requests=10)

    with Hammer(new_visitors=True) as h:
        r = ctl.deploy("flaky", factory=flaky_pod_factory(3), canary=plan)
        time.sleep(1.0)                                  # traffic after the rollback
    assert r["status"] == "rolled_back" and "error rate" in r["note"], r["note"]
    assert ctl.current_version == "v1"
    canary_fail = sum(1 for c, v in h.results if c != 200)
    stable_fail = sum(1 for c, v in h.results if c != 200 and v == "v1")
    assert stable_fail == 0
    assert canary_fail <= 0.10 * len(h.results), (canary_fail, len(h.results))
    assert h.results[-1] == (200, "v1")
    print(f"\ncanary: {canary_fail} of {len(h.results)} requests failed "
          f"({canary_fail / len(h.results):.1%}); canary {r['canary']['canary']}")

    # Control: the same build as a plain rolling deploy goes live and keeps failing.
    with Hammer(new_visitors=True) as h:
        assert ctl.deploy("flaky-rolling", factory=flaky_pod_factory(3))["status"] == "deployed"
        time.sleep(3)
    after = h.results[len(h.results) // 2:]
    failed = sum(1 for c, _ in after if c != 200)
    assert failed > 0.2 * len(after)
    print(f"rolling: {failed} of {len(after)} requests failed after the switch "
          f"({failed / len(after):.1%})")


def test_slow_release_is_caught_by_the_latency_gate(stack):
    """A build whose critical path is 300 ms slower, with zero errors: it passes
    readiness and the smoke test. As a canary, real users' p95 gives it away and it is
    rolled back; no request fails at any point."""
    ctl = stack
    assert ctl.deploy("v1")["status"] == "deployed"
    plan = Canary(steps=[25, 50], step_seconds=6, min_requests=10)

    with Hammer(new_visitors=True) as h:
        r = ctl.deploy("slow", factory=slow_pod_factory(300), canary=plan)
        time.sleep(0.5)
    assert r["status"] == "rolled_back" and "p95 latency" in r["note"], r["note"]
    assert ctl.current_version == "v1"
    lat = r["canary"]["latency"]
    assert lat["canary_p95_ms"] > 250 and lat["stable_p95_ms"] < 100, lat
    assert all(c == 200 for c, _ in h.results), "a request failed"
    assert h.results[-1] == (200, "v1")
    slow_served = sum(1 for _, v in h.results if v == "slow")
    print(f"\nlatency gate: canary p95 {lat['canary_p95_ms']} ms vs stable "
          f"{lat['stable_p95_ms']} ms (limit {lat['limit_ms']} ms); {slow_served} of "
          f"{len(h.results)} requests went to the slow build, 0 failed")
