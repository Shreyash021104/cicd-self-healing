"""Control-plane API: auth, input validation and spec errors. Deploys use fake pods."""
import dataclasses
import time

import pytest
from fastapi.testclient import TestClient

import app.api as api
from app.pod import fake_pod_factory


@pytest.fixture
def client_for(monkeypatch, store):
    def make(**overrides):
        cfg = dataclasses.replace(api.cfg, traffic_probe_interval=0, readiness_timeout=0.2,
                                  readiness_interval=0.01, **overrides)
        monkeypatch.setattr(api, "cfg", cfg)
        monkeypatch.setattr(api, "real_pod_factory", fake_pod_factory)
        monkeypatch.setattr(api, "spec_pod_factory", lambda spec: fake_pod_factory)
        monkeypatch.setattr(api, "flaky_pod_factory", lambda every: fake_pod_factory)
        return TestClient(api.app)
    return make


def test_deploy_without_token_config_is_open(client_for):
    with client_for() as c:
        r = c.post("/api/deploy", json={"version": "abc123"})
        assert r.status_code == 200 and r.json()["version"] == "abc123"
        s = c.get("/api/status").json()
        assert s["status"]["version"] == "abc123" and s["app"] == "sample-service"
        assert len(s["status"]["backends"]) == s["status"]["desired"]


def test_token_is_required_when_configured(client_for):
    with client_for(api_token="s3cret") as c:
        assert c.post("/api/deploy", json={}).status_code == 401
        assert c.post("/api/crash").status_code == 401
        assert c.post("/api/deploy", json={}, headers={"authorization": "Bearer nope"}).status_code == 401
        ok = c.post("/api/deploy", json={}, headers={"authorization": "Bearer s3cret"})
        assert ok.status_code == 200
        assert c.get("/api/status").json()["auth"] is True      # reads stay open


@pytest.mark.parametrize("bad", ["", "../etc", "v1; rm -rf", "a" * 65, "-lead"])
def test_bad_version_labels_are_rejected(client_for, bad):
    with client_for() as c:
        assert c.post("/api/deploy", json={"version": bad}).status_code == 422


def test_spec_is_reread_and_errors_are_reported(client_for, tmp_path):
    spec = tmp_path / "deploy.yaml"
    spec.write_text("name: shop\ncommand: [x]\nreplicas: 2\n")
    with client_for(deploy_spec=str(spec)) as c:
        r = c.post("/api/deploy", json={})
        assert r.status_code == 200
        assert c.get("/api/status").json()["app"] == "shop"
        assert c.get("/api/status").json()["status"]["desired"] == 2

        spec.write_text("name: shop\nreplicas: 2\n")          # someone broke the file
        r = c.post("/api/deploy", json={})
        assert r.status_code == 400 and "command" in r.json()["detail"]
        assert c.get("/api/status").json()["status"]["replicas"] == 2   # old version untouched


def test_status_reports_database_and_restore(client_for):
    with client_for() as c:
        s = c.get("/api/status").json()
        assert s["database"] in ("sqlite", "postgres")
        deadline = time.time() + 3
        while s["restore"]["action"] == "pending" and time.time() < deadline:
            time.sleep(0.05)
            s = c.get("/api/status").json()
        assert s["restore"]["action"] == "none"          # empty history: nothing to bring back


def test_restart_brings_back_the_last_good_version(client_for):
    with client_for() as c:
        assert c.post("/api/deploy", json={"version": "keepme"}).json()["status"] == "deployed"
    with client_for() as c:                              # the control plane restarts
        deadline = time.time() + 3
        while time.time() < deadline:
            s = c.get("/api/status").json()
            if s["restore"]["action"] != "pending":
                break
            time.sleep(0.05)
        assert s["restore"]["action"] == "redeployed"
        assert s["status"]["version"] == "keepme"


def test_restore_can_be_disabled(client_for):
    with client_for() as c:
        c.post("/api/deploy", json={"version": "a1"})
    with client_for(restore_on_boot=False) as c:
        s = c.get("/api/status").json()
        assert s["restore"]["action"] == "disabled" and s["status"]["version"] is None


@pytest.mark.parametrize("host,token,warns", [
    ("127.0.0.1", "", False), ("localhost", "", False), ("::1", "", False),
    ("0.0.0.0", "", True), ("192.168.1.5", "", True), ("0.0.0.0", "tok", False),
])
def test_exposure_warning(host, token, warns):
    assert bool(api.exposure_warning(host, token)) is warns


def _fast_canary(**extra):
    return {"canary_steps": "20,60", "canary_step_seconds": 0.2, **extra}


def test_canary_deploy_through_the_api(client_for):
    with client_for(**_fast_canary()) as c:
        c.post("/api/deploy", json={"version": "base"})
        r = c.post("/api/deploy", json={"version": "next", "strategy": "canary", "flaky": True})
        d = r.json()
        assert r.status_code == 200 and d["status"] == "deployed" and d["strategy"] == "canary"
        assert d["canary"]["steps"] == [20, 60] and d["canary"]["phase"] == "passed"
        s = c.get("/api/status").json()
        assert s["canary"]["version"] == "next" and s["canary"]["phase"] == "passed"
        assert s["status"]["canary_backends"] == []
        assert [h["strategy"] for h in s["history"][:2]] == ["canary", "rolling"]


def test_promote_or_abort_without_a_canary_is_409(client_for):
    with client_for() as c:
        assert c.post("/api/canary/promote").status_code == 409
        assert c.post("/api/canary/abort").status_code == 409
        assert c.post("/api/canary/explode").status_code == 422


def test_canary_actions_need_the_token(client_for):
    with client_for(api_token="s3cret") as c:
        assert c.post("/api/canary/abort").status_code == 401


def test_abort_a_running_canary_and_block_parallel_deploys(client_for):
    import threading
    with client_for(**_fast_canary(canary_step_seconds=30)) as c:
        c.post("/api/deploy", json={"version": "base"})
        out = {}
        t = threading.Thread(target=lambda: out.update(
            r=c.post("/api/deploy", json={"version": "slow", "strategy": "canary"})))
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            s = c.get("/api/status").json()
            if s["canary"] and s["canary"]["phase"] == "running":
                break
            time.sleep(0.02)
        assert s["canary"]["percent"] == 20 and s["status"]["canary_backends"]
        assert c.post("/api/deploy", json={}).status_code == 409      # one release at a time
        assert c.post("/api/canary/abort").json() == {"accepted": "abort"}
        t.join(timeout=10)
        d = out["r"].json()
        assert d["status"] == "rolled_back" and "aborted by operator" in d["note"]
        assert c.get("/api/status").json()["status"]["version"] == "base"


def test_spec_canary_is_the_default_and_rolling_overrides_it(client_for, tmp_path):
    spec = tmp_path / "deploy.yaml"
    spec.write_text("name: shop\ncommand: [x]\nreplicas: 1\n"
                    "canary: {steps: [50], step_seconds: 0.1}\n")
    with client_for(deploy_spec=str(spec)) as c:
        c.post("/api/deploy", json={"version": "a"})                  # first: nothing to compare
        assert c.post("/api/deploy", json={"version": "b"}).json()["strategy"] == "canary"
        r = c.post("/api/deploy", json={"version": "c", "strategy": "rolling"}).json()
        assert r["strategy"] == "rolling" and "canary" not in r


def test_bad_canary_settings_are_a_400(client_for):
    with client_for(canary_steps="80,20") as c:
        r = c.post("/api/deploy", json={"strategy": "canary"})
        assert r.status_code == 400 and "CANARY_" in r.json()["detail"]
