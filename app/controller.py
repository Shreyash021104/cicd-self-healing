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

Canary releases: with a ``Canary`` plan, a new version that passed readiness and
the smoke test does not take all traffic at once. The controller publishes it as
a canary set with a percentage (for example 10%, then 50%) that the proxy routes
by a sticky per-user bucket, watches each step, and compares the canary's error
rate and p95 latency with the stable version's using the proxy's per-replica
counters and latency histograms. Too many errors, a p95 over the latency limit
(for example a build that made a database query 10x slower: it passes every
health check and smoke test, it is just slow), a canary replica dying, or an
operator abort sends the canary's share
back to 0% and discards it; the stable replicas were never touched. The deploy
lock is held for the whole release, but the pod lock is not held while watching,
so self-healing keeps repairing the stable replicas during a long canary.

Restarts: every time the live set changes it is written to the store (version,
port, pid, argv per replica). ``restore()`` runs when the control plane starts:
replicas that are still running and provably ours are adopted without a restart;
if some or all are gone, the last good version is redeployed with the normal
readiness -> smoke -> switch safety, while any adopted replicas keep serving.

Crash-safe rollouts: replicas run in their own session, so they outlive a control plane
that is killed. Every replica is therefore written to ``started_replicas`` the moment it
is started and removed once it is switched in or stopped. Rows still there at boot
belong to a deploy that a crash cut off (for example canary replicas that were taking
10% of users); ``restore()`` stops those processes, after proving they are ours, and
records what it stopped on that deploy's timeline. Without this they kept running
forever, holding memory and ports, invisible to the dashboard.
"""
from __future__ import annotations

import threading
import time

from .pod import Pod, port_is_free, stop_leftover
from .proxy import TrafficStats, quantile
from .spec import Canary


class Controller:
    def __init__(self, factory, store, replicas: int = 3, base_port: int = 9200,
                 readiness_timeout: float = 8, readiness_interval: float = 0.3,
                 smoke_attempts: int = 3, drain_seconds: float = 0.0, adopter=None,
                 stats: TrafficStats | None = None, canary_interval: float = 0.25,
                 reaper=stop_leftover):
        self.factory = factory
        self.store = store
        self.replicas = replicas
        self.readiness_timeout = readiness_timeout
        self.readiness_interval = readiness_interval
        self.smoke_attempts = smoke_attempts
        self.drain_seconds = drain_seconds
        # adopter(record) -> Pod | None: re-attach to a replica a previous run started.
        self.adopter = adopter
        # Per-replica request/error counters written by the traffic proxy.
        self.stats = stats
        self.canary_interval = canary_interval
        # reaper(record, keep_pids) -> "stopped" | "gone" | "skipped": stops a replica a
        # crashed run left behind (see restore()).
        self.reaper = reaper

        self.current_version: str | None = None
        self.current_flags: tuple[bool, bool] = (False, False)
        self.pods: list[Pod] = []
        self._live: tuple[tuple[str, int], ...] = ()   # what the proxy routes to
        # (canary pairs, percent): swapped in one assignment, like _live.
        self._split: tuple[tuple[tuple[str, int], ...], int] = ((), 0)
        self.canary_state: dict | None = None          # live or last canary, for the UI
        self.last_smoke: dict | None = None            # last smoke test outcome, for the UI
        self._canary_cmd: str | None = None            # "promote" | "abort" from the API
        self._port = base_port
        self.lock = threading.RLock()        # guards pods and the live set
        self.deploy_lock = threading.Lock()  # one deploy at a time, held through a canary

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

    def routes(self) -> tuple[list[tuple[str, int]], list[tuple[str, int]], int]:
        """Lock-free snapshot for the proxy: (stable pairs, canary pairs, canary %)."""
        canary, percent = self._split
        return list(self._live), list(canary), percent

    def canary_running(self) -> bool:
        st = self.canary_state
        return bool(st and st.get("phase") == "running")

    def canary_command(self, action: str) -> bool:
        """Ask a running canary to "promote" now or "abort". False if none is running."""
        if action not in ("promote", "abort") or not self.canary_running():
            return False
        self._canary_cmd = action
        return True

    def _publish(self):
        self._live = tuple((p.version, p.port) for p in self.pods)
        try:
            self.store.save_live([{"version": p.version, "port": p.port,
                                   "pid": getattr(p, "pid", None),
                                   "argv": list(getattr(p, "argv", []) or [])}
                                  for p in self.pods])
        except Exception:  # noqa: BLE001  (bookkeeping must never break a switch)
            pass

    def _start_pod(self, factory, dep_id, version, flags) -> Pod:
        """Start one replica and record it before anything else can go wrong, so a crash
        at any later point leaves a row that the next boot uses to stop it."""
        pod = factory(version, self._alloc_port(), *flags)
        try:
            self.store.record_started(dep_id, version, pod.port, getattr(pod, "pid", None),
                                      list(getattr(pod, "argv", []) or []))
        except Exception:  # noqa: BLE001  (bookkeeping must never break a rollout)
            pass
        return pod

    def _untrack(self, pods) -> None:
        try:
            self.store.forget_started([p.port for p in pods])
        except Exception:  # noqa: BLE001
            pass

    def _wait_ready(self, pod: Pod) -> bool:
        deadline = time.time() + self.readiness_timeout
        while time.time() < deadline:
            if pod.ready():
                return True
            time.sleep(self.readiness_interval)
        return False

    def _smoke(self, pods: list[Pod], version: str = "") -> list[str]:
        """Run the smoke checks on every new replica, retrying ``smoke_attempts`` times.
        Returns [] when all passed, else one line per failure from the last attempt,
        such as "replica 2: POST /api/orders: JSON status: expected "ok", got "error"
        (HTTP 200, 12 ms)". The outcome is kept in ``last_smoke`` for the dashboard."""
        failures: list[str] = []
        for attempt in range(self.smoke_attempts):
            failures = []
            for i, p in enumerate(pods, 1):
                check = getattr(p, "smoke_failures", None)
                found = check() if check else ([] if p.smoke() else ["smoke check failed"])
                failures += [f"replica {i}: {f}" for f in found]
            if not failures:
                break
            if attempt + 1 < self.smoke_attempts:
                time.sleep(self.readiness_interval)
        self.last_smoke = {"version": version, "ok": not failures, "failures": failures[:20],
                           "replicas": len(pods), "attempts": attempt + 1,
                           "at": time.time()}
        return failures

    def deploy(self, version: str, *, broken_health: bool = False, broken_work: bool = False,
               strategy: str = "rolling", factory=None, replicas: int | None = None,
               canary: Canary | None = None, release: dict | None = None) -> dict:
        """Roll out ``version``. ``factory``/``replicas`` override the defaults for this
        deploy (used when a spec file changed); they become the new defaults only if
        the deploy succeeds, so a failed deploy leaves self-healing untouched. With
        ``canary`` the new version first takes a growing slice of real traffic and
        must keep its error rate in line with the stable version before switching.
        ``release`` (spec JSON + code snapshot, see app/releases.py) is stored with the
        deployment row so the exact same release can be started again later."""
        factory = factory or self.factory
        want = replicas or self.replicas
        if canary is not None:
            strategy = "canary"
        new_pods: list[Pod] = []
        try:
            return self._deploy(version, broken_health, broken_work, strategy, factory, want,
                                canary, release, new_pods)
        finally:
            # Whatever happened (success, rollback, or an exception half way), no replica
            # this deploy started may keep running unless it is now serving.
            with self.lock:
                serving = {id(p) for p in self.pods}
            for p in new_pods:
                if id(p) not in serving:
                    try:
                        p.stop()
                    except Exception:  # noqa: BLE001
                        pass
            self._untrack(new_pods)

    def _deploy(self, version, broken_health, broken_work, strategy, factory, want, canary,
                release, new_pods: list[Pod]) -> dict:
        with self.deploy_lock:
            with self.lock:
                dep_id = self.store.start_deploy(version, strategy)
                if release:
                    self.store.set_release(dep_id, release)
                    if release.get("source"):          # e.g. "code uploaded: 4 files ..."
                        self.store.event(dep_id, release["source"], kind="release")
                self.store.event(dep_id, f"rolling out {version} ({want} replicas)")

                # 1) Roll out new pods one at a time, gated on readiness. Old pods keep
                #    serving throughout, so a failed rollout means zero downtime.
                for slot in range(want):
                    pod = self._start_pod(factory, dep_id, version, (broken_health, broken_work))
                    new_pods.append(pod)        # from now on deploy() cleans it up if needed
                    if not self._wait_ready(pod):
                        for p in new_pods:
                            p.stop()
                        self.store.event(dep_id, f"readiness probe FAILED on replica {slot + 1} — rolling back")
                        return self._rolled_back(dep_id, "readiness probe failed")
                    self.store.event(dep_id, f"replica {slot + 1}/{want} ready")

                # 2) Post-deploy smoke test on the critical path.
                self.store.event(dep_id, "running post-deploy smoke test (critical path)")
                failures = self._smoke(new_pods, version)
                if failures:
                    for p in new_pods:
                        p.stop()
                    for f in failures[:5]:
                        self.store.event(dep_id, f"smoke check FAILED on {f}")
                    if len(failures) > 5:
                        self.store.event(dep_id, f"...and {len(failures) - 5} more failed checks")
                    self.store.event(dep_id, "smoke test FAILED — critical path broken — rolling back")
                    first = failures[0].split(": ", 1)[-1]
                    return self._rolled_back(dep_id, f"smoke test failed: {first}"[:300])
                self.store.event(dep_id, f"smoke test passed on {len(new_pods)} replica(s)")
                has_stable = bool(self.pods)

            # 3) Optional canary: real users on a slice of traffic, judged on errors.
            #    The pod lock is released so self-healing keeps working meanwhile.
            note = "healthy"
            extra: dict = {}
            if canary is not None and not has_stable:
                self.store.event(dep_id, "canary skipped: nothing is serving yet to compare "
                                         "against, switching directly")
            elif canary is not None:
                ok, reason, summary = self._run_canary(dep_id, version, new_pods, canary)
                extra = {"canary": summary}
                if not ok:
                    for p in new_pods:
                        p.stop()
                    self._forget(new_pods)
                    self.store.event(dep_id, f"canary FAILED: {reason} — rolling back")
                    return {**self._rolled_back(dep_id, f"canary failed: {reason}"), **extra}
                note = f"healthy (canary: {reason})"

            # 4) Success: switch traffic to the new set in one step, let the old
            #    replicas drain in-flight requests, then retire them.
            with self.lock:
                old_pods = self.pods
                # Old replicas leave the recorded live set now but still run while they
                # drain: track them, so a crash in that window cannot orphan them either.
                for p in old_pods:
                    try:
                        self.store.record_started(dep_id, p.version, p.port,
                                                  getattr(p, "pid", None),
                                                  list(getattr(p, "argv", []) or []))
                    except Exception:  # noqa: BLE001
                        pass
                self.pods = new_pods
                self._publish()
                self._split = ((), 0)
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
                self._forget(old_pods)
                self._untrack(old_pods)
                self.store.event(dep_id, f"{version} healthy — deploy succeeded")
                return {**self.store.finish_deploy(dep_id, "deployed", note), **extra}

    # ── Canary: a slice of real traffic, judged on error rate ───────────────
    def _judge(self, plan: Canary, base, canary_ports, final: bool):
        """Returns (failure reason or None, counts). ``base`` is the pair of
        (counts snapshot, latency snapshot) taken when the canary started."""
        if self.stats is None:
            return None, {"canary": [0, 0], "stable": [0, 0], "limit": None, "latency": None}
        base_counts, base_lat = base
        now = self.stats.snapshot()
        now_lat = self.stats.latency_snapshot()
        stable_ports = [p.port for p in self.pods]
        c_req, c_err = TrafficStats.delta(now, base_counts, canary_ports)
        s_req, s_err = TrafficStats.delta(now, base_counts, stable_ports)
        c_rate = c_err / c_req if c_req else 0.0
        s_rate = s_err / s_req if s_req else 0.0
        # The canary may be worse than stable by at most max_error_rate. Comparing with
        # stable means an outage of a shared dependency does not blame the new code.
        limit = min(1.0, s_rate + plan.max_error_rate)
        latency = self._latency(plan, now_lat, base_lat, canary_ports, stable_ports)
        counts = {"canary": [c_req, c_err], "stable": [s_req, s_err], "limit": limit,
                  "latency": latency}
        if c_req >= plan.min_requests and c_rate > limit:
            return (f"error rate {c_rate:.0%} ({c_err} of {c_req} requests) is above the "
                    f"limit {limit:.0%} (stable {s_rate:.0%} + {plan.max_error_rate:.0%})"), counts
        if final and c_req < plan.min_requests and c_err > 0:
            return (f"{c_err} of {c_req} canary requests failed, and {c_req} is under "
                    f"min_requests={plan.min_requests}, too little traffic to call it "
                    f"healthy"), counts
        c_p95, lim = latency["canary_p95_ms"], latency["limit_ms"]
        if lim is not None and c_p95 is not None and c_p95 > lim:
            s_p95 = latency["stable_p95_ms"]
            base_txt = (f"stable p95 {s_p95:.0f} ms" if s_p95 is not None
                        else "the max_p95_ms ceiling")
            return (f"p95 latency {c_p95:.0f} ms over {latency['canary_answered']} requests is "
                    f"above the limit {lim:.0f} ms ({base_txt}; rule: {plan.describe_latency()})"), counts
        return None, counts

    @staticmethod
    def _latency(plan: Canary, now: dict, base: dict, canary_ports, stable_ports) -> dict:
        """p95 of both groups since the canary started, and the limit for the canary.
        A group's p95 only counts once it has min_requests timed answers; with fewer, one
        slow request would decide the whole release."""
        c_hist = TrafficStats.latency_delta(now, base, canary_ports)
        s_hist = TrafficStats.latency_delta(now, base, stable_ports)
        c_n, s_n = sum(c_hist), sum(s_hist)

        def p95(hist, n):
            v = quantile(hist, 0.95) if n >= plan.min_requests else None
            return None if v is None else round(v * 1000, 1)
        c_p95, s_p95 = p95(c_hist, c_n), p95(s_hist, s_n)
        lim = plan.latency_limit_ms(s_p95)
        return {"canary_p95_ms": c_p95, "stable_p95_ms": s_p95,
                "limit_ms": None if lim is None else round(lim, 1),
                "canary_answered": c_n, "stable_answered": s_n}

    def _run_canary(self, dep_id: int, version: str, pods: list[Pod], plan: Canary):
        """Returns (passed, reason, summary dict)."""
        pairs = tuple((p.version, p.port) for p in pods)
        ports = [p.port for p in pods]
        base = (self.stats.snapshot(), self.stats.latency_snapshot()) if self.stats else ({}, {})
        n = len(plan.steps)
        self._canary_cmd = None
        st = {"version": version, "deploy_id": dep_id, "phase": "running", "percent": 0,
              "step": 0, "steps": list(plan.steps), "step_seconds": plan.step_seconds,
              "step_ends_at": None, "max_error_rate": plan.max_error_rate,
              "min_requests": plan.min_requests, "canary": [0, 0], "stable": [0, 0],
              "limit": None, "latency": None, "max_p95_increase": plan.max_p95_increase,
              "latency_slack_ms": plan.latency_slack_ms, "max_p95_ms": plan.max_p95_ms,
              "result": None}
        self.canary_state = st
        self.store.event(dep_id, f"canary {version}: {plan.describe()}")
        if self.stats is None:
            self.store.event(dep_id, "no traffic counters attached: judging the canary on "
                                     "its health checks only")

        def finish(phase: str, ok: bool, reason: str, counts: dict):
            self._split = ((), 0)                       # canary share back to 0% first
            st.update(counts)
            st.update({"phase": phase, "percent": 0, "step_ends_at": None, "result": reason})
            c_req, c_err = st["canary"]
            s_req, s_err = st["stable"]
            self.store.event(dep_id, f"canary traffic: {c_req} requests to {version}, "
                                     f"{c_err} failed; stable {s_req} requests, {s_err} failed")
            lat = st.get("latency") or {}
            if lat.get("canary_p95_ms") is not None or lat.get("stable_p95_ms") is not None:
                def ms(v):
                    return "n/a (too few requests)" if v is None else f"{v:.0f} ms"
                self.store.event(dep_id, f"canary latency: p95 {ms(lat.get('canary_p95_ms'))} "
                                         f"vs stable {ms(lat.get('stable_p95_ms'))}"
                                         + (f", limit {lat['limit_ms']:.0f} ms"
                                            if lat.get("limit_ms") is not None else ""))
            return ok, reason, dict(st)

        counts: dict = {}
        for i, percent in enumerate(plan.steps, 1):
            self._split = (pairs, percent)
            ends = time.time() + plan.step_seconds
            st.update({"percent": percent, "step": i, "step_ends_at": ends})
            self.store.event(dep_id, f"canary step {i}/{n}: {percent}% of users on {version}")
            while True:
                cmd, self._canary_cmd = self._canary_cmd, None
                if cmd == "abort":
                    return finish("aborted", False, "aborted by operator", counts)
                if cmd == "promote":
                    self.store.event(dep_id, "canary promoted early by operator")
                    _, counts = self._judge(plan, base, ports, final=False)
                    return finish("promoted", True, "promoted by operator", counts)
                if not all(p.alive() for p in pods):
                    return finish("failed", False, "a canary replica stopped answering its "
                                                   "health check", counts)
                why, counts = self._judge(plan, base, ports, final=False)
                st.update(counts)
                if why:
                    return finish("failed", False, why, counts)
                if time.time() >= ends:
                    break
                time.sleep(min(self.canary_interval, max(0.0, ends - time.time())))
        why, counts = self._judge(plan, base, ports, final=True)
        if why:
            return finish("failed", False, why, counts)
        c_req, c_err = counts["canary"]
        return finish("passed", True, f"{c_err} of {c_req} requests failed", counts)

    def _forget(self, pods) -> None:
        if self.stats is not None:
            self.stats.forget([p.port for p in pods])

    def _rolled_back(self, dep_id: int, reason: str) -> dict:
        # New pods already stopped; the OLD pods were never touched, so we're
        # instantly back to the previous good version. Nothing to restart.
        kept = self.current_version or "nothing (initial deploy)"
        self.store.event(dep_id, f"rolled back — still serving {kept}")
        return self.store.finish_deploy(dep_id, "rolled_back", reason)

    # ── Restart safety: bring back what was serving before ─────────────────
    def restore(self, resolve=None) -> dict:
        """Called once when the control plane starts. Returns what happened:
        {"action": "none" | "adopted" | "redeployed" | "failed", ...}.

        ``resolve(deployment_row)`` may return {"factory", "replicas", "adopter",
        "release"} for the release that row recorded, so adopted replicas are healed
        and missing ones redeployed from that release's own code, not the working folder."""
        interrupted = self.store.mark_interrupted()
        if interrupted:
            self.store.event(None, f"{interrupted} deploy(s) were interrupted by a restart",
                             kind="restore")
        cleaned = self.stop_leftovers()
        extra = {"cleaned": cleaned} if cleaned else {}
        last = self.store.last_deployed()
        if not last:
            return {"action": "none", **extra}
        version = last["version"]
        records = [r for r in self.store.live() if r["version"] == version]
        pinned = (resolve(last) if resolve else None) or {}
        adopter = pinned.get("adopter") or self.adopter

        adopted: list[Pod] = []
        if adopter:
            for r in records:
                pod = adopter(r)
                if pod is not None:
                    adopted.append(pod)

        with self.lock:
            if pinned.get("factory"):
                # Self-healing restarts replicas from this release from now on.
                self.factory = pinned["factory"]
                self.replicas = pinned.get("replicas") or self.replicas
            if adopted:
                self.pods = adopted
                self.current_version = version
                self._port = max([self._port] + [p.port for p in adopted])
                self._publish()

        if adopted and len(adopted) >= self.replicas:
            self.store.event(last["id"], f"control plane restarted: adopted {len(adopted)} "
                             f"running replica(s) of {version}, no restart needed",
                             kind="restore")
            return {"action": "adopted", "version": version, "replicas": len(adopted), **extra}

        why = (f"only {len(adopted)} of {self.replicas} replica(s) still running"
               if adopted else "no replicas still running")
        self.store.event(last["id"], f"control plane restarted: {why}; redeploying {version}",
                         kind="restore")
        result = self.deploy(version, strategy="restore", factory=pinned.get("factory"),
                             replicas=pinned.get("replicas"), release=pinned.get("release"))
        if result["status"] == "deployed":
            return {"action": "redeployed", "version": version, "deploy_id": result["id"],
                    **extra}
        return {"action": "failed", "version": version, "note": result.get("note"), **extra}

    def stop_leftovers(self) -> int:
        """Stop replicas a crashed run started but never switched in (a cut-off rollout or
        canary, or a self-healing replacement). Replicas recorded as serving are never
        touched: they are adopted. Returns how many processes were stopped, and writes
        one line per cut-off deploy, on that deploy's own timeline."""
        try:
            rows = self.store.started()
            live = self.store.live()
        except Exception:  # noqa: BLE001
            return 0
        if not rows:
            return 0
        keep = {r["pid"] for r in live if r.get("pid")}
        keep_ports = {r["port"] for r in live}
        by_deploy: dict = {}
        for r in rows:
            if r["port"] in keep_ports and r.get("pid") in keep:
                continue
            outcome = self.reaper(r, keep) if self.reaper else "skipped"
            by_deploy.setdefault(r.get("deploy_id"), []).append((r, outcome))
        stopped = 0
        for dep_id, items in by_deploy.items():
            done = [r for r, o in items if o == "stopped"]
            gone = [r for r, o in items if o == "gone"]
            left = [r for r, o in items if o == "skipped" and r.get("pid")]
            stopped += len(done)
            versions = sorted({r["version"] for r, _ in items})
            parts = []
            if done:
                parts.append(f"stopped {len(done)} leftover replica(s) "
                             f"(port {', '.join(str(r['port']) for r in done)})")
            if gone:
                parts.append(f"{len(gone)} had already exited")
            if left:
                parts.append(f"left {len(left)} alone: pid {', '.join(str(r['pid']) for r in left)} "
                             "is no longer provably ours")
            if not parts:
                continue
            what = "a self-healing restart" if dep_id is None else "this deploy"
            self.store.event(dep_id, f"control plane restarted during {what} of "
                                     f"{', '.join(versions)}: " + "; ".join(parts) +
                                     "; users stay on the last good version", kind="restore")
        self.store.forget_started([r["port"] for r in rows])
        return stopped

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
                self._forget([pod])
                new = self._start_pod(self.factory, None, pod.version, self.current_flags)
                self._wait_ready(new)
                self.pods[i] = new
                healed += 1
            self._publish()
            self._untrack([self.pods[i] for i in dead])
            return healed

    def status(self) -> dict:
        # No lock: a canary can run for minutes and the dashboard must keep updating.
        # Each attribute is replaced in one assignment, so reads are consistent enough.
        pods = list(self.pods)
        canary, _ = self._split
        return {
            "version": self.current_version,
            "replicas": len(pods),
            "healthy": sum(1 for p in pods if p.alive()),
            "desired": self.replicas,
            "backends": [p for _, p in self._live],
            "canary_backends": [p for _, p in canary],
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
