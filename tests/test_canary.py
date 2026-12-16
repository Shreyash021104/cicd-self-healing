"""Canary releases: the controller's error-rate gate, with fake pods and a traffic
feeder that writes into the same TrafficStats counters the real proxy uses."""
import threading
import time

import pytest

from app.controller import Controller
from app.pod import fake_pod_factory
from app.proxy import TrafficStats
from app.spec import Canary, SpecError, parse_spec

FAST = dict(steps=[10, 50], step_seconds=0.3, max_error_rate=0.05, min_requests=5)


@pytest.fixture
def ctl(store):
    c = Controller(fake_pod_factory, store, replicas=2, base_port=9600,
                   readiness_timeout=0.4, readiness_interval=0.02, smoke_attempts=2,
                   stats=TrafficStats(), canary_interval=0.01)
    c.deploy("v1")
    return c


class Feeder:
    """Simulates users while a canary runs: for every routed request, record an
    error with the given rate for the canary or the stable replicas."""

    def __init__(self, ctl, canary_error_every=0, stable_error_every=0, per_tick=4,
                 canary_seconds=None, stable_seconds=None):
        self.ctl, self.ce, self.se, self.per_tick = ctl, canary_error_every, stable_error_every, per_tick
        # How long each simulated answer took (None: not timed, latency is not judged).
        self.cs, self.ss = canary_seconds, stable_seconds
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)
        self.n = 0

    def _run(self):
        while not self.stop.is_set():
            stable, canary, _ = self.ctl.routes()
            for _ in range(self.per_tick):
                self.n += 1
                for every, secs, group in ((self.ce, self.cs, canary), (self.se, self.ss, stable)):
                    for _v, port in group:
                        self.ctl.stats.record(port, bool(every) and self.n % every == 0, secs)
            time.sleep(0.005)

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.t.join(timeout=2)


def test_healthy_canary_is_promoted(ctl, store):
    old = ctl.pods
    with Feeder(ctl):
        r = ctl.deploy("v2", canary=Canary(**FAST))
    assert r["status"] == "deployed" and r["strategy"] == "canary"
    assert r["note"].startswith("healthy (canary: 0 of ")
    assert r["canary"]["phase"] == "passed" and r["canary"]["canary"][0] >= 5
    assert ctl.current_version == "v2" and all(not p.alive() for p in old)
    assert ctl.routes()[1] == [] and ctl.routes()[2] == 0       # split cleared
    msgs = [e["message"] for e in store.recent_events(40)]
    assert any("canary step 2/2: 50% of users on v2" in m for m in msgs)


def test_erroring_canary_is_rolled_back_and_stable_untouched(ctl):
    v1 = ctl.pods
    with Feeder(ctl, canary_error_every=3):
        r = ctl.deploy("v2", canary=Canary(**{**FAST, "step_seconds": 5}))
    assert r["status"] == "rolled_back"
    assert "canary failed: error rate" in r["note"] and "above the limit 5%" in r["note"]
    assert r["canary"]["phase"] == "failed"
    assert ctl.current_version == "v1" and ctl.pods is v1 and all(p.alive() for p in v1)
    assert ctl.routes()[1] == [] and ctl.routes()[2] == 0


def test_canary_is_judged_relative_to_stable(ctl):
    # A shared dependency is failing for everyone: the canary is no worse, so it passes.
    with Feeder(ctl, canary_error_every=4, stable_error_every=4):
        r = ctl.deploy("v2", canary=Canary(**FAST))
    assert r["status"] == "deployed", r["note"]
    c_req, c_err = r["canary"]["canary"]
    assert c_err > 0 and r["canary"]["limit"] > 0.05


def test_low_traffic_with_errors_fails_but_no_errors_passes(ctl):
    # No feeder: the canary sees no traffic at all and nothing failed -> passes.
    r = ctl.deploy("v2", canary=Canary(**{**FAST, "min_requests": 1000}))
    assert r["status"] == "deployed"
    # A little traffic with a failure, under min_requests -> not proven healthy.
    with Feeder(ctl, canary_error_every=2, per_tick=1):
        r = ctl.deploy("v3", canary=Canary(**{**FAST, "min_requests": 10**6}))
    assert r["status"] == "rolled_back" and "too little traffic" in r["note"]
    assert ctl.current_version == "v2"


