"""A "pod" is one running instance of the app being deployed. The controller talks to
pods through a small interface so its rollout/rollback logic can be tested with
fast, deterministic FakePods and run for real with SpecPods (subprocesses).

  ready() - readiness probe (the spec's health path): may the pod take traffic?
  alive() - liveness probe: is the process still up and healthy?
  smoke() - critical-path checks (the spec's smoke paths): does the business path work?
  port    - where the traffic proxy sends requests for this pod
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Protocol

from .spec import Spec, default_spec


class Pod(Protocol):
    version: str
    port: int
    pid: int | None          # OS process id, recorded so a restarted control plane can adopt it
    argv: list[str]

    def ready(self) -> bool: ...
    def alive(self) -> bool: ...
    def smoke(self) -> bool: ...
    def stop(self) -> None: ...


class SpecPod:
    """A real process started from a deployment Spec."""

    def __init__(self, spec: Spec, version: str, port: int, extra_env: dict | None = None):
        self.spec = spec
        self.version = version
        self.port = port
        env = {**os.environ, **spec.env, **(extra_env or {}),
               "PORT": str(port), "VERSION": version}
        self.argv = spec.argv(port)
        # start_new_session: the replica gets its own session, so Ctrl+C on the control
        # plane's terminal does not kill it; the control plane stops it explicitly.
        self.proc = subprocess.Popen(self.argv, cwd=spec.cwd, env=env,
                                     stdin=subprocess.DEVNULL, start_new_session=True)

    @property
    def pid(self) -> int:
        return self.proc.pid

    def _status(self, path: str) -> int:
        import httpx
        try:
            return httpx.get(f"http://127.0.0.1:{self.port}{path}", timeout=1).status_code
        except Exception:  # noqa: BLE001
            return 0

    def ready(self) -> bool:
        if self.proc.poll() is not None:
            return False
        h = self.spec.health
        return self._status(h.path) == h.expect_status

    def alive(self) -> bool:
        return self.ready()

    def smoke(self) -> bool:
        return all(self._status(p.path) == p.expect_status for p in self.spec.smoke_probes())

    def stop(self) -> None:
        if self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def crash(self) -> None:
        """Hard-kill the process to simulate a runtime crash (for self-healing)."""
        self.proc.kill()
        self.proc.wait(timeout=5)


def _http_status(port: int, path: str) -> int:
    import httpx
    try:
        return httpx.get(f"http://127.0.0.1:{port}{path}", timeout=1).status_code
    except Exception:  # noqa: BLE001
        return 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True             # exists, but not ours: adopt() refuses it anyway
    # A zombie still "exists" for kill(0); treat it as dead.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def _cmdline(pid: int) -> list[str] | None:
    """The process's argv from /proc (Linux). None if unavailable."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


class AdoptedPod:
    """A replica started by a previous run of the control plane that is still running.

    We hold no Popen handle for it, so it is probed over HTTP and stopped by pid.
    It is only created after ``adopt()`` checked that the pid really is the process
    we started (same argv) and that it answers its health check on the recorded port,
    so a reused pid can never be killed by mistake.
    """

    def __init__(self, spec: Spec, version: str, port: int, pid: int, argv: list[str]):
        self.spec = spec
        self.version = version
        self.port = port
        self.pid = pid
        self.argv = argv

    def _ours(self) -> bool:
        return _pid_alive(self.pid) and _cmdline(self.pid) == self.argv

    def ready(self) -> bool:
        h = self.spec.health
        return self._ours() and _http_status(self.port, h.path) == h.expect_status

    def alive(self) -> bool:
        return self.ready()

    def smoke(self) -> bool:
        return all(_http_status(self.port, p.path) == p.expect_status
                   for p in self.spec.smoke_probes())

    def _signal(self, sig) -> None:
        if self._ours():
            try:
                os.kill(self.pid, sig)
            except ProcessLookupError:
                pass

    def stop(self) -> None:
        self._signal(signal.SIGTERM)
        deadline = time.time() + 5
        while time.time() < deadline and _pid_alive(self.pid):
            time.sleep(0.05)
        if _pid_alive(self.pid):
            self._signal(signal.SIGKILL)

    def crash(self) -> None:
        self._signal(signal.SIGKILL)
        deadline = time.time() + 5
        while time.time() < deadline and _pid_alive(self.pid):
            time.sleep(0.05)


def adopt(spec: Spec, record: dict) -> AdoptedPod | None:
    """Re-attach to a recorded replica if, and only if, it is provably ours and healthy."""
    pid, argv = record.get("pid"), record.get("argv") or []
    if not pid or not argv or _cmdline(pid) != argv:
        return None
    pod = AdoptedPod(spec, record["version"], record["port"], pid, argv)
    return pod if pod.ready() else None


def port_is_free(port: int, host: str = "127.0.0.1") -> bool:
    """True if nothing is listening on ``port``. Used before handing a port to a new
    replica: if a leftover process still holds it, the new replica would fail to
    bind while the leftover answers the readiness probe in its place."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


class FakePod:
    """In-process pod for tests: its probes are just booleans you control."""

    pid = None
    argv: list[str] = []

    def __init__(self, version: str, ready: bool = True, work: bool = True, port: int = 0):
        self.version = version
        self.port = port
        self._ready = ready
        self._work = work
        self._alive = True

    def ready(self) -> bool:
        return self._alive and self._ready

    def alive(self) -> bool:
        return self._alive and self._ready

    def smoke(self) -> bool:
        return self._alive and self._work

    def stop(self) -> None:
        self._alive = False

    def crash(self) -> None:
        """Simulate a pod dying at runtime (for the self-healing test)."""
        self._alive = False


def _broken_env(broken_health: bool, broken_work: bool) -> dict:
    # Failure injection understood by the sample service (app/service.py).
    return {"BROKEN_HEALTH": "1" if broken_health else "",
            "BROKEN_WORK": "1" if broken_work else ""}


# A factory maps (version, port, broken_health, broken_work) -> Pod.
def spec_pod_factory(spec: Spec):
    def factory(version, port, broken_health=False, broken_work=False) -> Pod:
        return SpecPod(spec, version, port, _broken_env(broken_health, broken_work))
    return factory


def real_pod_factory(version, port, broken_health=False, broken_work=False) -> Pod:
    return SpecPod(default_spec(), version, port, _broken_env(broken_health, broken_work))


def flaky_pod_factory(every: int = 3):
    """Sample service where every Nth /work request fails (demo of what a canary catches)."""
    def factory(version, port, broken_health=False, broken_work=False) -> Pod:
        env = {**_broken_env(broken_health, broken_work), "FLAKY_WORK": str(every)}
        return SpecPod(default_spec(), version, port, env)
    return factory


def slow_pod_factory(ms: float = 300):
    """Sample service whose /work answers ``ms`` late, with no errors (what a latency
    gate catches)."""
    def factory(version, port, broken_health=False, broken_work=False) -> Pod:
        env = {**_broken_env(broken_health, broken_work), "SLOW_WORK_MS": str(ms)}
        return SpecPod(default_spec(), version, port, env)
    return factory


def fake_pod_factory(version, port, broken_health=False, broken_work=False) -> Pod:
    return FakePod(version, ready=not broken_health, work=not broken_work, port=port)
