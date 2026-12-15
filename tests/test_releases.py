"""Immutable releases and rollback: every deploy runs from its own copy of the app
folder, so self-healing, restore and rollback start exactly the code that was deployed."""
import dataclasses
import sqlite3
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import app.api as api
from app import releases
from app.controller import Controller
from app.db import open_store
from app.pod import adopt, fake_pod_factory, spec_pod_factory
from app.releases import ReleaseError
from app.spec import Release, SpecError, default_spec, load_spec, parse_spec

HELLO = '''
import json, os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
MODE = "{mode}"
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/health" or MODE != "broken"
        body = json.dumps({{"mode": MODE, "version": os.environ["VERSION"]}}).encode()
        self.send_response(200 if ok else 500)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass
ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
'''


def write_app(folder, mode):
    (folder / "app.py").write_text(HELLO.format(mode=mode))


@pytest.fixture
def app_dir(tmp_path):
    src = tmp_path / "myapp"
    src.mkdir()
    write_app(src, "one")
    (src / "deploy.yaml").write_text(
        'name: myapp\ncommand: ["{python}", "app.py"]\nreplicas: 2\n'
        "health: {path: /health}\nsmoke: [{path: /}]\n")
    return src


# ── snapshots ───────────────────────────────────────────────────────────────
def test_snapshot_copies_the_folder_and_pins_the_spec(app_dir, tmp_path):
    (app_dir / ".git").mkdir()
    (app_dir / ".git" / "HEAD").write_text("ref")
    (app_dir / "debug.log").write_text("x")
    spec = load_spec(app_dir / "deploy.yaml").model_copy(
        update={"release": Release(exclude=[".git", "*.log"])})
    rec = releases.snapshot(spec, "v1", tmp_path / "rel")
    copy = tmp_path / "rel" / rec["path"].rsplit("/", 1)[1]
    assert copy.is_dir() and (copy / "app.py").read_text() == (app_dir / "app.py").read_text()
    assert not (copy / ".git").exists() and not (copy / "debug.log").exists()
    assert rec["bytes"] > 0 and copy.name.endswith("-v1")
    pinned = releases.load({"spec_json": rec["spec_json"]})
    assert pinned.cwd == str(copy) and pinned.command == spec.command
    write_app(app_dir, "two")                      # the working folder moves on
    assert "one" in (copy / "app.py").read_text()  # the release does not


def test_releases_dir_inside_the_app_folder_is_not_copied_into_itself(app_dir):
    spec = load_spec(app_dir / "deploy.yaml")
    first = releases.snapshot(spec, "v1", app_dir / ".rel")
    second = releases.snapshot(spec, "v2", app_dir / ".rel")
    assert not (app_dir / ".rel" / second["path"].rsplit("/", 1)[1] / ".rel").exists()
    assert first["bytes"] == second["bytes"]


def test_too_big_folders_are_refused_and_leave_nothing_behind(app_dir, tmp_path):
    (app_dir / "blob.bin").write_bytes(b"0" * 300_000)
    spec = load_spec(app_dir / "deploy.yaml").model_copy(
        update={"release": Release(max_mb=0.1)})
    with pytest.raises(ReleaseError, match="max_mb"):
        releases.snapshot(spec, "v1", tmp_path / "rel")
    assert list((tmp_path / "rel").iterdir()) == []


def test_prune_only_deletes_release_folders_it_made(tmp_path):
    root = tmp_path / "rel"
    for name in ("1797324379667-v1", "1797324379668-v2", ".tmp-1797324379669-v3",
                 "my-important-stuff"):
        (root / name).mkdir(parents=True)
    gone = releases.prune(root, {str(root / "1797324379668-v2")})
    assert gone == [".tmp-1797324379669-v3", "1797324379667-v1"]
    assert sorted(p.name for p in root.iterdir()) == ["1797324379668-v2", "my-important-stuff"]


def test_release_spec_validation():
    assert parse_spec("command: [x]").release.snapshot is True
    assert default_spec().release.snapshot is False          # sample ships with the deployer
    assert parse_spec("command: [x]\nrelease: {keep: 2, exclude: [dist]}").release.keep == 2
    with pytest.raises(SpecError, match="exclude"):
        parse_spec("command: [x]\nrelease: {exclude: [a/b]}")
    with pytest.raises(SpecError, match="keep"):
        parse_spec("command: [x]\nrelease: {keep: 0}")