def _during_canary(ctl, action):
    def go():
        deadline = time.time() + 5
        while not ctl.canary_running() and time.time() < deadline:
            time.sleep(0.01)
        assert ctl.canary_command(action)
    t = threading.Thread(target=go)
    t.start()
    return t


def test_operator_abort_and_promote(ctl):
    long = Canary(**{**FAST, "step_seconds": 30})
    t = _during_canary(ctl, "abort")
    started = time.time()
    r = ctl.deploy("v2", canary=long)
    t.join()
    assert r["status"] == "rolled_back" and "aborted by operator" in r["note"]
    assert time.time() - started < 5 and ctl.current_version == "v1"

    t = _during_canary(ctl, "promote")
    r = ctl.deploy("v3", canary=long)
    t.join()
    assert r["status"] == "deployed" and "promoted by operator" in r["note"]
    assert ctl.current_version == "v3"
    assert not ctl.canary_command("abort")           # nothing running any more


def test_canary_replica_dying_fails_the_canary(ctl):
    # Our own factory, so we hold the canary pods and can crash one mid-canary.
    made = []

    def factory(*a):
        pod = fake_pod_factory(*a)
        made.append(pod)
        return pod

    def crash_soon():
        while not ctl.canary_running():
            time.sleep(0.01)
        made[0].crash()
    threading.Thread(target=crash_soon, daemon=True).start()
    r = ctl.deploy("v2", factory=factory, canary=Canary(**{**FAST, "step_seconds": 5}))
    assert r["status"] == "rolled_back" and "stopped answering its health check" in r["note"]


def test_self_healing_keeps_working_during_a_canary(ctl):
    healed = {}

    def crash_and_heal():
        while not ctl.canary_running():
            time.sleep(0.01)
        ctl.pods[0].crash()
        t0 = time.time()
        healed["n"] = ctl.monitor_once()       # must not wait for the canary to finish
        healed["secs"] = time.time() - t0
    t = threading.Thread(target=crash_and_heal)
    t.start()
    r = ctl.deploy("v2", canary=Canary(**{**FAST, "step_seconds": 1}))
    t.join()
    assert r["status"] == "deployed"
    assert healed["n"] == 1 and healed["secs"] < 0.8


def test_first_deploy_skips_canary(store):
    c = Controller(fake_pod_factory, store, replicas=1, base_port=9650,
                   readiness_timeout=0.4, readiness_interval=0.02, stats=TrafficStats())
    r = c.deploy("v1", canary=Canary(**FAST))
    assert r["status"] == "deployed" and "canary" not in r
    msgs = [e["message"] for e in store.recent_events(10)]
    assert any("canary skipped" in m for m in msgs)


def test_spec_canary_section():
    spec = parse_spec("command: x\ncanary: {steps: [5, 20, 60], step_seconds: 45}\n")
    assert spec.canary.steps == [5, 20, 60] and spec.canary.min_requests == 20
    assert parse_spec("command: x\n").canary is None
    for bad in ("[50, 10]", "[0]", "[100]", "[]"):
        with pytest.raises(SpecError, match="canary.steps"):
            parse_spec(f"command: x\ncanary: {{steps: {bad}}}\n")
    with pytest.raises(SpecError, match="canary.max_error_rate"):
        parse_spec("command: x\ncanary: {max_error_rate: 2}\n")


# ── Latency gate ──────────────────────────────────────────────────────────────

def test_slow_canary_is_rolled_back_on_p95_latency(ctl, store):
    # No errors at all: only the latency gate can catch this build.
    v1 = ctl.pods
    with Feeder(ctl, canary_seconds=0.3, stable_seconds=0.004):
        r = ctl.deploy("v2", canary=Canary(**{**FAST, "step_seconds": 5}))
    assert r["status"] == "rolled_back", r["note"]
    assert "p95 latency" in r["note"] and "above the limit" in r["note"]
    lat = r["canary"]["latency"]
    assert lat["stable_p95_ms"] < 5 and 250 < lat["canary_p95_ms"] <= 500
    assert lat["limit_ms"] == pytest.approx(lat["stable_p95_ms"] + 25, abs=0.2)
    assert r["canary"]["canary"][1] == 0                          # zero errors
    assert ctl.current_version == "v1" and ctl.pods is v1
    msgs = [e["message"] for e in store.recent_events(40)]
    assert any(m.startswith("canary latency: p95 ") for m in msgs)


