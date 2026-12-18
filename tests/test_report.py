"""Deploy report: what changed since the previous release, timeline, secrets hidden."""
import dataclasses
import json

import pytest
from fastapi.testclient import TestClient

import app.api as api
from app import report
from app.__main__ import main
from app.pod import fake_pod_factory
from app.spec import parse_spec

OLD = parse_spec("""
name: shop
command: ["{python}", "app.py"]
replicas: 2
env: {API_KEY: old-secret, MODE: a}
smoke:
  - path: /api/orders
    method: POST
    headers: {Authorization: "Bearer ${SMOKE_TOKEN}"}
    body: {item: sku-1}
""")


def _new(**update):
    return OLD.model_copy(update=update)


def test_spec_changes_show_plain_fields_and_hide_secret_values():
    new = _new(replicas=3, env={"API_KEY": "new-secret", "DEBUG": "1"}, cwd="/elsewhere")
    rows = report.spec_changes(OLD.model_dump_json(), new.model_dump_json())
    by = {r["field"]: r for r in rows}
    assert by["replicas"] == {"field": "replicas", "change": "changed", "from": "2", "to": "3"}
    assert by["env.API_KEY"] == {"field": "env.API_KEY", "change": "changed", "hidden": True}
    assert by["env.DEBUG"]["change"] == "added" and by["env.DEBUG"]["hidden"]
    assert by["env.MODE"]["change"] == "removed" and "from" not in by["env.MODE"]
    assert "cwd" not in by                      # differs on every release by design
    text = json.dumps(rows)
    assert "secret" not in text and "a" != by["env.MODE"].get("from")


def test_check_headers_and_bodies_are_hidden():
    smoke = [OLD.smoke[0].model_copy(update={"headers": {"Authorization": "Bearer x"},
                                             "body": {"item": "sku-2"}, "max_ms": 300})]
    rows = report.spec_changes(OLD.model_dump_json(), _new(smoke=smoke).model_dump_json())
    by = {r["field"]: r for r in rows}
    assert by["smoke.0.headers.Authorization"]["hidden"]
    assert by["smoke.0.body.item"]["hidden"]
    assert by["smoke.0.max_ms"] == {"field": "smoke.0.max_ms", "change": "changed",
                                    "from": "null", "to": "300.0"}
    assert "sku-2" not in json.dumps(rows) and "Bearer" not in json.dumps(rows)


def test_command_lists_compare_as_one_value():
    rows = report.spec_changes(OLD.model_dump_json(),
                               _new(command=["{python}", "server.py"]).model_dump_json())
    assert rows == [{"field": "command", "change": "changed",
                     "from": '["{python}", "app.py"]', "to": '["{python}", "server.py"]'}]


def test_file_changes_between_release_folders(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    (a / "lib").mkdir(parents=True)
    (b / "lib").mkdir(parents=True)
    (a / "app.py").write_text("print(1)")
    (b / "app.py").write_text("print(2)")          # same size, different bytes
    (a / "lib" / "same.py").write_text("x")
    (b / "lib" / "same.py").write_text("x")
    (a / "old.txt").write_text("bye")
    (b / "new.txt").write_text("hi")
    out = report.file_changes(str(a), str(b))
    assert out["changed"] == ["app.py"] and out["added"] == ["new.txt"]
    assert out["removed"] == ["old.txt"] and out["unchanged"] == 1
    assert report.file_changes(str(a), str(tmp_path / "gone"))["available"] is False
    assert report.file_changes(None, str(b))["available"] is False


def test_render_text_reads_like_a_report(tmp_path):
    row = {"id": 7, "version": "v7", "status": "rolled_back", "strategy": "canary",
           "note": "canary failed: error rate 33%", "started_at": "2026-12-18T00:00:00.000Z",
           "finished_at": "2026-12-18T00:00:12.500Z",
           "spec_json": _new(replicas=3).model_dump_json(), "release_path": None}
    prev = {"id": 6, "version": "v6", "spec_json": OLD.model_dump_json(), "release_path": None}
    events = [{"message": "rolling out v7", "ts": "2026-12-18T00:00:00.100Z"},
              {"message": "canary FAILED", "ts": "2026-12-18T00:00:12.400Z"}]
    rep = report.build(row, events, prev)
    assert rep["duration_s"] == 12.5 and rep["timeline"][1]["at_s"] == 12.4
    text = report.render_text(rep)
    assert "deploy #7  v7  rolled_back" in text and "changes since #6 (v6)" in text
    assert "config replicas: 2 -> 3" in text and "+ 12.40s  canary FAILED" in text


@pytest.fixture
def client(monkeypatch, tmp_path):
    spec = tmp_path / "app"
    spec.mkdir()
    (spec / "app.py").write_text("v1")
    (spec / "deploy.yaml").write_text("name: shop\ncommand: [x]\nreplicas: 2\n"
                                      "env: {TOKEN: s3cret-1}\n")
    cfg = dataclasses.replace(api.cfg, traffic_probe_interval=0, readiness_timeout=0.2,
                              readiness_interval=0.01, deploy_spec=str(spec / "deploy.yaml"),
                              releases_dir=str(tmp_path / "releases"))
    monkeypatch.setattr(api, "cfg", cfg)
    monkeypatch.setattr(api, "spec_pod_factory", lambda s: fake_pod_factory)
    with TestClient(api.app) as c:
        yield c, spec


def test_api_report_shows_code_and_config_changes_since_the_last_release(client, store):
    c, folder = client
    first = c.post("/api/deploy", json={"version": "v1"}).json()
    rep = c.get(f"/api/deploys/{first['id']}").json()
    assert rep["previous"] is None and rep["changes"] is None
    assert rep["deploy"]["version"] == "v1" and "spec_json" not in rep["deploy"]

    (folder / "app.py").write_text("v2 code")
    (folder / "extra.py").write_text("new")
    (folder / "deploy.yaml").write_text("name: shop\ncommand: [x]\nreplicas: 3\n"
                                        "env: {TOKEN: s3cret-2}\n")
    second = c.post("/api/deploy", json={"version": "v2"}).json()
    r = c.get(f"/api/deploys/{second['id']}")
    assert r.status_code == 200
    rep = r.json()
    assert rep["previous"] == {"id": first["id"], "version": "v1"}
    files = rep["changes"]["files"]
    assert files["changed"] == ["app.py", "deploy.yaml"] and files["added"] == ["extra.py"]
    fields = {x["field"]: x for x in rep["changes"]["spec"]}
    assert fields["replicas"]["to"] == "3" and fields["env.TOKEN"]["hidden"]
    assert "s3cret" not in r.text
    assert rep["events"] and rep["timeline"][0]["at_s"] is not None
    assert c.get("/api/deploys/99999").status_code == 404


def test_cli_report(client, monkeypatch, capsys):
    c, _ = client
    dep = c.post("/api/deploy", json={"version": "v1"}).json()

    class Resp:
        def __init__(self, r):
            self.status_code, self._r, self.text = r.status_code, r, r.text

        def json(self):
            return self._r.json()

    import httpx
    monkeypatch.setattr(httpx, "get", lambda url, timeout=0: Resp(c.get(url.split("8097")[-1]
                                                                        if "8097" in url else url)))
    assert main(["report", str(dep["id"]), "--url", "http://127.0.0.1:8097"]) == 0
    out = capsys.readouterr().out
    assert f"deploy #{dep['id']}  v1  deployed" in out and "first release" in out
    assert main(["report", "99999", "--url", "http://127.0.0.1:8097"]) == 2
