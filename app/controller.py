"""The deployment controller — a mini-Kubernetes rollout engine.

It performs a **rolling update**: bring up new-version pods one at a time, gating
each on a **readiness probe**, while the OLD pods keep serving. Only once all new
pods are ready does it run a **post-deploy smoke test** against the critical path.
If readiness times out OR the smoke test fails, it **rolls back automatically** —
it simply discards the new pods and keeps the old ones running, so there's no
downtime and no bad version ever takes traffic. A separate **liveness monitor**
restarts any pod that dies at runtime (self-healing).

This is the orchestration logic Kubernetes gives you (rollout, readiness gating,
undo on failed health checks); here it runs over local process "pods" so it works
without a cluster. The state machine is identical.

Traffic: the controller publishes the live replica set through ``backends()``,
which the traffic proxy (app/proxy.py) reads on every request. The set is an
immutable tuple swapped in one assignment, so the proxy never blocks on the
controller lock and never sees a half-switched set. After a successful switch,
old replicas get ``drain_seconds`` to finish in-flight requests before they are
stopped.

Restarts: every time the live set changes it is written to the store (version,
port, pid, argv per replica). ``restore()`` runs when the control plane starts:
replicas that are still running and provably ours are adopted without a restart;
if some or all are gone, the last good version is redeployed with the normal
readiness -> smoke -> switch safety, while any adopted replicas keep serving.
"""
from __future__ import annotations

import threading
import time

from .pod import Pod, port_is_free