def test_small_slowdown_within_slack_passes(ctl):
    # 4 ms -> 20 ms is 5x slower but only 16 ms more: under the 25 ms slack.
    with Feeder(ctl, canary_seconds=0.02, stable_seconds=0.004):
        r = ctl.deploy("v2", canary=Canary(**FAST))
    assert r["status"] == "deployed", r["note"]
    assert r["canary"]["latency"]["canary_p95_ms"] <= 25


def test_shared_slowdown_does_not_blame_the_canary(ctl):
    # The database is slow for everyone: both groups at about 300 ms -> passes.
    with Feeder(ctl, canary_seconds=0.3, stable_seconds=0.3):
        r = ctl.deploy("v2", canary=Canary(**FAST))
    assert r["status"] == "deployed", r["note"]


def test_absolute_ceiling_fails_even_when_stable_is_as_slow(ctl):
    plan = Canary(**{**FAST, "step_seconds": 5, "max_p95_ms": 200})
    with Feeder(ctl, canary_seconds=0.3, stable_seconds=0.3):
        r = ctl.deploy("v2", canary=plan)
    assert r["status"] == "rolled_back" and "above the limit 200 ms" in r["note"], r["note"]


def test_latency_gate_can_be_turned_off(ctl):
    plan = Canary(**{**FAST, "max_p95_increase": None})
    with Feeder(ctl, canary_seconds=0.3, stable_seconds=0.004):
        r = ctl.deploy("v2", canary=plan)
    assert r["status"] == "deployed" and r["canary"]["latency"]["limit_ms"] is None


def test_latency_needs_min_requests_before_it_judges(ctl):
    # One slow answer must not decide a release: under min_requests, no p95 at all.
    plan = Canary(**{**FAST, "min_requests": 10**6})
    with Feeder(ctl, canary_seconds=0.3, stable_seconds=0.004, per_tick=1):
        r = ctl.deploy("v2", canary=plan)
    assert r["status"] == "deployed"
    assert r["canary"]["latency"]["canary_p95_ms"] is None


def test_spec_latency_fields():
    c = parse_spec("command: x\ncanary: {steps: [10]}\n").canary
    assert c.max_p95_increase == 0.5 and c.latency_slack_ms == 25 and c.max_p95_ms is None
    assert "p95 at most +50% over stable" in c.describe()
    c = parse_spec("command: x\ncanary: {max_p95_increase: null, max_p95_ms: 800}\n").canary
    assert c.latency_limit_ms(10.0) == 800 and c.latency_limit_ms(None) == 800
    assert Canary(max_p95_increase=None).latency_limit_ms(10.0) is None
    assert Canary().latency_limit_ms(100.0) == 150.0            # +50% beats +25 ms
    assert Canary().latency_limit_ms(10.0) == 35.0              # slack beats +50%
    with pytest.raises(SpecError, match="canary.max_p95_ms"):
        parse_spec("command: x\ncanary: {max_p95_ms: 0}\n")


def test_retired_replicas_counters_are_dropped(ctl):
    old = [p.port for p in ctl.pods]
    for port in old:
        ctl.stats.record(port, False, 0.004)
    assert ctl.deploy("v2")["status"] == "deployed"            # old replicas retired
    assert not any(p in ctl.stats.snapshot() or p in ctl.stats.latency_snapshot() for p in old)

    seen = {}

    def record_then_abort():
        while not ctl.canary_running():
            time.sleep(0.01)
        seen["ports"] = [port for _, port in ctl.routes()[1]]
        for port in seen["ports"]:
            ctl.stats.record(port, False, 0.3)
        ctl.canary_command("abort")
    t = threading.Thread(target=record_then_abort)
    t.start()
    r = ctl.deploy("v3", canary=Canary(**{**FAST, "step_seconds": 30}))
    t.join()
    assert r["status"] == "rolled_back" and seen["ports"]
    assert not any(p in ctl.stats.latency_snapshot() for p in seen["ports"])
