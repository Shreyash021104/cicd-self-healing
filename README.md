# Helm — CI/CD Pipeline with Self-Healing Deployments

A deployment controller — a **mini-Kubernetes rollout engine** — that ships new versions with a
**rolling update**, gates each replica on a **readiness probe**, runs a **post-deploy smoke
test**, and **automatically rolls back** if health checks fail — plus a **liveness monitor** that
restarts any replica that crashes at runtime. Paired with real GitHub Actions CI.

<p align="center">
  <img src="docs/demo.gif" alt="A healthy rolling deploy, a zero-downtime upgrade, a broken build that gets auto-rolled-back by the smoke test, and a crashed replica that self-heals" width="100%" />
  <br>
  <em>Rolling deploy → zero-downtime upgrade → a broken build auto-rolled-back by the smoke test → a crashed replica self-healed. (<a href="docs/demo.mp4">full-quality video</a>)</em>
</p>

> **On the stack:** the strongest résumé version of this project targets Kubernetes, which needs
> Docker/a cluster. This build implements the **same orchestration state machine** — rolling
> updates, readiness gating, post-deploy smoke tests, automatic rollback, and self-healing — over
> local process "pods," so it runs anywhere without a cluster. The control logic is identical to
> what a `Deployment` + `kubectl rollout undo` gives you; only the pod runtime differs.

## Deploy your own app in 2 minutes

Any HTTP server works: it has to listen on `$PORT` and answer a health path with 200.

```yaml
# deploy.yaml
name: hello
command: ["{python}", "app.py"]   # {port} and $PORT = this replica's port
replicas: 2
env: {GREETING: hello}
health: {path: /health}           # readiness + liveness probe
smoke:
  - {path: /, expect_status: 200} # critical path, checked before traffic switches
```

```bash
python -m app api --spec examples/hello/deploy.yaml   # dashboard :8097, your users hit :8098
python -m app deploy --version "$(git rev-parse --short HEAD)"
curl -i localhost:8098/            # x-served-by: <version>
```

Change your code or `deploy.yaml` and run `deploy` again. The spec is re-read on every
deploy. If the new version fails readiness or the smoke test, the command exits `1`, the
old version keeps serving, and nothing changed for users. Check a spec without deploying:
`python -m app validate deploy.yaml`.

## Zero downtime, measured

The traffic proxy (`app/proxy.py`) is the one address users hit. It round-robins over the
**live** replica set, and the controller swaps that set in a single step only after the
new version is ready and smoke-tested. Retired replicas get `DRAIN_SECONDS` (default 1)
to finish in-flight requests. A refused connection is retried on another replica; a
replica dying mid-response is retried only for GET/HEAD/OPTIONS, so a POST is never sent
twice.

`tests/test_zero_downtime.py` runs real processes behind the real proxy and sends
`GET /work` back to back through a good upgrade, a broken release that is rolled back,
and a crashed replica. Three local runs on 2026-12-09: **1,466 / 1,512 / 1,545 requests,
0 failed**, and the broken version served 0 requests. As a control, a naive deploy that
stops the old replicas first failed **392 of 665** requests in the same harness.

The dashboard shows the same thing live: a probe sends a request through the proxy every
250 ms and each deploy logs `traffic through the proxy during this deploy: N ok, 0 failed`.

<p align="center"><img src="docs/dashboard.png" alt="Dashboard after a good upgrade, a rolled-back broken build and a self-healed crash, with 66 ok and 0 failed requests through the proxy" width="85%" /></p>

## How it compares

