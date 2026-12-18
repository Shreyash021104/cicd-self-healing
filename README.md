# Helm — CI/CD Pipeline with Self-Healing Deployments

A deployment controller — a **mini-Kubernetes rollout engine** — that ships new versions with a
**rolling update**, gates each replica on a **readiness probe**, runs a **post-deploy smoke
test**, and **automatically rolls back** if health checks fail — plus a **liveness monitor** that
restarts any replica that crashes at runtime. Paired with real GitHub Actions CI, and a
GitHub Action that deploys on every push and fails the job if the release was rolled back.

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

## Quick start (one command, no database, no keys)

```bash
docker compose up --build        # or, without Docker:  pip install -r requirements.txt && python -m app api
open http://localhost:8097       # dashboard: click "Deploy healthy build", then "Deploy broken build"
curl localhost:8098/work         # the URL your users hit (the traffic proxy)
```

History is kept in SQLite (`.data/deploy.db`, or the `deploy-data` volume in Docker), so
there is no database to install. Point `DATABASE_URL` at Postgres if you want a shared DB.
Both ports are published on `127.0.0.1` only; see [SECURITY.md](SECURITY.md) before
exposing them.

## Deploy your own app in 2 minutes

Any HTTP server works: it has to listen on `$PORT` and answer a health path with 200.

```yaml
# deploy.yaml
name: hello
command: ["{python}", "app.py"]   # {port} and $PORT = this replica's port
replicas: 2
env: {GREETING: hello}
health: {path: /health}           # readiness + liveness probe
smoke:                            # critical path, checked before traffic switches
  - {path: /, expect_text: "from"}  # status, JSON fields, text, method, body: see Smoke checks
```

```bash
python -m app api --spec examples/hello/deploy.yaml   # dashboard :8097, your users hit :8098
python -m app deploy --version "$(git rev-parse --short HEAD)"
curl -i localhost:8098/            # x-served-by: <version>
```

Change your code or `deploy.yaml` and run `deploy` again. The spec is re-read on every
deploy. If the new version fails readiness or the smoke test, the command exits `1`, the
old version keeps serving, and nothing changed for users. Check a spec without deploying:
`python -m app validate deploy.yaml`, and run its checks against a running app with
`python -m app smoke deploy.yaml --url http://localhost:8080`.

Every deploy runs from its own copy of your app folder, so going back is one command:

```bash
python -m app releases                 # successful releases, which one is serving
python -m app rollback                 # back to the release before the current one
python -m app rollback --to 3f2c1ab    # or a specific version (or --id N)
python -m app report 7                 # deploy #7: what changed, every step, the result
```

## Smoke checks that test what your users do

A 200 is not proof that a release works. A build can answer every request with HTTP 200
and the wrong result (an empty price list, `{"result": "error"}`, a maintenance page). Smoke
checks can send any method, headers and body, and check the answer's status, JSON fields,
text and time. Every new replica must pass all of them before it gets a single user.

```yaml
smoke:
  - path: /api/products
    expect_json: {count: 3, items.0.sku: "t1"}     # dotted paths, exact values
    max_ms: 500                                    # fail if the answer takes longer
  - path: /api/orders
    name: place a test order                       # label for logs and the dashboard
    method: POST
    headers: {Authorization: "Bearer ${SMOKE_TOKEN}"}  # read from the deployer's env
    body: {sku: "t1", qty: 1, test: true}          # a mapping is sent as JSON
    expect_status: 201
    expect_json: {status: "ok"}
  - {path: /, expect_text: "Welcome"}              # the body must contain this text
```

When a check fails, the deploy rolls back and says exactly why, in the CLI result, the
dashboard, the event log and the GitHub job summary:

```
smoke check FAILED on replica 1: place a test order: JSON status: expected "ok", got "error" (HTTP 201, 12 ms)
```

Try your checks against any running copy of the app (your laptop, staging, production)
before a deploy depends on them. Same rules, exit code `1` if any check fails:

```bash
$ python -m app smoke examples/hello/deploy.yaml --url http://127.0.0.1:8098
checking http://127.0.0.1:8098 with examples/hello/deploy.yaml
  PASS  health GET /health                         73 ms   HTTP 200
  PASS  smoke  say hello                           22 ms   HTTP 200, body contains "from"
2 passed, 0 failed
```

