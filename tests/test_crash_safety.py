"""Crash-safe rollouts: a control plane that dies in the middle of a deploy or a canary
must not leave replicas of the unfinished version running forever.

Reproduced on 2026-12-18 before the fix: deploy v1, start a canary of v2, kill -9 the
deployer, start it again. It adopted v1 correctly, but the two v2 canary processes kept
running (about 19 MB each for examples/hello), on no route, invisible to the dashboard,
until someone found them with `ps`."""
import subprocess
import sys
import threading
import time

import pytest

from app.controller import Controller
from app.pod import FakePod, _pid_alive, adopt, fake_pod_factory, real_pod_factory, stop_leftover
from app.spec import Canary, default_spec


def make(store, factory=fake_pod_factory, base_port=9300, **kw):
    opts = dict(replicas=2, readiness_timeout=0.4, readiness_interval=0.02, smoke_attempts=1)
    opts.update(kw)
    return Controller(factory, store, base_port=base_port, **opts)


# ── bookkeeping (fake pods) ─────────────────────────────────────────────────
def test_started_rows_are_cleared_after_success_and_rollback(store):
    ctl = make(store)
    assert ctl.deploy("v1")["status"] == "deployed"
    assert store.started() == []
    assert ctl.deploy("v2", broken_work=True)["status"] == "rolled_back"
    assert ctl.deploy("v3", broken_health=True)["status"] == "rolled_back"
    assert store.started() == []
    assert ctl.deploy("v4")["status"] == "deployed"     # old replicas drained and untracked
    assert store.started() == []


def test_replicas_are_recorded_before_they_are_ready(store):
    seen = []

    def factory(version, port, broken_health=False, broken_work=False):
        pod = FakePod(version, port=port)
        seen.append(port)
        return pod

    ctl = make(store, factory=factory)
    orig = ctl._wait_ready

    def spy(pod):
        # While readiness is still being probed, the replica is already on record.
        assert pod.port in [r["port"] for r in store.started()]
        return orig(pod)
    ctl._wait_ready = spy
    assert ctl.deploy("v1")["status"] == "deployed"
    assert len(seen) == 2


def test_an_exception_mid_rollout_stops_the_replicas_it_started(store):
    started = []

    def factory(version, port, broken_health=False, broken_work=False):
        if len(started) == 1:
            raise RuntimeError("disk full")
        started.append(FakePod(version, port=port))
        return started[-1]

    ctl = make(store, factory=factory)
    with pytest.raises(RuntimeError):
        ctl.deploy("v1")
    assert started and not started[0].alive()           # no half-rolled-out leftovers
    assert store.started() == []


def test_canary_failure_clears_its_rows(store):
    ctl = make(store)
    ctl.deploy("v1")

    def dies(version, port, broken_health=False, broken_work=False):
        pod = FakePod(version, port=port)
        threading.Timer(0.1, pod.crash).start()
        return pod

    r = ctl.deploy("v2", factory=dies, canary=Canary(steps=[50], step_seconds=2))
    assert r["status"] == "rolled_back"
    assert store.started() == []


def test_restore_reports_leftovers_on_the_cut_off_deploy(store):
    ctl = make(store)
    ctl.deploy("v1")
    dep = store.start_deploy("v2", "canary")            # the deploy a crash cut off
    store.record_started(dep, "v2", 9991, 4242, ["python", "app.py"])
    store.record_started(dep, "v2", 9992, 4243, ["python", "app.py"])
    calls = []

    def reaper(rec, keep):
        calls.append(rec["port"])
        return "stopped" if rec["port"] == 9991 else "gone"

    survivors = {p.port: p for p in ctl.pods}
    second = make(store, adopter=lambda rec: survivors.get(rec["port"]), reaper=reaper)
    r = second.restore()
    assert r["action"] == "adopted" and r["cleaned"] == 1
    assert sorted(calls) == [9991, 9992]
    assert store.started() == []
    msgs = [e["message"] for e in store.events_for(dep)]
    assert any("stopped 1 leftover replica(s) (port 9991)" in m and "1 had already exited" in m
               for m in msgs), msgs
    assert store.get_deploy(dep)["status"] == "interrupted"


