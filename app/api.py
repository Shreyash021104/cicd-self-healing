"""Control-plane API + dashboard for the deployment controller. Deploy your app (or
the built-in sample), watch rolling updates, smoke tests, automatic rollback and
self-healing in real time. The traffic proxy runs next to it (see app/__main__.py)."""
from __future__ import annotations

import hmac
import ipaddress
import re
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, ValidationError

from .config import cfg
from .controller import Controller
from .db import open_store
from .pod import adopt, flaky_pod_factory, real_pod_factory, spec_pod_factory
from .proxy import TrafficStats
from .spec import Canary, SpecError, default_spec, load_spec

PAGE = (Path(__file__).parent / "page.html").read_text()
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_store = None
_ctl: Controller | None = None
_version_counter = {"n": 0}
_app = {"name": "sample-service"}
_monitor_stop = threading.Event()
_restore: dict = {"action": "pending"}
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


def default_canary() -> Canary:
    """The canary plan from CANARY_* settings, for deploys whose spec has none."""
    try:
        steps = [int(x) for x in cfg.canary_steps.split(",") if x.strip()]
        return Canary(steps=steps, step_seconds=cfg.canary_step_seconds,
                      max_error_rate=cfg.canary_max_error_rate,
                      min_requests=cfg.canary_min_requests)
    except (ValueError, ValidationError) as e:
        raise SpecError(f"invalid CANARY_* settings: {e}") from None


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
        _restore.update(_ctl.restore())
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
        path = load_spec(cfg.deploy_spec).smoke_probes()[0].path if cfg.deploy_spec else "/work"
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
    # None -> canary if deploy.yaml has a `canary:` section, else rolling.
    strategy: Literal["rolling", "canary"] | None = None


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


@app.post("/api/deploy", dependencies=[Depends(require_token)])
def deploy(body: DeployBody):
    if body.version is not None and not VERSION_RE.match(body.version):
        raise HTTPException(status_code=422,
                            detail="version may contain letters, digits, '.', '_' and '-' only")
    if _ctl.canary_running():
        raise HTTPException(status_code=409, detail="a canary release is in progress; promote "
                                                    "or abort it first")
    try:
        factory, replicas, _, spec_canary = _spec_factory()
        if body.strategy == "rolling":
            plan = None
        elif body.strategy == "canary":
            plan = spec_canary or default_canary()
        else:
            plan = spec_canary
    except SpecError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    if body.flaky and not cfg.deploy_spec:
        factory = flaky_pod_factory(3)
    _version_counter["n"] += 1
    version = body.version or f"v{_version_counter['n']}"
    # A "broken" build is READY (health ok) but its critical path 500s: exactly the
    # case that passes CI and readiness yet must be caught post-deploy and rolled back.
    before = _probe.snapshot() if _probe else None
    result = _ctl.deploy(version, broken_work=body.broken, factory=factory, replicas=replicas,
                         canary=plan)
    if _probe and before and _ctl.current_version:
        ok, failed = (a - b for a, b in zip(_probe.snapshot(), before))
        _store.event(result["id"], f"traffic through the proxy during this deploy: "
                                   f"{ok} ok, {failed} failed")
        result = {**result, "traffic": {"ok": ok, "failed": failed}}
    return jsonable_encoder(result)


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


@app.get("/api/status")
def status():
    return {"status": _ctl.status(),
            "app": _app["name"],
            "proxy": f"http://{cfg.proxy_host}:{cfg.proxy_port}",
            "auth": bool(cfg.api_token),
            "database": _store.backend,
            "restore": dict(_restore),
            "canary": dict(_ctl.canary_state) if _ctl.canary_state else None,
            "traffic": ({"ok": _probe.ok, "failed": _probe.failed,
                         "last_error": _probe.last_error} if _probe else None),
            "history": jsonable_encoder(_store.history(12)),
            "events": jsonable_encoder(_store.recent_events(30))}