On the dashboard, the **Smoke checks** panel lists what each check expects, the last
result, and a **Run checks on live replicas now** button (needs the API token, because
checks may send POSTs). The **Deploy wrong-answer build** demo answers `/work` with HTTP
200 and `"result": "error"`: the old status-only check would have shipped it to everyone;
the sample's `expect_json` check rolls it back in about 3 seconds with 0 failed user
requests (measured locally, 10 of 10 proxy requests ok during the deploy).

![Smoke checks panel after a wrong-answer build was rolled back](docs/smoke-checks.png)

Notes: header values and request bodies are never written to logs or events. A missing
`${VAR}` fails the check with a clear message instead of sending an empty token. Only
JSON values with exact equality are supported (quote YAML strings like `"yes"` or
`"on"`, or YAML reads them as booleans). Unknown keys in a check are an error, so a typo
like `expect_stauts` no longer passes silently. Smoke checks run against each replica
directly, not through the proxy, so a POST check creates one record per replica per
attempt: point it at a test account or an idempotent endpoint.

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

## Canary releases: a slice of users first, judged on real errors and real latency

Readiness and the smoke test catch builds that are broken. They do not catch builds that
are *sometimes* broken: a race, a slow query, one bad code path. Those pass every probe
and fail real users. A canary release gives the new version a small, growing slice of
real traffic first and compares its error rate **and its p95 latency** with the version
already serving:

```yaml
# deploy.yaml
canary:
  steps: [10, 50]        # % of users on the new version, one step after another
  step_seconds: 30       # how long each step is watched
  max_error_rate: 0.05   # canary may fail at most 5 points more often than stable
  min_requests: 20       # judge only after this many canary requests
  max_p95_increase: 0.5  # canary p95 may be at most 50% slower than stable (null: off)
  latency_slack_ms: 25   # ...but gaps under 25 ms never fail it (noise on fast apps)
  max_p95_ms: 800        # optional hard ceiling on the canary's p95, like an SLO
```

```bash
python -m app deploy --version "$(git rev-parse --short HEAD)"   # canary, since the spec has one
python -m app deploy --canary      # canary with CANARY_* defaults, even without a spec section
python -m app deploy --no-canary   # plain rolling deploy
python -m app canary promote       # skip the remaining steps (or: abort)
```

How it decides:

1. New replicas start and pass readiness and the smoke test, exactly as before. The old
   replicas keep serving.
2. The proxy gives each user a bucket from 0 to 99 in a `canary_bucket` cookie. Buckets
   below the current step (say 10) go to the canary, so a user sees one version for the
   whole release and moving to 50% only adds users.
3. The proxy counts requests and errors (5xx or unreachable) per replica. The canary fails
   if its error rate goes above the stable version's rate plus `max_error_rate`. Comparing
   with stable means a shared outage (a database down for everyone) is not blamed on the
   new code.
4. The proxy also times every answer (request sent to whole body received) into a
   per-replica histogram. Once both groups have `min_requests` timed answers, the canary
   fails if its p95 is above `max(stable p95 x (1 + max_p95_increase), stable p95 +
   latency_slack_ms)`, or above `max_p95_ms` if you set one. This catches the build that
   made a query 10x slower: no errors, every probe green, just slow for every user.
5. Failure, a canary replica that dies, or `canary abort` puts the split back to 0% and
   stops the canary replicas. The stable replicas were never touched. Otherwise, after
   the last step, traffic switches fully, the same way a rolling deploy does.

Self-healing keeps running during a canary, and only one release runs at a time (a
deploy request during a canary gets HTTP 409). The dashboard shows the split, both error rates and Promote/Abort
buttons, plus a p95 column and the latency limit; its "Deploy flaky build" button ships a
sample build where 1 in 3 requests fails, and "Deploy slow build" one whose `/work`
answers correctly but 300 ms late.

**Measured** (`tests/test_zero_downtime.py`, real processes behind the real proxy, every
request a new visitor, 3 runs on 2026-12-14): that flaky build released as a canary
(25% then 50%, 6 s steps) was rolled back after 13 to 14 canary requests, and **4 to 5 of
about 1,250 requests failed during the whole deploy (0.3 to 0.4%)**. The same build as a
plain rolling deploy passed every check, went live, and then failed **33.3 to 33.4%** of
requests.

