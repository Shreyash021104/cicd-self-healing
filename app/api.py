"""Control-plane API + dashboard for the deployment controller. Deploy your app (or
the built-in sample), watch rolling updates, smoke tests, automatic rollback and
self-healing in real time. The traffic proxy runs next to it (see app/__main__.py)."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import sys
import tempfile
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import releases, report
from .checks import describe, run_check
from .config import cfg
from .controller import Controller
from .db import open_store
from .pod import adopt, real_pod_factory, spec_pod_factory
from .proxy import LATENCY_BUCKETS, TrafficStats
from .releases import ReleaseError
from .spec import Canary, Spec, SpecError, default_spec, load_spec

PAGE = (Path(__file__).parent / "page.html").read_text()
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_store = None
_ctl: Controller | None = None
_version_counter = {"n": 0}
_app = {"name": "sample-service"}
_monitor_stop = threading.Event()
_restore: dict = {"action": "pending"}
# Serializes snapshot -> deploy -> prune, so pruning never deletes a release that a
# concurrent request just copied. The controller runs one deploy at a time anyway.
_release_lock = threading.Lock()
# Per-replica request/error counters, written by the traffic proxy, read by canaries.
stats = TrafficStats()


def _monitor_loop():
    while not _monitor_stop.is_set():
        try:
            if _ctl:
                _ctl.monitor_once()
        except Exception:  # noqa: BLE001
            pass
        _monitor_stop.wait(cfg.liveness_interval)


class TrafficProbe:
    """Sends a steady trickle of real requests THROUGH the traffic proxy and counts
    the answers, so the dashboard can show "requests during this deploy: N ok,
    0 failed" instead of asking you to trust the words "zero downtime"."""

    def __init__(self, url: str, interval: float):
        self.url = url
        self.interval = interval
        self.ok = 0
        self.failed = 0
        self.last_error = ""
        self._lock = threading.Lock()

    def snapshot(self) -> tuple[int, int]:
        with self._lock:
            return self.ok, self.failed

    def run(self, stop: threading.Event):
        import httpx
        with httpx.Client(timeout=2) as client:
            while not stop.wait(self.interval):
                if not backends():
                    continue                 # nothing deployed yet: not an outage
                # Act like a new visitor each time (no sticky canary cookie), so the
                # probe samples both versions in proportion during a canary.
                client.cookies.clear()
                try:
                    good = client.get(self.url).status_code < 500
                    err = "" if good else "5xx from proxy"
                except httpx.HTTPError as e:
                    good, err = False, e.__class__.__name__
                with self._lock:
                    if good:
                        self.ok += 1
                    else:
                        self.failed += 1
                        self.last_error = err


_probe: TrafficProbe | None = None


def _spec_factory():
    """Read the spec fresh, so edits to deploy.yaml roll out with the next deploy.
    Returns (pod factory, replicas or None, app name, spec canary plan or None)."""
    if not cfg.deploy_spec:
        return real_pod_factory, None, "sample-service", None
    spec = load_spec(cfg.deploy_spec)
    _app["name"] = spec.name
    return spec_pod_factory(spec), spec.replicas, spec.name, spec.canary


SLOW_DEMO_MS = 300   # the "slow build" demo: /work answers 300 ms late, no errors


def _current_spec(flaky: bool = False, slow: bool = False,
                  wrong: bool = False) -> tuple[Spec, Canary | None]:
    """The spec the next deploy uses, read fresh, plus its canary plan (or None)."""
    if not cfg.deploy_spec:
        spec = default_spec(cfg.replicas)
        if wrong:   # demo: /work answers 200 with the wrong result
            spec = spec.model_copy(update={"env": {**spec.env, "WRONG_WORK": "1"}})
        if flaky:   # demo: the sample service fails 1 in 3 requests
            spec = spec.model_copy(update={"env": {**spec.env, "FLAKY_WORK": "3"}})
        if slow:    # demo: the sample service answers correctly but slowly
            spec = spec.model_copy(update={"env": {**spec.env,
                                                   "SLOW_WORK_MS": str(SLOW_DEMO_MS)}})
        _app["name"] = spec.name
        return spec, None
    spec = load_spec(cfg.deploy_spec)
    _app["name"] = spec.name
    return spec, spec.canary


