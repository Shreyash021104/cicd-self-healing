"""Deploy from CI: upload a .tar.gz of the app folder (app/bundle.py, /api/deploy/bundle,
app/remote.py, the GitHub Action). The upload is untrusted input, so most tests here
are about what must be refused."""
import dataclasses
import io
import json
import os
import socket
import tarfile
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

import app.api as api
from app import bundle, remote
from app.__main__ import main as cli
from app.bundle import BundleError
from app.pod import fake_pod_factory

GOOD = '''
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
SPEC = ('name: myapp\ncommand: ["{python}", "app.py"]\nreplicas: 2\n'
        "health: {path: /health}\nsmoke: [{path: /}]\n")


def make_app(folder, mode="one"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "app.py").write_text(GOOD.format(mode=mode))
    (folder / "deploy.yaml").write_text(SPEC)
    return folder


def tar_of(entries) -> bytes:
    """Hand-made archives, including ones `pack` would never produce."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info, data in entries:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def file_entry(name, data=b"x"):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def link_entry(name, target, kind=tarfile.SYMTYPE):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    return info, None


# ── pack / unpack ───────────────────────────────────────────────────────────
def test_pack_round_trip_skips_excluded_names_and_is_reproducible(tmp_path):
    src = make_app(tmp_path / "src")
    (src / "pkg").mkdir()
    (src / "pkg" / "mod.py").write_text("X = 1\n")
    for junk in (".git", "__pycache__", "pkg/__pycache__"):
        (src / junk).mkdir(parents=True)
        (src / junk / "f").write_text("junk")
    (src / "debug.log").write_text("x")
    data = bundle.pack(src, bundle.DEFAULT_EXCLUDE + ["*.log"])
    time.sleep(1.1)                     # a later second must not change the bytes
    assert data == bundle.pack(src, bundle.DEFAULT_EXCLUDE + ["*.log"])   # same sha each time
    out = tmp_path / "out"
    out.mkdir()
    info = bundle.unpack(io.BytesIO(data), out, max_bytes=10_000_000)
    got = sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())
    assert got == ["app.py", "deploy.yaml", "pkg/mod.py"]
    assert info["files"] == 3 and info["bytes"] == sum((out / g).stat().st_size for g in got)


def test_relative_symlinks_inside_the_bundle_survive(tmp_path):
    src = make_app(tmp_path / "src")
    (src / "current.py").symlink_to("app.py")
    out = tmp_path / "out"
    out.mkdir()
    bundle.unpack(io.BytesIO(bundle.pack(src)), out, max_bytes=10_000_000)
    assert (out / "current.py").is_symlink() and (out / "current.py").read_text()


@pytest.mark.parametrize("entries", [
    [file_entry("../escape.txt")],
    [link_entry("ln", "/etc/passwd")],
    [link_entry("ln", "../../outside")],
    [link_entry("hard", "/etc/passwd", tarfile.LNKTYPE)],
], ids=["dotdot", "abs-symlink", "escaping-symlink", "abs-hardlink"])
def test_unsafe_entries_are_refused(tmp_path, entries):
    out = tmp_path / "deep" / "out"
    out.mkdir(parents=True)
    with pytest.raises(BundleError, match="unsafe"):
        bundle.unpack(io.BytesIO(tar_of(entries)), out, max_bytes=10_000_000)
    assert not (tmp_path / "deep" / "escape.txt").exists()


def test_tar_bombs_and_garbage_are_refused_before_writing(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    big = tar_of([file_entry("a", b"0" * 5000), file_entry("b", b"0" * 5000)])
    with pytest.raises(BundleError, match="more than"):
        bundle.unpack(io.BytesIO(big), out, max_bytes=6000)
    many = tar_of([file_entry(f"f{i}") for i in range(5)])
    with pytest.raises(BundleError, match="more than 3 files"):
        bundle.unpack(io.BytesIO(many), out, max_bytes=10_000, max_files=3)
    assert list(out.iterdir()) == []                       # checked before writing anything
    with pytest.raises(BundleError, match="not a valid"):
        bundle.unpack(io.BytesIO(b"definitely not gzip"), out, max_bytes=10_000)
    with pytest.raises(BundleError, match="empty"):
        bundle.unpack(io.BytesIO(tar_of([])), out, max_bytes=10_000)


def test_absolute_names_land_inside_the_destination(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    bundle.unpack(io.BytesIO(tar_of([file_entry("/etc/evil")])), out, max_bytes=100)
    assert (out / "etc" / "evil").read_bytes() == b"x"     # leading "/" stripped


# ── API (fake pods) ─────────────────────────────────────────────────────────
@pytest.fixture
def client_for(monkeypatch, store, tmp_path):
    base = api.cfg

    def make(**overrides):
        cfg = dataclasses.replace(base, traffic_probe_interval=0, readiness_timeout=0.2,
                                  readiness_interval=0.01, releases_dir=str(tmp_path / "rel"),
                                  **overrides)
        monkeypatch.setattr(api, "cfg", cfg)
        monkeypatch.setattr(api, "real_pod_factory", fake_pod_factory)
        monkeypatch.setattr(api, "spec_pod_factory", lambda spec: fake_pod_factory)
        return TestClient(api.app)
    return make


def upload(c, data, token="t", **params):
    return c.post("/api/deploy/bundle", params=params, content=data,
                  headers={"content-type": "application/gzip",
                           "authorization": f"Bearer {token}"})


def test_upload_deploys_the_uploaded_code_not_the_server_folder(client_for, tmp_path):
    server = make_app(tmp_path / "server", mode="server")
    ci = make_app(tmp_path / "ci", mode="from-ci")
    (ci / "extra.txt").write_text("new file")
    with client_for(deploy_spec=str(server / "deploy.yaml"), api_token="t") as c:
        r = upload(c, bundle.pack(ci), version="abc123")
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["status"] == "deployed" and res["version"] == "abc123"
        folder = next((tmp_path / "rel").iterdir())
        assert "from-ci" in (folder / "app.py").read_text() and (folder / "extra.txt").exists()
        assert "server" in (server / "app.py").read_text()       # server folder untouched
        detail = c.get(f"/api/deploys/{res['id']}").json()
        assert detail["deploy"]["version"] == "abc123" and "spec_json" not in detail["deploy"]
        msgs = [e["message"] for e in detail["events"]]
        assert msgs[0] == "code uploaded: 3 files, 1 KB, sha256 " + \
            bundle.sha256(bundle.pack(ci))[:12]
        assert msgs[-1] == "abc123 healthy — deploy succeeded"
        # an uploaded release is a normal release: listed, and rollback-able
        upload(c, bundle.pack(server), version="def456")
        rows = c.get("/api/releases").json()["releases"]
        assert [(x["version"], x["snapshot"]) for x in rows] == [("def456", True),
                                                                ("abc123", True)]
        assert c.post("/api/rollback", headers={"authorization": "Bearer t"}
                      ).json()["version"] == "abc123"
        assert c.get("/api/deploys/9999").status_code == 404


def test_upload_refusals(client_for, tmp_path):
    server = make_app(tmp_path / "server")
    with client_for(api_token="t") as c:                      # built-in sample, no spec
        r = upload(c, bundle.pack(server))
        assert r.status_code == 400 and "--spec" in r.json()["detail"]
    with client_for(deploy_spec=str(server / "deploy.yaml")) as c:   # no token configured
        r = upload(c, bundle.pack(server), token="")
        assert r.status_code == 403 and "DEPLOY_API_TOKEN" in r.json()["detail"]
    with client_for(deploy_spec=str(server / "deploy.yaml"), api_token="s3cret") as c:
        assert upload(c, bundle.pack(server)).status_code == 401
    spec = server / "deploy.yaml"
    with client_for(deploy_spec=str(spec), api_token="t") as c:
        assert upload(c, bundle.pack(server), version="bad version!").status_code == 422
        assert upload(c, b"").status_code == 400
        r = upload(c, b"not a tarball")
        assert r.status_code == 400 and "not a valid" in r.json()["detail"]
        r = upload(c, tar_of([file_entry("../x")]))
        assert r.status_code == 400 and "unsafe" in r.json()["detail"]
        assert c.get("/api/status").json()["status"]["version"] is None
        assert list((tmp_path / "rel").iterdir()) == []       # no half-made releases left
    spec.write_text(SPEC + "release: {max_mb: 0.01}\n")
    (server / "blob.bin").write_bytes(b"0" * 50_000)          # tiny compressed, big unpacked
    with client_for(deploy_spec=str(spec), api_token="t") as c:
        r = upload(c, bundle.pack(server))
        assert r.status_code == 400 and "max_mb" in r.json()["detail"]
        (server / "blob.bin").write_bytes(os.urandom(50_000))    # big even compressed
        r = upload(c, bundle.pack(server))
        assert r.status_code == 413 and "max_mb" in r.json()["detail"]
        assert list((tmp_path / "rel").iterdir()) == []
    spec.write_text(SPEC + "release: {snapshot: false}\n")
    with client_for(deploy_spec=str(spec), api_token="t") as c:
        r = upload(c, bundle.pack(server))
        assert r.status_code == 400 and "snapshot" in r.json()["detail"]


# ── client ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("url,token,bad", [
    ("http://127.0.0.1:8097", "t", False), ("http://localhost:8097", "t", False),
    ("https://deploy.example.com", "t", False), ("http://deploy.example.com", "", False),
    ("http://deploy.example.com", "t", True), ("http://10.0.0.5:8097", "t", True),
])
def test_token_is_never_sent_in_clear_over_the_network(url, token, bad):
    assert remote.insecure(url, token) is bad


def test_insecure_url_is_refused_before_packing(tmp_path, capsys):
    rc = remote.run("http://deploy.example.com", str(tmp_path / "missing"), token="t")
    assert rc == 2 and "https" in capsys.readouterr().err


def test_summary_markdown():
    md = remote.summary_markdown(
        {"status": "rolled_back", "version": "v|2", "id": 7, "strategy": "rolling",
         "note": "smoke test failed", "traffic": {"ok": 40, "failed": 0},
         "bundle": {"bytes": 2048, "sha256": "ab" * 32}},
        {"events": [{"ts": "2026-12-16T01:02:03Z", "message": "smoke test FAILED"}]},
        "https://deploy.example.com/")
    assert "### Deploy v\\|2: ROLLED BACK" in md and "previous version kept serving" in md
    assert "| Requests through the proxy during the deploy | 40 ok, 0 failed |" in md
    assert "01:02:03  smoke test FAILED" in md and "`abababababab`" in md


# ── end to end: real control plane over HTTP, real app processes ───────────
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live_server(monkeypatch, store, tmp_path):
    server_app = make_app(tmp_path / "server", mode="server")
    port = _free_port()
    cfg = dataclasses.replace(api.cfg, traffic_probe_interval=0, readiness_timeout=15,
                              readiness_interval=0.1, smoke_attempts=2, drain_seconds=0,
                              pod_base_port=10400, releases_dir=str(tmp_path / "rel"),
                              deploy_spec=str(server_app / "deploy.yaml"), api_token="tok")
    monkeypatch.setattr(api, "cfg", cfg)
    server = uvicorn.Server(uvicorn.Config(api.app, host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(10)


def _serving(url):
    return {httpx.get(f"http://127.0.0.1:{p}/", timeout=2).json()["mode"]
            for _, p in api.backends()}


def test_ci_upload_end_to_end(live_server, tmp_path, monkeypatch, capsys):
    out, summary = tmp_path / "gh_output", tmp_path / "gh_summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    good = make_app(tmp_path / "good", mode="good")
    bad = make_app(tmp_path / "bad", mode="broken")

    monkeypatch.setenv("DEPLOY_API_TOKEN", "wrong")
    assert remote.main(["--url", live_server, "--path", str(good)]) == 2
    assert "401" in capsys.readouterr().err

    monkeypatch.setenv("DEPLOY_API_TOKEN", "tok")
    assert remote.main(["--url", live_server, "--path", str(good), "--version", "sha1"]) == 0
    assert json.loads(capsys.readouterr().out.split("\n::")[0])["status"] == "deployed"
    assert _serving(live_server) == {"good"}

    # the broken build passes readiness, fails the smoke test, never takes traffic
    assert remote.main(["--url", live_server, "--path", str(bad), "--version", "sha2"]) == 1
    assert "::error title=Deploy rolled back::sha2 was rolled back" in capsys.readouterr().out
    assert _serving(live_server) == {"good"}

    outputs = out.read_text()
    assert "status=deployed\nversion=sha1\n" in outputs
    assert outputs.rstrip().splitlines()[-5:][0] == "status=rolled_back"
    md = summary.read_text()
    assert "### Deploy sha1: OK" in md and "### Deploy sha2: ROLLED BACK" in md
    assert "smoke test FAILED" in md and "code uploaded: 2 files" in md

    # the CLI wrapper does the same, with the token from DEPLOY_API_TOKEN (app.config)
    from app import config
    monkeypatch.setattr(config, "cfg", dataclasses.replace(config.cfg, api_token="tok"))
    assert cli(["deploy", "--bundle", str(good), "--url", live_server, "--version",
                "sha3", "--no-canary"]) == 0
    assert _serving(live_server) == {"good"}


def test_summary_shows_canary_p95():
    from app.remote import summary_markdown
    result = {"status": "rolled_back", "version": "slow1", "id": 7, "strategy": "canary",
              "note": "canary failed: p95 latency 395 ms ...",
              "canary": {"phase": "failed", "result": "p95 latency 395 ms ...",
                         "latency": {"canary_p95_ms": 395.0, "stable_p95_ms": 6.0,
                                     "limit_ms": 31.0}}}
    md = summary_markdown(result, None)
    assert "| Canary p95 latency | 395 ms vs stable 6 ms, limit 31 ms |" in md
    no_lat = {**result, "canary": {"phase": "passed", "result": "ok", "latency": None}}
    assert "p95" not in summary_markdown(no_lat, None).split("| Canary |")[1]