**Measured, latency** (same test file, 4 runs on 2026-12-16, SQLite and Postgres): a build
whose `/work` is 300 ms slower with **zero errors** passes readiness and the smoke test.
Released as a canary it was rolled back on p95 (canary 395 ms vs stable 5 to 9 ms, limit 30
to 34 ms) after 10 or 11 of 750 to 880 requests had reached it, and **0 requests failed**. As a plain rolling deploy the
same build went live and every request took about 0.30 s.

<p align="center"><img src="docs/latency-gate.png" alt="Dashboard after a slow build was released as a canary: 0 errors, but canary p95 395 ms against stable 8 ms and a 32 ms limit, so it was rolled back" width="85%" /></p>

<p align="center"><img src="docs/canary.png" alt="Dashboard after a flaky build was released as a canary: 2 of 5 canary requests failed (40%) against 0 of 9 on stable, so it was rolled back and v2 kept serving" width="85%" /></p>

Limits, honestly: the gate needs traffic, so on a quiet app a canary with no errors passes
on its health checks alone (and one with any error but under `min_requests` fails).
Latency is likewise only judged after `min_requests` timed answers in each group. p95 is
estimated from histogram buckets the way Prometheus does it, so it is off by at most one
bucket's width (the 300 ms build reads as 395 ms because it falls in the 300 to 400 ms
bucket); the gate compares buckets, which is what matters for pass or fail. If the deployer restarts mid-canary, the deploy is
marked interrupted and the stable version is restored; the canary replicas are left
running until you stop them.

## Prometheus metrics