def _release_of(row: dict) -> dict:
    return {"spec_json": row.get("spec_json"), "path": row.get("release_path"),
            "bytes": row.get("release_bytes")}


def _resolve_release(row: dict):
    """For restore after a restart: start the release this deployment recorded."""
    if not releases.available(row):
        return None
    spec = releases.load(row)
    return {"factory": spec_pod_factory(spec), "replicas": spec.replicas,
            "adopter": lambda record: adopt(spec, record), "release": _release_of(row)}


def _prune() -> list[str]:
    """Keep the newest ``release.keep`` successful releases on disk, delete the rest."""
    try:
        keep_n = _current_spec()[0].release.keep
    except SpecError:
        keep_n = 5
    keep: list[str] = []
    for row in _store.releases(500):
        path = row.get("release_path")
        if path and path not in keep:
            keep.append(path)
        if len(keep) >= keep_n:
            break
    gone = releases.prune(cfg.releases_dir, set(keep))
    if gone:
        _store.event(None, f"pruned {len(gone)} old release folder(s), keeping the newest "
                           f"{keep_n}", kind="release")
    return gone


def _run_deploy(version: str, spec: Spec, release: dict, plan: Canary | None,
                strategy: str = "rolling", broken: bool = False) -> dict:
    factory = spec_pod_factory(releases.load(release) or spec)
    before = _probe.snapshot() if _probe else None
    result = _ctl.deploy(version, broken_work=broken, factory=factory, replicas=spec.replicas,
                         canary=plan, strategy=strategy, release=release)
    if _probe and before and _ctl.current_version:
        ok, failed = (a - b for a, b in zip(_probe.snapshot(), before))
        _store.event(result["id"], f"traffic through the proxy during this deploy: "
                                   f"{ok} ok, {failed} failed")
        result = {**result, "traffic": {"ok": ok, "failed": failed}}
    try:
        _prune()
    except OSError:
        pass                       # disk housekeeping must never fail a deploy
    return {k: v for k, v in result.items() if k != "spec_json"}


def default_canary() -> Canary:
    """The canary plan from CANARY_* settings, for deploys whose spec has none."""
    def opt(raw: str) -> float | None:
        raw = raw.strip().lower()
        return None if raw in ("", "none", "off", "null") else float(raw)
    try:
        steps = [int(x) for x in cfg.canary_steps.split(",") if x.strip()]
        return Canary(steps=steps, step_seconds=cfg.canary_step_seconds,
                      max_error_rate=cfg.canary_max_error_rate,
                      min_requests=cfg.canary_min_requests,
                      max_p95_increase=opt(cfg.canary_max_p95_increase),
                      latency_slack_ms=cfg.canary_latency_slack_ms,
                      max_p95_ms=opt(cfg.canary_max_p95_ms))
    except (ValueError, ValidationError) as e:
        raise SpecError(f"invalid CANARY_* settings: {e}") from None


def _probe_path(spec: Spec) -> str:
    """The dashboard's traffic trickle only sends GETs: use the first GET smoke check
    without a body or headers, else the health path (never replays a POST check)."""
    for p in spec.smoke_probes():
        if p.method == "GET" and not p.headers:
            return p.path
    return spec.health.path


def _check_rows(spec: Spec) -> list[dict]:
    return [{"check": p.label(), "method": p.method, "path": p.path, "expects": describe(p)}
            for p in spec.smoke_probes()]


def backends() -> list[tuple[str, int]]:
    return _ctl.backends() if _ctl else []


def routes():
    """What the traffic proxy routes to: (stable, canary, canary percent)."""
    return _ctl.routes() if _ctl else ([], [], 0)


def _adopter():
    """Re-attach to replicas of the current spec that survived a restart."""
    try:
        spec = load_spec(cfg.deploy_spec) if cfg.deploy_spec else default_spec()
    except SpecError:
        return None
    return lambda record: adopt(spec, record)


