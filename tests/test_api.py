"""Control-plane API: auth, input validation and spec errors. Deploys use fake pods."""
import dataclasses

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