The control API serves `GET /metrics` (port 8097, next to the dashboard; not on the traffic
proxy, so your own app's `/metrics` keeps working behind it). For every replica serving
right now, labelled `version`, `role` (`stable` or `canary`) and `port`:

- `deploy_proxy_requests_total` and `deploy_proxy_errors_total` (5xx or unreachable)
- `deploy_proxy_request_duration_seconds` histogram (the same one the canary gate reads)
- `deploy_replicas_healthy`, `deploy_replicas_desired`, `deploy_canary_percent`,
  `deploy_live_version_info{version=...}`

```yaml
# prometheus.yml
scrape_configs:
  - job_name: deployer
    static_configs: [{targets: ["127.0.0.1:8097"]}]
```

p95 per version, as PromQL:
`histogram_quantile(0.95, sum by (version, le) (rate(deploy_proxy_request_duration_seconds_bucket[5m])))`.
Counters belong to a replica, so they start at 0 for every new release; `rate()` handles that.

## Immutable releases and one-command rollback

Replicas used to run straight from your app folder. That hid a nasty bug, reproduced on
2026-12-15 with `examples/hello`: deploy `v1`, `git pull` a broken build, deploy `v2`
(the smoke test fails, `v2` is rolled back, `v1` keeps serving), then one `v1` replica
crashes. Self-healing restarted it **from the folder, with the broken code, still
labeled `v1`**: 3 of the next 6 requests returned 500 while the dashboard said "v1, 2/2
healthy". A reboot did the same to every replica. And there was no way back to an older
version at all.

Now each deploy copies the folder (`cwd` of `deploy.yaml`) to
`RELEASES_DIR/<timestamp>-<version>` and starts the replicas from that copy, the same idea
as Capistrano's `releases/` folders. The spec it ran with (command, env, probes) is stored
with the deployment. Self-healing, restore after a restart and rollback all start that
exact copy. Same run after the change: **6 of 6 requests returned 200** after the heal.

```yaml
# deploy.yaml (all optional, these are the defaults)
release:
  snapshot: true       # false: run from the folder in place, like before (no exact rollback)
  keep: 5              # successful releases kept on disk; older copies are deleted
  max_mb: 500          # refuse to deploy a folder bigger than this
  exclude: [.git, .data, __pycache__, "*.pyc", .venv, venv, .pytest_cache, .mypy_cache, .ruff_cache, .DS_Store]
```

A rollback is a normal deploy of the old copy: new replicas, readiness, smoke test, then
the switch, so if the old release no longer works (say the database schema moved on), it
is rolled back and what is serving keeps serving. The dashboard has a **Releases** panel
with a "Roll back here" button per release. Measured on 2026-12-15 with `examples/hello`:
each copy is 2 KB on disk, and `rollback --to v1` took 1.9 s end to end with 2 replicas.

<p align="center"><img src="docs/releases.png" alt="Releases panel: v3 serving, earlier releases v1 and v3 each with a Roll back here button" width="45%" /></p>

Limits, honestly: only what is inside the app folder is copied. Absolute paths in
`command`, a virtualenv outside the folder, or a database are not versioned. Excluded
folders (such as `.venv`) are not in the copy, so an app that needs them must not exclude
them or must live outside the folder. Deploys from before this version have no copy and
cannot be rolled back to exactly (the API says so with HTTP 409).

## Deploy from GitHub Actions (no SSH key on the runner)

Push to `main`, and the new version goes live only if it passes readiness, the smoke test
and (if configured) the canary. If it does not, the job fails with a red X and the
previous version keeps serving. The runner never needs SSH access to your server: it packs
your app folder into a `.tar.gz` and uploads it to the deployer over HTTPS with your
`DEPLOY_API_TOKEN`. The deployer unpacks it into a new release folder and rolls it out
exactly like a local deploy, so rollback, self-healing and restore work the same.

```yaml
# .github/workflows/deploy.yml in YOUR repo (full file: examples/github-actions/deploy.yml)
- uses: actions/checkout@v4
- uses: Shreyash021104/cicd-self-healing@main   # pin a tag or commit sha in real use
  with:
    url: ${{ secrets.DEPLOY_URL }}              # https://deploy.example.com
    token: ${{ secrets.DEPLOY_API_TOKEN }}
    path: .                                     # what deploy.yaml's cwd holds on the server
    # strategy: canary                          # auto (default) | rolling | canary
```

Server side, once: run the deployer with your `deploy.yaml` and a token, and put the
control API behind HTTPS (for example Caddy: `deploy.example.com { reverse_proxy
127.0.0.1:8097 }`). The command, env and probes always come from the `deploy.yaml` on the
server; the upload only replaces the code. Outputs: `status` (`deployed` or
`rolled_back`), `version` (default: the commit sha), `deploy-id`, `traffic-ok`,
`traffic-failed`. The job summary shows the result table and the deploy's event log:

```
### Deploy bad5678: ROLLED BACK
The new version was rolled back (smoke test failed). It never took all traffic; the previous version kept serving.
| Requests through the proxy during the deploy | 6 ok, 0 failed |
  code uploaded: 2 files, 2 KB, sha256 2e34cb0234db
  smoke test FAILED — critical path broken — rolling back
  rolled back — still serving abc1234
```

That is real output from a local run on 2026-12-16 with `examples/hello` (a good
upload, a broken one where `/` returns 500, then the good one again): uploads took
0.8 s and 1.7 s end to end, a client polling the proxy every 50 ms after the first
deploy got 56 of 56 responses 200, and an identical folder packs to identical bytes (same
sha256). CI runs this repo's own action against a real deployer on every PR (job
`action`), so the action in `action.yml` is tested the way you use it.

The same upload works from any CI or a laptop: `python -m app deploy --bundle . --url
https://deploy.example.com` (token from `DEPLOY_API_TOKEN`), or `python3 -m app.remote`,
which needs only the Python standard library.

Safety: uploads are refused unless the deployer has `DEPLOY_API_TOKEN` set, because an
upload is code that will run. The client refuses to send the token over plain `http` to
anything but localhost (`allow-insecure-http: true` for a private network such as
Tailscale). The server treats the archive as untrusted: Python's `data` extraction filter
refuses `..` paths and links that point outside the release folder, and the unpacked size
(`release.max_mb`) and file count (50,000) are checked before anything is written.

<p align="center"><img src="docs/upload.png" alt="Dashboard timeline after three uploads: code uploaded with its sha256, a broken upload rolled back while abc1234 kept serving, then abc1235 deployed" width="85%" /></p>

Limits, honestly: the runner must reach the control API, so it has to be published over
HTTPS (or reachable over a VPN). Dependencies are not installed on the server for you:
vendor them into the folder, or keep them outside it (a virtualenv referenced by an
absolute path in `command`). There is no tagged release of the action yet, so `@main`
moves; pin a commit sha.