def _restore_in_background():
    try:
        _restore.update(_ctl.restore(resolve=_resolve_release))
    except Exception as e:  # noqa: BLE001
        _restore.update({"action": "failed", "note": str(e)})


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def exposure_warning(host: str, token: str) -> str:
    if token or _is_loopback(host):
        return ""
    return (f"WARNING: the control API listens on {host} without DEPLOY_API_TOKEN. Anyone who "
            "can reach it can deploy and crash replicas. Publish it on 127.0.0.1 only "
            "(compose.yaml does) or set DEPLOY_API_TOKEN.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _store, _ctl
    if cfg.deploy_spec:
        load_spec(cfg.deploy_spec)   # fail fast at startup on a broken spec
    warning = exposure_warning(cfg.api_host, cfg.api_token)
    if warning:
        print(warning, file=sys.stderr)
    _store = open_store(cfg.database_url)
    _store.migrate()
    last = _store.history(1)
    _version_counter["n"] = last[0]["id"] if last else 0   # keep v1, v2, ... unique
    factory, replicas, _, _ = _spec_factory()
    _monitor_stop.clear()
    _ctl = Controller(factory, _store, replicas=replicas or cfg.replicas,
                      base_port=cfg.pod_base_port, readiness_timeout=cfg.readiness_timeout,
                      readiness_interval=cfg.readiness_interval,
                      smoke_attempts=cfg.smoke_attempts, drain_seconds=cfg.drain_seconds,
                      adopter=_adopter(), stats=stats)
    _restore.clear()
    if cfg.restore_on_boot:
        _restore["action"] = "pending"
        threading.Thread(target=_restore_in_background, daemon=True).start()
    else:
        _restore["action"] = "disabled"
    t = threading.Thread(target=_monitor_loop, daemon=True)
    t.start()
    global _probe
    if cfg.traffic_probe_interval > 0:
        path = _probe_path(load_spec(cfg.deploy_spec)) if cfg.deploy_spec else "/work"
        _probe = TrafficProbe(f"http://{cfg.proxy_host}:{cfg.proxy_port}{path}",
                              cfg.traffic_probe_interval)
        threading.Thread(target=_probe.run, args=(_monitor_stop,), daemon=True).start()
    yield
    _monitor_stop.set()
    _ctl.stop_all()
    _store.close()


app = FastAPI(title="cicd-self-healing", lifespan=lifespan)


def require_token(authorization: str | None = Header(default=None)):
    """Mutating endpoints need the bearer token when DEPLOY_API_TOKEN is set."""
    if not cfg.api_token:
        return
    given = (authorization or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(given.encode(), cfg.api_token.encode()):
        raise HTTPException(status_code=401, detail="missing or wrong API token")


class DeployBody(BaseModel):
    # A label for this release (git sha, tag...). Omitted -> v1, v2, ...
    version: str | None = Field(default=None, max_length=64)
    # Demo only: a build that passes CI but breaks the critical path at runtime.
    broken: bool = False
    # Demo only (sample service): 1 in 3 requests fail. Passes the smoke test.
    flaky: bool = False
    # Demo only (sample service): /work answers 300 ms late, never fails. Passes the
    # smoke test; only the canary's latency gate catches it.
    slow: bool = False
    # Demo only (sample service): /work answers 200 fast but with the wrong result.
    # A status-only check passes it; the sample's expect_json smoke check catches it.
    wrong: bool = False
    # None -> canary if deploy.yaml has a `canary:` section, else rolling.
    strategy: Literal["rolling", "canary"] | None = None


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


def _check_version(version: str | None):
    if version is not None and not VERSION_RE.match(version):
        raise HTTPException(status_code=422,
                            detail="version may contain letters, digits, '.', '_' and '-' only")


def _start(version: str | None, strategy: str | None, make_release, *, flaky: bool = False,
           slow: bool = False, broken: bool = False, wrong: bool = False) -> dict:
    """Shared by folder and bundle deploys: pick the plan, make the release, roll out.
    ``make_release(spec, version)`` returns the release record (or raises ReleaseError)."""
    if _ctl.canary_running():
        raise HTTPException(status_code=409, detail="a canary release is in progress; promote "
                                                    "or abort it first")
    with _release_lock:
        try:
            spec, spec_canary = _current_spec(flaky=flaky, slow=slow, wrong=wrong)
            if strategy == "rolling":
                plan = None
            elif strategy == "canary":
                plan = spec_canary or default_canary()
            else:
                plan = spec_canary
        except SpecError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        _version_counter["n"] += 1
        version = version or f"v{_version_counter['n']}"
        try:
            release = make_release(spec, version)
        except ReleaseError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        return jsonable_encoder(_run_deploy(version, spec, release, plan, broken=broken))


@app.post("/api/deploy", dependencies=[Depends(require_token)])
def deploy(body: DeployBody):
    _check_version(body.version)

    def make_release(spec: Spec, version: str) -> dict:
        # Copy the app folder now: this release keeps running this exact code, even if
        # the folder changes later (git pull of a bad build, a half-finished edit).
        return (releases.snapshot(spec, version, cfg.releases_dir)
                if spec.release.snapshot else releases.unpinned(spec))

    # A "broken" build is READY (health ok) but its critical path 500s: exactly the
    # case that passes CI and readiness yet must be caught post-deploy and rolled back.
    return _start(body.version, body.strategy, make_release, flaky=body.flaky,
                  slow=body.slow, broken=body.broken, wrong=body.wrong)


@app.post("/api/deploy/bundle", dependencies=[Depends(require_token)])
async def deploy_bundle(request: Request, version: str | None = None,
                        strategy: Literal["rolling", "canary"] | None = None):
    """Deploy code uploaded as a .tar.gz of the app folder (``python -m app deploy
    --bundle DIR`` or the GitHub Action packs it). The command, env and probes come from
    the deploy.yaml on this server; only the code comes from the upload."""
    _check_version(version)
    if not cfg.api_token:
        # An upload is code that will run on this machine, so it is never open, not even
        # on localhost: other local users or a browser page could reach the port.
        raise HTTPException(status_code=403, detail=(
            "uploads run code on this server, so they need DEPLOY_API_TOKEN to be set on "
            "the deployer (and the same token in the client)"))
    if not cfg.deploy_spec:
        raise HTTPException(status_code=400, detail=(
            "uploads need your own app: start the control plane with --spec deploy.yaml "
            "(DEPLOY_SPEC); the built-in sample ships with the deployer"))
    try:
        spec = _current_spec()[0]
    except SpecError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    if not spec.release.snapshot:
        raise HTTPException(status_code=400, detail=(
            "uploads are unpacked into a release folder, so they need release.snapshot: true "
            "in deploy.yaml"))
    limit = int(spec.release.max_mb * 1024 * 1024)
    if int(request.headers.get("content-length") or 0) > limit:
        raise HTTPException(status_code=413, detail=f"bundle is over release.max_mb="
                                                    f"{spec.release.max_mb:g} MB")
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as upload:
        size = 0
        digest = hashlib.sha256()
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise HTTPException(status_code=413, detail=f"bundle is over release.max_mb="
                                                            f"{spec.release.max_mb:g} MB")
            digest.update(chunk)
            upload.write(chunk)
        if not size:
            raise HTTPException(status_code=400, detail="empty upload: send the .tar.gz as the "
                                                        "request body")

        def make_release(spec: Spec, version: str) -> dict:
            upload.seek(0)
            return releases.from_bundle(spec, version, cfg.releases_dir, upload,
                                        digest.hexdigest())

        return await run_in_threadpool(_start, version, strategy, make_release)


@app.get("/api/deploys/{deploy_id}")
def deploy_detail(deploy_id: int):
    """The deploy report: the deploy, its events oldest first (what the GitHub Action's
    summary shows), a timeline with seconds since start, and what changed in config and
    code since the release it replaced. Secret-looking config values are never shown."""
    row = _store.get_deploy(deploy_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"no deploy #{deploy_id}")
    events = _store.events_for(deploy_id)
    previous = _store.previous_release(deploy_id)
    return jsonable_encoder(report.build(row, events, previous))


class RollbackBody(BaseModel):
    # Which release to go back to: a deployment id, or the newest successful deploy of
    # a version label. Neither -> the newest successful release before the current one.
    id: int | None = Field(default=None, ge=1)
    version: str | None = Field(default=None, max_length=64)


def _rollback_target(body: RollbackBody) -> dict:
    if body.id is not None:
        row = _store.get_deploy(body.id)
        if not row or row["status"] != "deployed":
            raise HTTPException(status_code=404, detail=f"deploy #{body.id} is not a successful "
                                                        "release")
    else:
        rows = _store.releases(500)
        if body.version is not None:
            row = next((r for r in rows if r["version"] == body.version), None)
            if not row:
                raise HTTPException(status_code=404, detail=f"no successful release of "
                                                            f"{body.version!r}")
        else:
            row = next((r for r in rows if r["version"] != _ctl.current_version), None)
            if not row:
                raise HTTPException(status_code=404, detail="no earlier successful release to "
                                                            "roll back to")
    if not row.get("spec_json"):
        raise HTTPException(status_code=409, detail=(
            f"deploy #{row['id']} ({row['version']}) ran before releases were recorded, so it "
            "cannot be started again exactly; deploy that code with `deploy` instead"))
    if not releases.available(row):
        raise HTTPException(status_code=410, detail=(
            f"the files of deploy #{row['id']} ({row['version']}) were pruned; only the "
            "newest release.keep releases are kept on disk"))
    return row


@app.post("/api/rollback", dependencies=[Depends(require_token)])
def rollback(body: RollbackBody | None = None):
    """Start an earlier successful release again, from its own code snapshot and spec,
    with the usual readiness -> smoke -> switch safety (rolls back if it fails)."""
    body = body or RollbackBody()
    if _ctl.canary_running():
        raise HTTPException(status_code=409, detail="a canary release is in progress; abort it "
                                                    "instead")
    with _release_lock:
        row = _rollback_target(body)
        spec = releases.load(row)
        _store.event(None, f"rollback requested: back to {row['version']} (the release of "
                           f"deploy #{row['id']})", kind="release")
        result = _run_deploy(row["version"], spec, _release_of(row), None, strategy="rollback")
        return jsonable_encoder({**result, "from_deploy": row["id"]})


def _release_rows(limit: int = 20) -> list[dict]:
    rows = _store.releases(limit)
    current = rows[0]["id"] if rows else None
    return [{"id": r["id"], "version": r["version"], "strategy": r["strategy"],
             "started_at": r["started_at"], "finished_at": r["finished_at"],
             "snapshot": bool(r.get("release_path")), "bytes": r.get("release_bytes"),
             "available": releases.available(r), "current": r["id"] == current}
            for r in rows]


@app.get("/api/releases")
def list_releases(limit: int = 20):
    """Successful releases, newest first, and whether each can be rolled back to."""
    return {"releases": jsonable_encoder(_release_rows(max(1, min(limit, 200))))}


@app.post("/api/crash", dependencies=[Depends(require_token)])
def crash():
    # Kill one replica to demonstrate the liveness monitor healing it.
    with _ctl.lock:
        for p in _ctl.pods:
            if p.alive():
                p.crash()
                return {"crashed": p.version}
    return {"crashed": None}


@app.post("/api/canary/{action}", dependencies=[Depends(require_token)])
def canary_action(action: Literal["promote", "abort"]):
    """Finish a running canary now: promote it to 100% or abort it back to 0%."""
    if not _ctl.canary_command(action):
        raise HTTPException(status_code=409, detail="no canary release is running")
    return {"accepted": action}


@app.post("/api/smoke", dependencies=[Depends(require_token)])
def smoke_now():
    """Run the live release's smoke checks against every serving replica now, with the
    same rules a deploy uses, and return one result per check per replica. Needs the
    token: checks may send POSTs that change data."""
    with _ctl.lock:
        pods = list(_ctl.pods)
    if not pods:
        raise HTTPException(status_code=409, detail="nothing is serving yet; deploy first")
    fallback = _current_spec()[0]
    results = []
    for i, pod in enumerate(pods, 1):
        spec = getattr(pod, "spec", None) or fallback
        for probe in spec.smoke_probes():
            r = run_check(probe, f"http://127.0.0.1:{pod.port}")
            results.append({"replica": i, "version": pod.version, **r.to_dict()})
    ok = all(r["ok"] for r in results)
    _store.event(None, f"smoke checks run by hand on {len(pods)} replica(s): "
                       + ("all passed" if ok else
                          f"{sum(not r['ok'] for r in results)} of {len(results)} failed"),
                 kind="smoke")
    return {"ok": ok, "results": results}


@app.get("/api/status")
def status():
    return {"status": _ctl.status(),
            "app": _app["name"],
            "proxy": f"http://{cfg.proxy_host}:{cfg.proxy_port}",
            "auth": bool(cfg.api_token),
            "database": _store.backend,
            "restore": dict(_restore),
            "canary": dict(_ctl.canary_state) if _ctl.canary_state else None,
            "smoke": {"checks": _check_rows(_status_spec()), "last": _ctl.last_smoke},
            "traffic": ({"ok": _probe.ok, "failed": _probe.failed,
                         "last_error": _probe.last_error} if _probe else None),
            "history": jsonable_encoder(_store.history(12)),
            "releases": jsonable_encoder(_release_rows(8)),
            "events": jsonable_encoder(_store.recent_events(30))}


def _status_spec() -> Spec:
    """The spec the live replicas run (falls back to the next deploy's spec)."""
    for pod in list(_ctl.pods):
        if getattr(pod, "spec", None) is not None:
            return pod.spec
    try:
        return _current_spec()[0]
    except SpecError:
        return default_spec()


def _label(v) -> str:
    # Prometheus text format: escape backslash, double quote and newline in label values.
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def metrics_text() -> str:
    """Prometheus text exposition of what the traffic proxy saw, per replica that is
    serving now (role stable or canary), plus deploy state. Counters belong to a
    replica's port, so they start at 0 for a new release, which rate() handles."""
    counts = stats.snapshot()
    lat = stats.latency_snapshot()
    stable, canary, percent = routes()
    st = _ctl.status() if _ctl else {"healthy": 0, "desired": 0, "version": None}
    out = [
        "# HELP deploy_proxy_requests_total Answers sent by the traffic proxy, per replica.",
        "# TYPE deploy_proxy_requests_total counter",
    ]
    series = [("stable", v, p) for v, p in stable] + [("canary", v, p) for v, p in canary]
    labels = {p: f'version="{_label(v)}",role="{role}",port="{p}"' for role, v, p in series}
    for _, _, p in series:
        out.append(f"deploy_proxy_requests_total{{{labels[p]}}} {counts.get(p, (0, 0))[0]}")
    out += ["# HELP deploy_proxy_errors_total 5xx answers and unreachable replicas, per replica.",
            "# TYPE deploy_proxy_errors_total counter"]
    for _, _, p in series:
        out.append(f"deploy_proxy_errors_total{{{labels[p]}}} {counts.get(p, (0, 0))[1]}")
    out += ["# HELP deploy_proxy_request_duration_seconds Time from forwarding a request to "
            "receiving the whole answer, per replica.",
            "# TYPE deploy_proxy_request_duration_seconds histogram"]
    empty = ((0,) * (len(LATENCY_BUCKETS) + 1), 0.0)
    for _, _, p in series:
        hist, total = lat.get(p, empty)
        cum = 0
        for bound, n in zip(LATENCY_BUCKETS, hist):
            cum += n
            out.append(f'deploy_proxy_request_duration_seconds_bucket{{{labels[p]},le="{bound}"}} '
                       f"{cum}")
        cum += hist[-1]
        out.append(f'deploy_proxy_request_duration_seconds_bucket{{{labels[p]},le="+Inf"}} {cum}')
        out.append(f"deploy_proxy_request_duration_seconds_sum{{{labels[p]}}} {total:.6f}")
        out.append(f"deploy_proxy_request_duration_seconds_count{{{labels[p]}}} {cum}")
    out += ["# HELP deploy_replicas_healthy Replicas of the live version answering health checks.",
            "# TYPE deploy_replicas_healthy gauge", f"deploy_replicas_healthy {st['healthy']}",
            "# HELP deploy_replicas_desired Replicas the live version should have.",
            "# TYPE deploy_replicas_desired gauge", f"deploy_replicas_desired {st['desired']}",
            "# HELP deploy_canary_percent Percent of users routed to a running canary.",
            "# TYPE deploy_canary_percent gauge", f"deploy_canary_percent {percent if canary else 0}",
            "# HELP deploy_live_version_info The version serving users (value is always 1).",
            "# TYPE deploy_live_version_info gauge"]
    if st.get("version"):
        out.append(f'deploy_live_version_info{{version="{_label(st["version"])}"}} 1')
    return "\n".join(out) + "\n"


@app.get("/metrics", response_class=PlainTextResponse)
def metrics():
    """Prometheus scrape endpoint. Served by the control API, not the traffic proxy, so
    your app's own /metrics path keeps working behind the proxy."""
    return PlainTextResponse(metrics_text(), media_type="text/plain; version=0.0.4")
