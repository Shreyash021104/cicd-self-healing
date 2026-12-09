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
import subprocess
from typing import Protocol

from .spec import Spec, default_spec


class Pod(Protocol):
    version: str
    port: int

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
        self.proc = subprocess.Popen(spec.argv(port), cwd=spec.cwd, env=env,
                                     stdin=subprocess.DEVNULL)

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


class FakePod:
    """In-process pod for tests: its probes are just booleans you control."""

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


def fake_pod_factory(version, port, broken_health=False, broken_work=False) -> Pod:
    return FakePod(version, ready=not broken_health, work=not broken_work, port=port)