## Survives restarts of the deployer itself

The deployer records the live replica set (version, port, pid, command) on every switch.
When it starts again it brings your app back on its own:

- **It was killed or crashed, your replicas kept running** (`kill -9`, an upgrade of the
  deployer): it re-attaches to them without restarting anything. A replica is adopted only
  if its pid still runs the exact command we started and it answers its health check, so
  a reused pid is never touched.
- **The replicas are gone too** (server reboot, `docker compose restart`, clean stop): it
  redeploys the last good version with the usual readiness, smoke test and rollback.
- **Some replicas survived:** they keep serving while the rest is redeployed.

Measured locally on 2026-12-10 with the sample app, time from starting the deployer to
the first 200 through the proxy: **0.39 to 0.44 s** when adopting (3 runs) and **1.38 to
1.87 s** when redeploying (3 runs). Before this, users got 503 until someone deployed by
hand. Turn it off with `RESTORE_ON_BOOT=0`.

This also fixed a real bug: leftover replicas from a killed deployer held their ports, the
next deploy reused those ports, and the leftovers answered the readiness probe for the new
version, so a deploy could report `v2 deployed` while `v1` code served users. New
replicas now only get ports nothing is listening on (`tests/test_restore.py` has the
regression test).

<p align="center"><img src="docs/restart.png" alt="Dashboard after the deployer was killed with kill -9 and restarted: it adopted 3 running replicas of v2 with no restart" width="85%" /></p>

### A crash in the middle of a deploy leaves nothing behind

Replicas run in their own session so they outlive the deployer, which is what makes
adoption possible. It also had a cost, reproduced on 2026-12-18 with `examples/hello`:
deploy `v1`, start a canary of `v2`, `kill -9` the deployer, start it again. It adopted
`v1` correctly, but the `v2` canary processes **kept running forever** (about 19 MB each
for this tiny app), on no route, invisible to the dashboard. The same happened to
replicas of any rollout the crash cut off.

Now every replica is recorded the moment it starts, before its first readiness probe, and
removed once it is switched in or stopped. On the next start, rows still on record belong
to the cut-off deploy: the deployer stops those processes, but only after proving they are
its own (the pid runs the exact command we started, with `PORT` set to the recorded port,
and is not serving), and writes what it did on that deploy's timeline:

```
control plane restarted during this deploy of v2: stopped 3 leftover replica(s)
(port 9712, 9713, 9714); users stay on the last good version
```

Same run after the change: 5 app processes before the kill, 2 after the restart (the
adopted `v1` replicas), and `/api/status` reports `"restore": {"action": "adopted",
"cleaned": 3}`. A Python exception halfway through a rollout now also stops the replicas
that rollout started. `tests/test_crash_safety.py` runs the exact repro with a real
deployer process killed with SIGKILL.

## Deploy report: what changed, what happened, how long it took

Click any deploy in the dashboard's history (or open `/#deploy=N`, or run
`python -m app report N`) to see one page with:

- **What changed since the release it replaced**: config fields from the stored spec
  (`replicas: 2 -> 3`, a new smoke check, a changed command) and code files added,
  removed and changed, compared file by file between the two release copies.
- **Every step with its time since the start**: readiness per replica, smoke results,
  canary steps and numbers, traffic during the deploy, and why it rolled back.
- **The result** and how long the whole deploy took.

Values that may be secret are never shown, only that they changed: everything under
`env`, check `headers` and check `body`. The same report is `GET /api/deploys/{id}`
(the GitHub Action already reads its `deploy` and `events` fields).

<p align="center"><img src="docs/deploy-report.png" alt="Deploy report for an interrupted canary of v2: what changed since v1 (env.GREETING changed with its value hidden, replicas 2 to 3, app.py and deploy.yaml changed) and the timeline ending in 3 leftover replicas stopped" width="70%" /></p>

## How it compares