| | This project | [kamal-proxy](https://github.com/basecamp/kamal-proxy) | [Dokku](https://dokku.com/docs/deployment/zero-downtime-deploys) |
|---|---|---|---|
| Runs | local processes, no Docker needed | Docker containers via Kamal | Docker containers, Heroku-style git push |
| Switch traffic when | all new replicas pass readiness **and** a smoke test on your critical paths | new instance answers its health check (`GET /up` by default) | checks pass; by default it waits 10 s per container |
| Failed release | automatic rollback, old replicas never stopped | deploy exits non-zero, no switch | traffic moves only after checks pass |
| Self-healing at runtime | liveness monitor restarts dead replicas | not covered in its README | not covered in its zero-downtime docs |
| Audit trail + dashboard | Postgres history, live timeline | CLI | CLI |

Kamal and Dokku are mature and production-proven; this project is small and single-host.
Its niche is learning and small apps: you can read the whole rollout state machine in one
file (`app/controller.py`) and see every decision on the dashboard.

## The problem this is built around

"I set up GitHub Actions" is table stakes. What actually differentiates a deploy pipeline — and
reduces real on-call pain — is what happens **after** the deploy:

1. **A bad version must never take traffic.** Even a build that passes CI can break at runtime.
   The rollout brings up new replicas **while the old ones keep serving**, gates them on a
   **readiness probe**, and only after they're all ready runs a **smoke test** on the critical
   path. If anything fails, it **rolls back automatically** — the new replicas are discarded and
   the old version keeps serving, so there's **zero downtime and no bad version in production.**
2. **Readiness isn't enough.** A replica can report healthy (`/health` 200) yet have a broken
   business path. That's the exact case a **post-deploy smoke test** exists to catch — and this
   controller catches it and rolls back.
3. **Things crash at runtime.** A liveness monitor continuously probes replicas and **restarts
   any that die** — self-healing without human intervention.

## Architecture

```
  git push ─► GitHub Actions CI (lint + test + docker build → GHCR)  ── the "CI" half
                        │  (artifact / version)
                        ▼
             Deployment Controller  ── the "CD + self-healing" half
                        │
   ┌────────────────────┼─────────────────────────────┐
   │  Rolling update:   │  bring up new replicas one at a time,        │
   │  ─ readiness probe │  gated on /health; OLD replicas keep serving │
   │  ─ smoke test      │  hit /work (critical path) once all ready    │
   │  ─ auto-rollback   │  any failure → discard new, keep old (0 dt)  │
   └────────────────────┼─────────────────────────────┘
                        │
             Liveness monitor: probe replicas continuously;
             a dead replica is restarted automatically (self-healing)
```

Each "replica" is a real subprocess running the sample service (`app/service.py`), which exposes
`/health` (readiness/liveness) and `/work` (the critical path the smoke test hits). Rollout
history and every event are recorded in Postgres and shown on a live dashboard.

## The hardest decisions

### 1. Roll forward without stopping the old version → instant, safe rollback
The rollout brings up the **entire** new replica set and proves it (readiness + smoke) **before**
retiring any old replica. So a failed deploy needs no "undo": the new replicas are simply
discarded and the old ones — which never stopped — keep serving. Rollback is instant and
downtime-free because the good version was never taken offline. (This is why real Kubernetes keeps
the old ReplicaSet around during a rollout.)

### 2. Readiness gates traffic; the smoke test gates the *business path*
A replica passing its readiness probe means "it's up," not "it works." The controller models both
failure modes: `BROKEN_HEALTH` (readiness never opens → rollout aborts early) and `BROKEN_WORK`
(healthy but `/work` 500s → the **smoke test** catches it post-deploy and rolls back). The demo
uses the second — a build that passes CI and looks healthy but is broken — because that's the
scary one a naive pipeline ships.

### 3. Self-healing is a separate, always-on loop
Deployment safety (rollback) and runtime safety (restart crashed replicas) are different concerns,
so they're different mechanisms: the rollout state machine, and a liveness monitor that runs on an
interval and replaces any replica that stops answering — restoring desired replica count without a
human.

### 4. A Pod abstraction so the logic is testable
The controller talks to replicas through a tiny `Pod` interface (`ready` / `alive` / `smoke` /
`stop`). Real pods are subprocesses; **fake pods** are in-process booleans. That lets the entire
rollout/rollback/self-heal **state machine be unit-tested deterministically** — no flaky
subprocess timing — while the same code runs real processes in production.

## Verifying it yourself

The state machine is tested with fake pods against a real Postgres (for the audit trail),
and the zero-downtime claim is tested with real processes behind the real proxy:

```bash
python scripts/migrate.py
python -m pytest -q
```

Tests cover: a **successful rollout**; a **readiness failure** rolling back while the previous
version keeps serving untouched (zero downtime); a **smoke-test failure** rolling back a
healthy-but-broken build; a good **rolling upgrade** switching versions and retiring old replicas;
an **initial deploy failure** leaving nothing running; **self-healing** restarting a crashed
replica back to full health; that history/events are recorded; the **proxy** (round robin,
failover, 502/503/413, header forwarding); **spec** validation; **API** auth and input
checks; and the **end-to-end zero-downtime** run above.

## Running locally

Requires Python 3.11+ and PostgreSQL.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/migrate.py
python scripts/devrun.py            # control plane + dashboard + traffic proxy (sample app)
open http://localhost:8097          # dashboard; the sample app is served at :8098
```

On the dashboard: **Deploy healthy build** (watch the rolling update), **Deploy broken build**
(watch readiness pass, the smoke test fail, and the automatic rollback), and **Crash a replica**
(watch the monitor self-heal it).

## The CI half (GitHub Actions)

`.github/workflows/ci.yml` runs two jobs on every push/PR:

- **build-test** — **enforced** lint (`ruff`, fails the build on violations), a
  **dependency audit** (`pip-audit`, fails on known vulnerabilities), a compile check, and the
  full test suite (including the end-to-end zero-downtime test) against a Postgres service
  container. The workflow token is read-only by default.
- **docker** — builds the deployable artifact from a **multi-stage `Dockerfile`** and, on pushes
  to `main`, publishes it to the **GitHub Container Registry** (`ghcr.io/<repo>:latest` and
  `:<sha>`), with layer caching. PRs build the image (validating the Dockerfile) without pushing.

So the "build → test → package → publish" half of a real CI/CD pipeline is genuinely here; what's
simulated (for lack of a cluster) is the *deploy target* — handled by the controller below.

## What I'd change to make it "real Kubernetes"

- **Deploy the published image to a cluster**: the image is already built and pushed to GHCR, so
  the remaining step is a `Deployment` (rolling `maxSurge`/`maxUnavailable`, readiness/liveness
  probes) plus a CI job running `kubectl rollout status` + `kubectl rollout undo` on a failed
  smoke test — which is exactly the controller's logic, expressed against a real cluster.
- **Canary**: the proxy now makes this possible; shift a small % of traffic to the new version first and watch error
  rate before full rollout (a stretch the current all-or-nothing rollout doesn't do).
- **Deploy-correlated observability**: Prometheus + Grafana to answer "did error rate spike right
  after this deploy?" — pair it with the observability pipeline (Project 6).
- **Progressive delivery with metrics gates** (Argo Rollouts / Flagger style) so rollback triggers
  on real SLO breaches, not just a synthetic smoke test.

## Configuration

All settings are environment variables (see `.env.example`): `DATABASE_URL`, `API_PORT`
(8097), `PROXY_PORT` (8098), `DEPLOY_SPEC`, `DRAIN_SECONDS`, `READINESS_TIMEOUT`,
`SMOKE_ATTEMPTS`, `LIVENESS_INTERVAL`, `TRAFFIC_PROBE_INTERVAL`, and `DEPLOY_API_TOKEN`.
If you expose the control plane beyond localhost, set `DEPLOY_API_TOKEN`; see
[SECURITY.md](SECURITY.md).

## License

MIT
