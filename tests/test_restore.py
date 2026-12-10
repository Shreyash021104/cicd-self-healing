"""Restart safety: a control plane that restarts (crash, upgrade, reboot) brings back
what was serving, and leftover replicas can never answer for a new version."""
import os
import socket
import time

import httpx
import pytest

from app.controller import Controller
from app.db import open_store
from app.pod import FakePod, _pid_alive, adopt, fake_pod_factory, port_is_free, real_pod_factory
from app.spec import default_spec


def make(store, factory=fake_pod_factory, adopter=None, base_port=9600, replicas=3, **kw):
    opts = dict(readiness_timeout=0.4, readiness_interval=0.02, smoke_attempts=2)
    opts.update(kw)
    return Controller(factory, store, replicas=replicas, base_port=base_port, adopter=adopter,
                      **opts)


# ── store ──────────────────────────────────────────────────────────────────
def test_store_records_live_set_and_last_good_version(store):
    assert store.last_deployed() is None and store.live() == []
    ctl = make(store)
    ctl.deploy("v1")
    ctl.deploy("v2", broken_work=True)              # rolled back: not "last good"
    assert store.last_deployed()["version"] == "v1"
    live = store.live()
    assert [r["version"] for r in live] == ["v1"] * 3
    assert [r["port"] for r in live] == [p.port for p in ctl.pods]
    ctl.stop_all()
    assert store.live() == []                       # a clean stop records an empty set


def test_deploys_cut_off_by_a_restart_are_marked_interrupted(store):
    dep = store.start_deploy("v9", "rolling")
    assert store.mark_interrupted() == 1
    row = [h for h in store.history() if h["id"] == dep][0]
    assert row["status"] == "interrupted" and "restarted" in row["note"]
    assert store.mark_interrupted() == 0


@pytest.mark.parametrize("url", ["sqlite:relative.db", "mysql://x/y", ""])
def test_unsupported_database_urls_are_rejected(url):
    with pytest.raises(ValueError):
        open_store(url)


def test_sqlite_needs_no_setup(tmp_path):
    db = tmp_path / "nested" / "deploy.db"
    s = open_store(f"sqlite:///{db}")
    s.migrate()
    s.migrate()                                     # idempotent
    dep = s.start_deploy("v1", "rolling")
    assert s.finish_deploy(dep, "deployed", "healthy")["status"] == "deployed"
    s.close()
    assert db.exists()
    s2 = open_store(f"sqlite:///{db}")              # survives a restart of the process
    assert s2.last_deployed()["version"] == "v1"
    s2.close()


# ── restore() state machine (fake pods) ─────────────────────────────────────
def test_restore_with_no_history_does_nothing(store):
    assert make(store).restore() == {"action": "none"}


def test_restore_adopts_running_replicas_without_redeploying(store):
    first = make(store)
    first.deploy("v1")
    survivors = {p.port: p for p in first.pods}     # "first" is killed; its pods live on

    def adopter(rec):
        return survivors.get(rec["port"])

    second = make(store, adopter=adopter)
    deploys_before = len(store.history())
    r = second.restore()
    assert r == {"action": "adopted", "version": "v1", "replicas": 3}
    assert second.current_version == "v1"
    assert [p.port for p in second.pods] == sorted(survivors)
    assert second.backends() == [("v1", p) for p in sorted(survivors)]
    assert len(store.history()) == deploys_before   # no new rollout
    assert any("adopted 3" in e["message"] for e in store.recent_events())


def test_restore_redeploys_last_good_version_when_replicas_are_gone(store):
    first = make(store)
    first.deploy("v1")
    first.deploy("v2")
    first.deploy("v3", broken_health=True)          # failed: v2 is the last good one

    second = make(store, adopter=lambda rec: None)  # machine rebooted: nothing to adopt
    r = second.restore()
    assert r["action"] == "redeployed" and r["version"] == "v2"
    assert second.current_version == "v2" and len(second.pods) == 3
    assert store.history(1)[0]["strategy"] == "restore"


def test_partial_survivors_keep_serving_while_the_rest_is_redeployed(store):
    first = make(store)
    first.deploy("v1")
    keep = first.pods[0]

    second = make(store, adopter=lambda rec: keep if rec["port"] == keep.port else None)
    r = second.restore()
    assert r["action"] == "redeployed"
    assert len(second.pods) == 3 and keep not in second.pods
    assert not keep.alive()                         # retired after the switch