def test_an_old_sqlite_database_gains_the_release_columns(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE deployments (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                      "version TEXT NOT NULL, strategy TEXT NOT NULL DEFAULT 'rolling', "
                      "status TEXT NOT NULL DEFAULT 'deploying', note TEXT, "
                      "started_at TEXT NOT NULL DEFAULT 'x', finished_at TEXT);"
                      "INSERT INTO deployments (version, status) VALUES ('old', 'deployed');")
    con.close()
    s = open_store(f"sqlite:///{db}")
    s.migrate()
    s.migrate()                                    # idempotent
    old = s.releases()[0]
    assert old["version"] == "old" and old["spec_json"] is None
    assert not releases.available(old)             # cannot be started again exactly
    dep = s.start_deploy("new", "rolling")
    s.set_release(dep, {"spec_json": "{}", "path": None, "bytes": None})
    assert s.get_deploy(dep)["spec_json"] == "{}"
    assert "spec_json" not in s.history()[0]       # the dashboard poll stays small
    s.close()


def test_restore_starts_the_recorded_release(store):
    pinned_factory = lambda *a: fake_pod_factory(*a)          # noqa: E731
    first = Controller(fake_pod_factory, store, replicas=2, readiness_timeout=0.4,
                       readiness_interval=0.02)
    first.deploy("v1", release={"spec_json": "{}", "path": None, "bytes": None})
    second = Controller(fake_pod_factory, store, replicas=3, readiness_timeout=0.4,
                        readiness_interval=0.02)
    seen = {}
    r = second.restore(resolve=lambda row: seen.update(row=row) or
                       {"factory": pinned_factory, "replicas": 2})
    assert r["action"] == "redeployed" and seen["row"]["version"] == "v1"
    assert second.factory is pinned_factory and second.replicas == 2  # healing uses it too
    assert len(second.pods) == 2


# ── API (fake pods) ─────────────────────────────────────────────────────────
@pytest.fixture
def client_for(monkeypatch, store, tmp_path):
    def make(**overrides):
        cfg = dataclasses.replace(api.cfg, traffic_probe_interval=0, readiness_timeout=0.2,
                                  readiness_interval=0.01, releases_dir=str(tmp_path / "rel"),
                                  **overrides)
        monkeypatch.setattr(api, "cfg", cfg)
        monkeypatch.setattr(api, "real_pod_factory", fake_pod_factory)
        monkeypatch.setattr(api, "spec_pod_factory", lambda spec: fake_pod_factory)
        return TestClient(api.app)
    return make


def test_rollback_goes_back_to_the_previous_release(client_for):
    with client_for() as c:
        assert c.post("/api/rollback").status_code == 404           # nothing yet
        c.post("/api/deploy", json={"version": "a"})
        assert c.post("/api/rollback").status_code == 404           # nothing earlier
        c.post("/api/deploy", json={"version": "b"})
        c.post("/api/deploy", json={"version": "c", "broken": True})  # rolled back
        r = c.post("/api/rollback").json()
        assert r["status"] == "deployed" and r["version"] == "a" and r["strategy"] == "rollback"
        s = c.get("/api/status").json()
        assert s["status"]["version"] == "a"
        assert [(x["version"], x["current"]) for x in s["releases"]] == \
            [("a", True), ("b", False), ("a", False)]
        assert all(x["available"] and not x["snapshot"] for x in s["releases"])
        # and forward again, by version label
        assert c.post("/api/rollback", json={"version": "b"}).json()["version"] == "b"


def test_rollback_errors(client_for, store):
    with client_for() as c:
        c.post("/api/deploy", json={"version": "a"})
        bad = c.post("/api/deploy", json={"version": "z", "broken": True}).json()
        assert c.post("/api/rollback", json={"id": bad["id"]}).status_code == 404
        assert c.post("/api/rollback", json={"version": "nope"}).status_code == 404
        assert c.post("/api/rollback", json={"id": 0}).status_code == 422
        legacy = store.start_deploy("legacy", "rolling")              # before this feature
        store.finish_deploy(legacy, "deployed", "healthy")
        r = c.post("/api/rollback", json={"id": legacy})
        assert r.status_code == 409 and "before releases were recorded" in r.json()["detail"]


def test_rollback_needs_the_token(client_for):
    with client_for(api_token="s3cret") as c:
        assert c.post("/api/rollback").status_code == 401
        assert c.get("/api/releases").status_code == 200              # reads stay open


def test_spec_deploys_snapshot_and_prune_to_keep(client_for, app_dir, tmp_path):
    spec = app_dir / "deploy.yaml"
    spec.write_text(spec.read_text() + "release: {keep: 2}\n")
    rel = tmp_path / "rel"
    with client_for(deploy_spec=str(spec)) as c:
        for v in ("a", "b", "c"):
            assert c.post("/api/deploy", json={"version": v}).json()["status"] == "deployed"
        assert sorted(p.name.split("-", 1)[1] for p in rel.iterdir()) == ["b", "c"]
        rows = c.get("/api/releases").json()["releases"]
        assert [(x["version"], x["available"]) for x in rows] == \
            [("c", True), ("b", True), ("a", False)]
        r = c.post("/api/rollback", json={"version": "a"})
        assert r.status_code == 410 and "pruned" in r.json()["detail"]
        assert c.post("/api/rollback").json()["version"] == "b"      # reuses b's folder
        assert len(list(rel.iterdir())) == 2
        # a rolled-back deploy's copy is deleted, it can never be a rollback target
        c.post("/api/deploy", json={"version": "d", "broken": True})
        assert sorted(p.name.split("-", 1)[1] for p in rel.iterdir()) == ["b", "c"]


def test_a_failed_snapshot_is_a_400_and_changes_nothing(client_for, app_dir):
    spec = app_dir / "deploy.yaml"
    (app_dir / "blob.bin").write_bytes(b"0" * 300_000)
    spec.write_text(spec.read_text() + "release: {max_mb: 0.1}\n")
    with client_for(deploy_spec=str(spec)) as c:
        r = c.post("/api/deploy", json={"version": "a"})
        assert r.status_code == 400 and "max_mb" in r.json()["detail"]
        assert c.get("/api/status").json()["status"]["version"] is None


# ── real processes: the bug this feature fixes ──────────────────────────────
def _get(port):
    r = httpx.get(f"http://127.0.0.1:{port}/", timeout=2)
    return r.status_code, r.json()["mode"]


def _real(store, base_port):
    return Controller(fake_pod_factory, store, replicas=2, base_port=base_port,
                      readiness_timeout=15, readiness_interval=0.1, smoke_attempts=2)


def _deploy(ctl, spec, version, root):
    rec = releases.snapshot(spec, version, root)
    pinned = releases.load({"spec_json": rec["spec_json"]})
    return ctl.deploy(version, factory=spec_pod_factory(pinned), replicas=2, release=rec)


def test_self_healing_after_a_rolled_back_deploy_runs_the_good_code(store, app_dir, tmp_path):
    """Regression: replicas ran straight from the app folder. After `git pull` of a
    broken build that was rolled back, a crashed v1 replica was restarted from the
    folder, i.e. with the broken code, still labeled v1: half of requests got 500
    while the dashboard said "v1, 2/2 healthy"."""
    root = tmp_path / "rel"
    spec = load_spec(app_dir / "deploy.yaml")
    ctl = _real(store, 10100)
    try:
        assert _deploy(ctl, spec, "v1", root)["status"] == "deployed"
        write_app(app_dir, "broken")                       # git pull of a bad build
        assert _deploy(ctl, spec, "v2", root)["status"] == "rolled_back"
        ctl.pods[0].crash()
        assert ctl.monitor_once() == 1                     # self-healing restarts it
        assert [_get(p) for _, p in ctl.backends()] == [(200, "one"), (200, "one")]

        write_app(app_dir, "two")                          # a good v3
        assert _deploy(ctl, spec, "v3", root)["status"] == "deployed"
        assert {_get(p) for _, p in ctl.backends()} == {(200, "two")}

        # rollback to v1 starts v1's own copy, while the folder holds v3's code
        v1 = [r for r in store.releases() if r["version"] == "v1"][0]
        pinned = releases.load(v1)
        r = ctl.deploy("v1", factory=spec_pod_factory(pinned), replicas=2, strategy="rollback",
                       release={"spec_json": v1["spec_json"], "path": v1["release_path"]})
        assert r["status"] == "deployed"
        assert {_get(p) for _, p in ctl.backends()} == {(200, "one")}
    finally:
        ctl.stop_all()


def test_restore_after_a_reboot_runs_the_recorded_release(store, app_dir, tmp_path):
    root = tmp_path / "rel"
    spec = load_spec(app_dir / "deploy.yaml")
    first = _real(store, 10150)
    second = None
    try:
        assert _deploy(first, spec, "v1", root)["status"] == "deployed"
        for p in first.pods:
            p.crash()                                      # the machine rebooted
        write_app(app_dir, "broken")                       # and the folder changed meanwhile

        def resolve(row):
            pinned = releases.load(row)
            return {"factory": spec_pod_factory(pinned), "replicas": pinned.replicas,
                    "adopter": lambda rec: adopt(pinned, rec)}
        second = _real(store, 10150)
        r = second.restore(resolve=resolve)
        assert r["action"] == "redeployed"
        deadline = time.time() + 5
        while time.time() < deadline and len(second.backends()) < 2:
            time.sleep(0.05)
        assert [_get(p) for _, p in second.backends()] == [(200, "one"), (200, "one")]
    finally:
        first.stop_all()
        if second:
            second.stop_all()