| | This project | [kamal-proxy](https://github.com/basecamp/kamal-proxy) | [Dokku](https://dokku.com/docs/deployment/zero-downtime-deploys) |
|---|---|---|---|
| Runs | local processes, no Docker needed | Docker containers via Kamal | Docker containers, Heroku-style git push |
| Switch traffic when | all new replicas pass readiness **and** a smoke test on your critical paths | new instance answers its health check (`GET /up` by default) | checks pass; by default it waits 10 s per container |
| What a check can test | any method, headers (secrets from env), body; status, exact JSON fields, text, max time; failures name the check and the value | the health path's answer | `content` ("Content to search in http path check output"), `httpHeaders`, `timeout` ([app.json docs](https://dokku.com/docs/appendices/file-formats/app-json/)); no method, body or JSON field fields listed |
| Failed release | automatic rollback, old replicas never stopped | deploy exits non-zero, no switch | traffic moves only after checks pass |
| Canary release | % steps with a sticky per-user split, automatic rollback on error rate vs stable | percentage or allowlist "rollout" split by a `kamal-rollout` cookie; you observe and adjust it yourself (per a [third-party summary of its code](https://www.greptile.com/grepository/basecamp/kamal-proxy/docs/traffic-controls), not verified against upstream docs) | not covered in its zero-downtime docs |
| Canary latency gate | p95 vs stable (relative, with a noise floor) and an optional absolute ceiling, from the proxy's own histograms | not covered in its README | not covered in its zero-downtime docs |
| Self-healing at runtime | liveness monitor restarts dead replicas | not covered in its README | not covered in its zero-downtime docs |
| Deployer restarts | adopts running replicas, or redeploys the last good version | `kamal proxy reboot` "is going to cause a small outage on each server" ([docs](https://kamal-deploy.org/docs/commands/proxy/)) | not covered in its zero-downtime docs |
| Roll back to an earlier version | `rollback` starts any of the last `keep` releases from its own copy, through readiness and smoke test | `kamal rollback VERSION` restarts an old container still on the host; old containers are pruned after 3 days by default ([docs](https://kamal-deploy.org/docs/commands/rollback)) | not covered in its zero-downtime docs |
| Deploy from GitHub Actions | `uses: Shreyash021104/cicd-self-healing@main` uploads the code over HTTPS with a token; job fails on rollback | not checked | [`dokku/github-action`](https://github.com/dokku/github-action) does a git push over SSH; needs `ssh_private_key` "that has push access to the Dokku instance" |
| Deployer crash mid-deploy | replicas of the cut-off deploy are stopped on the next start, after proving they are ours, and the stop is logged on that deploy | not checked | not checked |
| Audit trail + dashboard | SQLite (default) or Postgres history, live timeline, per-deploy report with config and file changes | CLI | CLI |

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
history, every event and the live replica set are recorded in SQLite (or Postgres) and shown
on a live dashboard.

## The hardest decisions

### 1. Roll forward without stopping the old version → instant, safe rollback
The rollout brings up the **entire** new replica set and proves it (readiness + smoke) **before**
retiring any old replica. So a failed deploy needs no "undo": the new replicas are simply
discarded and the old ones — which never stopped — keep serving. Rollback is instant and
downtime-free because the good version was never taken offline. (This is why real Kubernetes keeps
the old ReplicaSet around during a rollout.)

### 2. Readiness gates traffic; the smoke test gates the *business path*
A replica passing its readiness probe means "it's up," not "it works." (Kubernetes `httpGet`
probes count any status from 200 to 399 as success and do not describe checking the body;
[docs](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/).)
And "it answers 200" does not mean "it gives the right answer", which is why smoke checks
can assert JSON fields and text, not just status codes. The controller models both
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

The state machine is tested with fake pods, the zero-downtime and restart claims with real
processes behind the real proxy. CI runs the suite on both Postgres and SQLite, then builds
the container and runs `scripts/container_smoke.sh` (start with no config, deploy, restart
the container, check the app came back):

```bash
python -m pytest -q                                   # SQLite, no setup
DATABASE_URL=postgres://localhost/deploydb python scripts/migrate.py && python -m pytest -q
```

Tests cover: a **successful rollout**; a **readiness failure** rolling back while the previous
version keeps serving untouched (zero downtime); a **smoke-test failure** rolling back a
healthy-but-broken build; **smoke check rules** (methods, bodies, `${VAR}` headers that never
leak into logs, JSON paths, text, time limits, a wrong-answer build that a status-only check
passes and a JSON check rolls back, the `smoke` CLI and the dashboard API); a good **rolling upgrade** switching versions and retiring old replicas;
an **initial deploy failure** leaving nothing running; **self-healing** restarting a crashed
replica back to full health; that history/events are recorded; the **proxy** (round robin,
failover, 502/503/413, header forwarding); **spec** validation; **API** auth and input
checks; **restart safety** (adopt, redeploy, partial survivors, failed restore, refusing
processes that are not ours, the port-reuse regression); **releases** (copy, exclude, size
limit, pruning only our own folders, old database upgrade, rollback API errors, and real
processes proving self-healing, restore and rollback run the recorded code); and the **end-to-end
zero-downtime** run above.

## Running locally

Requires Python 3.11+. No database server: SQLite is the default.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/devrun.py            # control plane + dashboard + traffic proxy (sample app)
open http://localhost:8097          # dashboard; the sample app is served at :8098
```

On the dashboard: **Deploy healthy build** (watch the rolling update), **Deploy broken build**
(watch readiness pass, the smoke test fail, and the automatic rollback), and **Crash a replica**
(watch the monitor self-heal it).

## The CI half (GitHub Actions)

`.github/workflows/ci.yml` runs three jobs on every push/PR:

- **build-test** — **enforced** lint (`ruff`, fails the build on violations), a
  **dependency audit** (`pip-audit`, fails on known vulnerabilities), a compile check, and the
  full test suite (including the end-to-end zero-downtime and restart tests) on a Postgres service
  container and again on SQLite. The workflow token is read-only by default.
- **docker** — builds the deployer image (control plane + proxy, non-root, SQLite in `/data`)
  from a **multi-stage `Dockerfile`**, runs the container smoke test against it, and on pushes
  to `main` publishes the tested image to the **GitHub Container Registry**
  (`ghcr.io/<repo>:latest` and `:<sha>`), with layer caching.

- **action** — starts a real deployer for `examples/hello`, then runs this repo's own
  GitHub Action (`uses: ./`) twice: a good upload must deploy, and a broken one must roll
  back, fail its step and leave the good version serving.

So the "build → test → package → publish" half of a real CI/CD pipeline is genuinely here; what's
simulated (for lack of a cluster) is the *deploy target* — handled by the controller below.

## What I'd change to make it "real Kubernetes"

- **Deploy the published image to a cluster**: the image is already built and pushed to GHCR, so
  the remaining step is a `Deployment` (rolling `maxSurge`/`maxUnavailable`, readiness/liveness
  probes) plus a CI job running `kubectl rollout status` + `kubectl rollout undo` on a failed
  smoke test — which is exactly the controller's logic, expressed against a real cluster.
- **Deploy-correlated observability**: `/metrics` now exports per-version request, error and
  latency counters; the next step is a Grafana dashboard that marks deploys on the graphs.
- **Progressive delivery on a cluster**: the canary here already gates on error rate and p95
  from real traffic; on Kubernetes the same rules map to Argo Rollouts or Flagger analysis.

## Configuration

All settings are environment variables (see `.env.example`): `DATABASE_URL` (default
SQLite at `.data/deploy.db`), `RESTORE_ON_BOOT` (1), `API_PORT`
(8097), `PROXY_PORT` (8098), `DEPLOY_SPEC`, `DRAIN_SECONDS`, `READINESS_TIMEOUT`,
`SMOKE_ATTEMPTS`, `LIVENESS_INTERVAL`, `TRAFFIC_PROBE_INTERVAL`, `RELEASES_DIR`
(`.data/releases`, `/data/releases` in Docker), the `CANARY_*` defaults for `deploy --canary`
(`CANARY_STEPS` 25,50, `CANARY_STEP_SECONDS` 10, `CANARY_MAX_ERROR_RATE` 0.05,
`CANARY_MIN_REQUESTS` 5, `CANARY_MAX_P95_INCREASE` 0.5 or `off`, `CANARY_LATENCY_SLACK_MS`
25, `CANARY_MAX_P95_MS` unset) and `DEPLOY_API_TOKEN`.
If you expose the control plane beyond localhost, set `DEPLOY_API_TOKEN`; see
[SECURITY.md](SECURITY.md).

## License

MIT
