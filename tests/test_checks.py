"""Smoke checks that test what users do: methods, headers, bodies, JSON and text
expectations, time limits, and failure reasons that say what went wrong."""
import dataclasses
import json
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

import app.api as api
from app.__main__ import main
from app.checks import describe, evaluate, expand_headers, json_path, run_check
from app.controller import Controller
from app.pod import SpecPod, fake_pod_factory, spec_pod_factory
from app.spec import Probe, SpecError, default_spec, parse_spec


def probe(**kw) -> Probe:
    return Probe(path=kw.pop("path", "/x"), **kw)


# ── evaluate(): the rules, without a network ─────────────────────────────────

def test_status_mismatch_is_explained():
    assert evaluate(probe(), 500, b"", 3) == "expected HTTP 200, got 500"
    assert evaluate(probe(expect_status=201), 201, b"", 3) == ""


def test_json_fields_are_compared_exactly():
    p = probe(expect_json={"result": "ok", "items.0.qty": 2, "meta.live": True})
    good = json.dumps({"result": "ok", "items": [{"qty": 2}], "meta": {"live": True}}).encode()
    assert evaluate(p, 200, good, 3) == ""
    wrong = json.dumps({"result": "error", "items": [{"qty": 2}], "meta": {"live": True}})
    assert evaluate(p, 200, wrong.encode(), 3) == 'JSON result: expected "ok", got "error"'
    missing = json.dumps({"result": "ok", "items": [], "meta": {"live": True}})
    assert evaluate(p, 200, missing.encode(), 3) == "JSON items.0.qty: missing"
    assert "not JSON" in evaluate(p, 200, b"<html>oops</html>", 3)


def test_json_numbers_match_but_bools_do_not_pass_as_numbers():
    assert evaluate(probe(expect_json={"n": 3}), 200, b'{"n": 3.0}', 1) == ""
    assert evaluate(probe(expect_json={"n": 1}), 200, b'{"n": true}', 1) != ""
    assert evaluate(probe(expect_json={"ok": True}), 200, b'{"ok": 1}', 1) != ""


def test_text_and_time_limits():
    p = probe(expect_text="Welcome", max_ms=100)
    assert evaluate(p, 200, b"<h1>Welcome back</h1>", 20) == ""
    assert evaluate(p, 200, b"<h1>Maintenance</h1>", 20).startswith('body does not contain "Welcome"')
    assert evaluate(p, 200, b"Welcome", 250) == "answered in 250 ms, limit 100 ms"


def test_json_path_handles_lists_and_missing_steps():
    data = {"a": [{"b": 1}, {"b": 2}]}
    assert json_path(data, "a.1.b") == 2 and json_path(data, "a.-1.b") == 2
    missing = json_path({}, "x")
    assert json_path(data, "a.5.b") is missing and json_path({"a": 1}, "a.b") is missing


def test_headers_read_secrets_from_the_environment():
    assert expand_headers({"Authorization": "Bearer ${T}"}, {"T": "abc"}) == \
        {"Authorization": "Bearer abc"}
    with pytest.raises(KeyError):
        expand_headers({"Authorization": "Bearer ${NOPE}"}, {})


# ── spec validation ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad, word", [
    ("{path: /, method: HEAD, expect_text: x}", "HEAD"),
    ("{path: /, body: x}", "cannot send a body"),
    ("{path: /, expect_stauts: 200}", "expect_stauts"),         # typos are not ignored
    ("{path: /, method: FETCH}", "method"),
    ("{path: /, headers: {'bad name': x}}", "header name"),
    ("{path: /, expect_json: {}}", "expect_json"),
])
def test_bad_checks_are_rejected_with_the_field_named(bad, word):
    with pytest.raises(SpecError, match=word):
        parse_spec(f"command: [x]\nsmoke: [{bad}]")


def test_full_check_parses_and_describes_itself():
    s = parse_spec("command: [x]\nsmoke:\n  - {path: /api/orders, name: place an order, "
                   "method: post, body: {sku: t1}, expect_status: 201, "
                   "expect_json: {status: ok}, max_ms: 500}\n")
    p = s.smoke[0]
    assert p.method == "POST" and p.label() == "place an order" and p.body == {"sku": "t1"}
    assert describe(p) == 'HTTP 201, status = "ok", under 500 ms'