class Controller:
    def __init__(self, factory, store, replicas: int = 3, base_port: int = 9200,
                 readiness_timeout: float = 8, readiness_interval: float = 0.3,
                 smoke_attempts: int = 3, drain_seconds: float = 0.0, adopter=None):
        self.factory = factory
        self.store = store
        self.replicas = replicas
        self.readiness_timeout = readiness_timeout
        self.readiness_interval = readiness_interval
        self.smoke_attempts = smoke_attempts
        self.drain_seconds = drain_seconds
        # adopter(record) -> Pod | None: re-attach to a replica a previous run started.
        self.adopter = adopter

        self.current_version: str | None = None
        self.current_flags: tuple[bool, bool] = (False, False)
        self.pods: list[Pod] = []
        self._live: tuple[tuple[str, int], ...] = ()   # what the proxy routes to
        self._port = base_port
        self.lock = threading.RLock()

    def _alloc_port(self) -> int:
        # Skip ports something else is listening on (for example a replica left over
        # from a control plane that was killed). Otherwise the new replica would fail
        # to bind while the leftover passed its readiness probe for it.
        for _ in range(1000):
            self._port += 1
            if port_is_free(self._port):
                return self._port
        raise RuntimeError("no free port found for a new replica")

    def backends(self) -> list[tuple[str, int]]:
        """Lock-free snapshot of the live set as (version, port) pairs."""
        return list(self._live)

    def _publish(self):
        self._live = tuple((p.version, p.port) for p in self.pods)
        try:
            self.store.save_live([{"version": p.version, "port": p.port,
                                   "pid": getattr(p, "pid", None),
                                   "argv": list(getattr(p, "argv", []) or [])}
                                  for p in self.pods])
        except Exception:  # noqa: BLE001  (bookkeeping must never break a switch)
            pass

    def _wait_ready(self, pod: Pod) -> bool:
        deadline = time.time() + self.readiness_timeout
        while time.time() < deadline:
            if pod.ready():
                return True
            time.sleep(self.readiness_interval)
        return False

    def _smoke(self, pods: list[Pod]) -> bool:
        for _ in range(self.smoke_attempts):
            if all(p.smoke() for p in pods):
                return True
            time.sleep(self.readiness_interval)
        return False

    def deploy(self, version: str, *, broken_health: bool = False, broken_work: bool = False,
               strategy: str = "rolling", factory=None, replicas: int | None = None) -> dict:
        """Roll out ``version``. ``factory``/``replicas`` override the defaults for this
        deploy (used when a spec file changed); they become the new defaults only if
        the deploy succeeds, so a failed deploy leaves self-healing untouched."""
        factory = factory or self.factory
        want = replicas or self.replicas
        with self.lock:
            old_pods = self.pods
            dep_id = self.store.start_deploy(version, strategy)
            self.store.event(dep_id, f"rolling out {version} ({want} replicas)")
            new_pods: list[Pod] = []

            # 1) Roll out new pods one at a time, gated on readiness. Old pods keep
            #    serving throughout, so a failed rollout means zero downtime.
            for slot in range(want):
                pod = factory(version, self._alloc_port(), broken_health, broken_work)
                if not self._wait_ready(pod):
                    pod.stop()
                    for p in new_pods:
                        p.stop()
                    self.store.event(dep_id, f"readiness probe FAILED on replica {slot + 1} — rolling back")
                    return self._rolled_back(dep_id, "readiness probe failed")
                new_pods.append(pod)
                self.store.event(dep_id, f"replica {slot + 1}/{want} ready")

            # 2) Post-deploy smoke test on the critical path.
            self.store.event(dep_id, "running post-deploy smoke test (critical path)")
            if not self._smoke(new_pods):
                for p in new_pods:
                    p.stop()
                self.store.event(dep_id, "smoke test FAILED — critical path broken — rolling back")
                return self._rolled_back(dep_id, "smoke test failed")

            # 3) Success: switch traffic to the new set in one step, let the old
            #    replicas drain in-flight requests, then retire them.
            self.pods = new_pods
            self._publish()
            self.factory = factory
            self.replicas = want
            self.current_version = version
            self.current_flags = (broken_health, broken_work)
            self.store.event(dep_id, f"traffic switched to {version}")
            if old_pods and self.drain_seconds > 0:
                time.sleep(self.drain_seconds)
            for p in old_pods:
                try:
                    p.stop()
                except Exception:  # noqa: BLE001
                    pass
            self.store.event(dep_id, f"{version} healthy — deploy succeeded")
            return self.store.finish_deploy(dep_id, "deployed", "healthy")

    def _rolled_back(self, dep_id: int, reason: str) -> dict:
        # New pods already stopped; the OLD pods were never touched, so we're
        # instantly back to the previous good version. Nothing to restart.
        kept = self.current_version or "nothing (initial deploy)"
        self.store.event(dep_id, f"rolled back — still serving {kept}")
        return self.store.finish_deploy(dep_id, "rolled_back", reason)

    # ── Restart safety: bring back what was serving before ─────────────────
    def restore(self) -> dict:
        """Called once when the control plane starts. Returns what happened:
        {"action": "none" | "adopted" | "redeployed" | "failed", ...}."""
        interrupted = self.store.mark_interrupted()
        if interrupted:
            self.store.event(None, f"{interrupted} deploy(s) were interrupted by a restart",
                             kind="restore")
        last = self.store.last_deployed()
        if not last:
            return {"action": "none"}
        version = last["version"]
        records = [r for r in self.store.live() if r["version"] == version]

        adopted: list[Pod] = []
        if self.adopter:
            for r in records:
                pod = self.adopter(r)
                if pod is not None:
                    adopted.append(pod)

        with self.lock:
            if adopted:
                self.pods = adopted
                self.current_version = version
                self._port = max([self._port] + [p.port for p in adopted])
                self._publish()

        if adopted and len(adopted) >= self.replicas:
            self.store.event(last["id"], f"control plane restarted: adopted {len(adopted)} "
                             f"running replica(s) of {version}, no restart needed",
                             kind="restore")
            return {"action": "adopted", "version": version, "replicas": len(adopted)}

        why = (f"only {len(adopted)} of {self.replicas} replica(s) still running"
               if adopted else "no replicas still running")
        self.store.event(last["id"], f"control plane restarted: {why}; redeploying {version}",
                         kind="restore")
        result = self.deploy(version, strategy="restore")
        if result["status"] == "deployed":
            return {"action": "redeployed", "version": version, "deploy_id": result["id"]}
        return {"action": "failed", "version": version, "note": result.get("note")}

    # ── Self-healing: replace pods that die at runtime ─────────────────────
    def monitor_once(self) -> int:
        with self.lock:
            healed = 0
            dead = [i for i, pod in enumerate(self.pods) if not pod.alive()]
            if not dead:
                return 0
            # Take dead replicas out of rotation right away, before the (slow) restart.
            self._live = tuple((p.version, p.port) for i, p in enumerate(self.pods)
                               if i not in dead)
            for i in dead:
                pod = self.pods[i]
                self.store.event(None, f"replica of {pod.version} is unhealthy — restarting",
                                 kind="heal")
                try:
                    pod.stop()
                except Exception:  # noqa: BLE001
                    pass
                new = self.factory(pod.version, self._alloc_port(), *self.current_flags)
                self._wait_ready(new)
                self.pods[i] = new
                healed += 1
            self._publish()
            return healed

    def status(self) -> dict:
        with self.lock:
            return {
                "version": self.current_version,
                "replicas": len(self.pods),
                "healthy": sum(1 for p in self.pods if p.alive()),
                "desired": self.replicas,
                "backends": [p for _, p in self._live],
            }

    def stop_all(self):
        with self.lock:
            for p in self.pods:
                try:
                    p.stop()
                except Exception:  # noqa: BLE001
                    pass
            self.pods = []
            self._publish()