def test_failed_restore_keeps_survivors_serving(store):
    first = make(store)
    first.deploy("v1")
    keep = first.pods[0]

    def broken_factory(version, port, broken_health=False, broken_work=False):
        return FakePod(version, ready=False, port=port)

    second = make(store, factory=broken_factory,
                  adopter=lambda rec: keep if rec["port"] == keep.port else None)
    r = second.restore()
    assert r["action"] == "failed"
    assert second.pods == [keep] and keep.alive()
    assert second.backends() == [("v1", keep.port)]


# ── port safety ─────────────────────────────────────────────────────────────
def test_busy_ports_are_skipped():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        assert not port_is_free(busy)
        ctl = Controller(fake_pod_factory, None, base_port=busy - 1)
        got = ctl._alloc_port()
        assert got != busy and got > busy and port_is_free(got)


# ── real processes ──────────────────────────────────────────────────────────
def _work(port):
    return httpx.get(f"http://127.0.0.1:{port}/work", timeout=2).json()["version"]


def _real(store, base_port, adopter=None):
    return make(store, factory=real_pod_factory, adopter=adopter, base_port=base_port,
                replicas=2, readiness_timeout=15, readiness_interval=0.1)


def test_real_replicas_survive_a_control_plane_restart(store):
    spec = default_spec()
    first = _real(store, 9800)
    second = _real(store, 9800, adopter=lambda rec: adopt(spec, rec))
    try:
        assert first.deploy("v1")["status"] == "deployed"
        pids = sorted(p.pid for p in first.pods)
        # The control plane dies without stopping anything (kill -9). A new one starts.
        r = second.restore()
        assert r["action"] == "adopted"
        assert sorted(p.pid for p in second.pods) == pids     # same processes, no restart
        assert all(_work(port) == "v1" for _, port in second.backends())
        # Adopted replicas are fully managed: self-healing and upgrades work.
        second.pods[0].crash()
        assert second.monitor_once() == 1
        assert second.deploy("v2")["status"] == "deployed"
        assert all(_work(port) == "v2" for _, port in second.backends())
        assert not any(_pid_alive(pid) for pid in pids)   # old v1 processes retired
    finally:
        first.stop_all()
        second.stop_all()


def test_real_replicas_are_redeployed_after_a_reboot(store):
    spec = default_spec()
    first = _real(store, 9850)
    second = None
    try:
        assert first.deploy("v1")["status"] == "deployed"
        for p in first.pods:
            p.crash()                                # the machine rebooted
        second = _real(store, 9850, adopter=lambda rec: adopt(spec, rec))
        r = second.restore()
        assert r["action"] == "redeployed"
        assert all(_work(port) == "v1" for _, port in second.backends())
    finally:
        first.stop_all()
        if second:
            second.stop_all()


def test_leftover_replicas_cannot_answer_for_a_new_version(store):
    """Regression: a control plane killed with kill -9 left its replicas running on
    ports 9901+. The restarted control plane reused those ports, the new replicas
    failed to bind, and the leftovers passed the readiness probe for them, so a
    deploy reported "v2 deployed" while v1 code kept answering."""
    first = _real(store, 9900)
    second = _real(store, 9900)                     # no adopter: restore disabled
    try:
        assert first.deploy("v1")["status"] == "deployed"
        assert second.deploy("v2")["status"] == "deployed"
        ports = [port for _, port in second.backends()]
        assert not set(ports) & {p.port for p in first.pods}
        assert all(_work(port) == "v2" for port in ports)
    finally:
        first.stop_all()
        second.stop_all()


def test_adopt_refuses_processes_that_are_not_ours():
    spec = default_spec()
    me = {"version": "v1", "port": 1, "pid": os.getpid(), "argv": ["not", "my", "argv"]}
    assert adopt(spec, me) is None                  # pid exists but argv differs
    assert adopt(spec, {**me, "pid": None}) is None
    assert adopt(spec, {**me, "argv": []}) is None
    dead = {"version": "v1", "port": 1, "pid": 2 ** 22 + 7, "argv": ["x"]}
    assert adopt(spec, dead) is None


def test_adopt_refuses_a_matching_process_that_is_unhealthy(store):
    spec = default_spec()
    ctl = _real(store, 9950)
    try:
        assert ctl.deploy("v1")["status"] == "deployed"
        rec = store.live()[0]
        assert adopt(spec, rec) is not None
        assert adopt(spec, {**rec, "port": rec["port"] + 500}) is None   # wrong port
    finally:
        ctl.stop_all()
    time.sleep(0.1)
    assert adopt(spec, rec) is None                 # process gone