# ── run_check(): real requests through httpx ─────────────────────────────────

def test_run_check_sends_method_body_and_headers_and_hides_secrets():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(method=request.method, body=json.loads(request.content),
                    auth=request.headers.get("authorization"))
        return httpx.Response(201, json={"status": "rejected"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    p = probe(path="/api/orders", method="POST", body={"sku": "t1"}, expect_status=201,
              headers={"Authorization": "Bearer ${SMOKE_TOKEN}"}, expect_json={"status": "ok"})
    r = run_check(p, "http://app", env={"SMOKE_TOKEN": "tok-123"}, client=client)
    assert seen == {"method": "POST", "body": {"sku": "t1"}, "auth": "Bearer tok-123"}
    assert not r.ok and r.status == 201 and r.check == "POST /api/orders"
    assert r.reason.startswith('JSON status: expected "ok", got "rejected" (HTTP 201, ')
    assert "tok-123" not in json.dumps(r.to_dict())

    missing = run_check(p, "http://app", env={}, client=client)
    assert not missing.ok and "${SMOKE_TOKEN}" in missing.reason and missing.status is None


def test_run_check_reports_connection_failures():
    r = run_check(probe(path="/health"), "http://127.0.0.1:9")    # nothing listens on 9
    assert not r.ok and r.status is None and r.reason.startswith("cannot connect")


# ── controller: the reason reaches the event log and the deploy's note ───────

def test_failed_smoke_check_names_the_check_in_note_and_events(controller, store):
    controller.deploy("v1")
    r = controller.deploy("v2", broken_work=True)
    assert r["status"] == "rolled_back"
    assert r["note"].startswith("smoke test failed: GET /work: expected HTTP 200, got 500")
    msgs = [e["message"] for e in store.events_for(r["id"])]
    assert any(m.startswith("smoke check FAILED on replica 1: GET /work") for m in msgs)
    assert controller.last_smoke["ok"] is False and controller.last_smoke["version"] == "v2"
    assert controller.last_smoke["attempts"] == 2


def test_passing_smoke_is_recorded(controller, store):
    r = controller.deploy("v1")
    assert controller.last_smoke["ok"] is True and controller.last_smoke["replicas"] == 3
    assert "smoke test passed on 3 replica(s)" in [e["message"] for e in store.events_for(r["id"])]


# ── real processes: the wrong-answer build ───────────────────────────────────

def test_wrong_answer_build_passes_status_only_but_json_check_rolls_it_back(store):
    """The sample service with WRONG_WORK=1 answers /work with HTTP 200 and
    {"result": "error"}. The old status-only smoke test would have shipped it."""
    wrong = default_spec(1).model_copy(update={"env": {"WRONG_WORK": "1"}})
    pod = SpecPod(wrong, "probe", 9791)
    try:
        deadline = time.time() + 15
        while not pod.ready() and time.time() < deadline:
            time.sleep(0.1)
        status_only = Probe(path="/work")
        assert run_check(status_only, "http://127.0.0.1:9791").ok          # old check: passes
        failures = pod.smoke_failures()                                     # new check: fails
        assert len(failures) == 1 and failures[0].startswith('do the work: JSON result: '
                                                             'expected "ok", got "error"')
    finally:
        pod.stop()

    ctl = Controller(spec_pod_factory(default_spec(1)), store, replicas=1, base_port=9792,
                     readiness_timeout=15, readiness_interval=0.1, smoke_attempts=2)
    try:
        assert ctl.deploy("v1")["status"] == "deployed"
        r = ctl.deploy("v2", factory=spec_pod_factory(wrong))
        assert r["status"] == "rolled_back"
        assert 'do the work: JSON result: expected "ok", got "error" (HTTP 200' in r["note"]
        assert ctl.current_version == "v1"
    finally:
        ctl.stop_all()


# ── CLI: python -m app smoke ─────────────────────────────────────────────────

@pytest.fixture
def sample_server():
    servers = []

    def start(port: int, **env):
        import os
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        import importlib

        import app.service as service
        importlib.reload(service)
        server = uvicorn.Server(uvicorn.Config(service.app, host="127.0.0.1", port=port,
                                               log_level="error"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        deadline = time.time() + 10
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        servers.append((server, t))
        return f"http://127.0.0.1:{port}"

    yield start
    for server, t in servers:
        server.should_exit = True
        t.join(timeout=5)
    import importlib

    import app.service as service
    importlib.reload(service)


def test_cli_smoke_passes_and_fails_with_reasons(sample_server, capsys, tmp_path):
    good = sample_server(9793)
    assert main(["smoke", "--url", good]) == 0
    out = capsys.readouterr().out
    assert "PASS  health" in out and "PASS  smoke" in out and "2 passed, 0 failed" in out

    bad = sample_server(9794, WRONG_WORK="1")
    assert main(["smoke", "--url", bad, "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    failed = [x for x in data["results"] if not x["ok"]]
    assert len(failed) == 1 and failed[0]["check"] == "do the work"
    assert 'JSON result: expected "ok", got "error"' in failed[0]["reason"]

    spec = tmp_path / "deploy.yaml"
    spec.write_text("command: [x]\nsmoke:\n  - {path: /version, expect_json: {version: v1}}\n"
                    "  - {path: /nope, expect_status: 404}\n")
    assert main(["smoke", str(spec), "--url", good]) == 0
    assert main(["smoke", "--url", "ftp://x"]) == 2
    spec.write_text("command: [x]\nsmoke: [{path: /, method: HEAD, expect_text: x}]\n")
    assert main(["smoke", str(spec), "--url", good]) == 2


# ── API: dashboard data and "run checks now" ─────────────────────────────────

@pytest.fixture
def client(monkeypatch, store):
    cfg = dataclasses.replace(api.cfg, traffic_probe_interval=0, readiness_timeout=0.2,
                              readiness_interval=0.01, api_token="s3cret")
    monkeypatch.setattr(api, "cfg", cfg)
    monkeypatch.setattr(api, "real_pod_factory", fake_pod_factory)
    monkeypatch.setattr(api, "spec_pod_factory", lambda spec: fake_pod_factory)
    with TestClient(api.app) as c:
        yield c


def test_status_lists_checks_and_last_result(client):
    auth = {"authorization": "Bearer s3cret"}
    s = client.get("/api/status").json()["smoke"]
    assert s["checks"] == [{"check": "do the work", "method": "GET", "path": "/work",
                            "expects": 'HTTP 200, result = "ok"'}]
    assert s["last"] is None
    assert client.post("/api/smoke", headers=auth).status_code == 409     # nothing serving
    client.post("/api/deploy", json={}, headers=auth)
    assert client.get("/api/status").json()["smoke"]["last"]["ok"] is True
    r = client.post("/api/deploy", json={"broken": True}, headers=auth).json()
    assert r["status"] == "rolled_back" and "GET /work" in r["note"]
    last = client.get("/api/status").json()["smoke"]["last"]
    assert last["ok"] is False and last["failures"][0].startswith("replica 1: GET /work")


def test_run_checks_now_needs_the_token(client):
    auth = {"authorization": "Bearer s3cret"}
    client.post("/api/deploy", json={}, headers=auth)
    assert client.post("/api/smoke").status_code == 401
    # Fake pods have no port to call, so every check reports it cannot connect; the
    # shape of the answer is what matters here (real calls are tested above).
    r = client.post("/api/smoke", headers=auth).json()
    assert len(r["results"]) == 3 and {x["replica"] for x in r["results"]} == {1, 2, 3}
    assert all({"check", "ok", "status", "ms", "reason", "version"} <= x.keys()
               for x in r["results"])


def test_traffic_probe_never_replays_post_checks():
    s = parse_spec("command: [x]\nhealth: {path: /up}\n"
                   "smoke: [{path: /api/orders, method: POST, body: {a: 1}}]")
    assert api._probe_path(s) == "/up"
    s = parse_spec("command: [x]\nsmoke: [{path: /api/orders, method: POST}, {path: /shop}]")
    assert api._probe_path(s) == "/shop"