def test_serving_replicas_are_never_reaped(store):
    ctl = make(store)
    ctl.deploy("v1")
    live = store.live()
    # A crash right after the switch, before the row was cleared.
    store.record_started(None, "v1", live[0]["port"], 777, ["x"])
    store._run("UPDATE live_replicas SET pid=%s WHERE port=%s", (777, live[0]["port"]))
    calls = []
    second = make(store, adopter=lambda rec: None,
                  reaper=lambda rec, keep: calls.append(rec) or "stopped")
    second.stop_leftovers()
    assert calls == []
    assert store.started() == []


# ── stop_leftover safety (real processes) ──────────────────────────────────
def test_stop_leftover_refuses_processes_that_are_not_provably_ours():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                            env={"PORT": "9123"})
    try:
        argv = [sys.executable, "-c", "import time; time.sleep(30)"]
        rec = {"pid": proc.pid, "argv": argv, "port": 9123}
        assert stop_leftover({**rec, "argv": ["something", "else"]}) == "skipped"
        assert stop_leftover({**rec, "port": 9124}) == "skipped"        # different PORT
        assert stop_leftover(rec, keep_pids={proc.pid}) == "skipped"   # now serving
        assert stop_leftover({**rec, "pid": None}) == "skipped"
        assert proc.poll() is None
        assert stop_leftover(rec) == "stopped"
        proc.wait(timeout=5)
        assert stop_leftover(rec) == "gone"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


FIRST_DEPLOYER = """
import sys
from app.config import cfg
from app.controller import Controller
from app.db import open_store
from app.pod import real_pod_factory
from app.spec import Canary

store = open_store(cfg.database_url)
ctl = Controller(real_pod_factory, store, replicas=2, base_port=9400, readiness_timeout=15,
                 readiness_interval=0.1, smoke_attempts=1)
assert ctl.deploy("v1")["status"] == "deployed"
orig = ctl._run_canary
def announce(*a, **kw):
    print("CANARY", flush=True)
    return orig(*a, **kw)
ctl._run_canary = announce
ctl.deploy("v2", canary=Canary(steps=[50], step_seconds=120))
"""


def test_kill_mid_canary_then_restart_stops_the_canary_processes(store):
    """The exact repro: a real deployer process with real replicas, a canary in
    progress, kill -9, then a new control plane starts and restores."""
    spec = default_spec()
    first = subprocess.Popen([sys.executable, "-c", FIRST_DEPLOYER], stdout=subprocess.PIPE,
                             text=True)
    second = None
    leftovers: list[int] = []
    try:
        line = first.stdout.readline()
        assert line.strip() == "CANARY", line
        time.sleep(0.3)
        stable_pids = sorted(r["pid"] for r in store.live())
        leftovers = [r["pid"] for r in store.started()]
        assert len(stable_pids) == 2 and len(leftovers) == 2
        assert all(_pid_alive(p) for p in leftovers)

        first.kill()                                    # kill -9 the deployer
        first.wait(timeout=5)
        assert all(_pid_alive(p) for p in leftovers)    # its replicas outlive it

        second = make(store, base_port=9400, adopter=lambda rec: adopt(spec, rec),
                      factory=real_pod_factory, replicas=2, readiness_timeout=15,
                      readiness_interval=0.1)
        r = second.restore()
        assert r["action"] == "adopted" and r["cleaned"] == 2, r
        deadline = time.time() + 5
        while any(_pid_alive(p) for p in leftovers) and time.time() < deadline:
            time.sleep(0.05)
        assert not any(_pid_alive(p) for p in leftovers)                # canary gone
        assert sorted(p.pid for p in second.pods) == stable_pids        # users untouched
        cut = [h for h in store.history() if h["version"] == "v2"][0]
        assert cut["status"] == "interrupted"
        assert any("stopped 2 leftover replica(s)" in e["message"]
                   for e in store.events_for(cut["id"]))
    finally:
        if first.poll() is None:
            first.kill()
        if second:
            second.stop_all()
        for rec in store.live() + store.started():
            stop_leftover(rec)
        for pid in leftovers:
            stop_leftover({"pid": pid, "argv": [], "port": 0})
