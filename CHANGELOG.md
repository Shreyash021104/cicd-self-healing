# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- **Replicas left running after a deployer crash mid-deploy.** Replicas of a rollout or
  canary that a `kill -9` (or a crash) cut off kept running forever, untracked. Every
  replica is now recorded in a new `started_replicas` table when it starts; on the next
  start the deployer stops the leftovers (only after checking pid, command and `PORT`)
  and logs it on the cut-off deploy. `restore` in `/api/status` gains a `cleaned` count.
  Old replicas draining after a switch, and self-healing replacements, are covered too.
- An exception halfway through a rollout now stops the replicas that rollout started.

### Added
- **Deploy report**: `GET /api/deploys/{id}` now also returns `previous` (the release it
  replaced), `changes.spec` (field-level config changes; values under `env`, check
  `headers` and `body` are hidden), `changes.files` (files added, removed and changed
  between the two release copies), `duration_s` and a `timeline` with seconds since
  start. Dashboard: click a deploy in the history (or open `/#deploy=N`). CLI:
  `python -m app report N [--json]`.
- **Smoke checks that test what users do**: each check in `smoke:` can now set `method`,
  `headers` (with `${VAR}` read from the deployer's environment, never logged), `body`
  (a mapping or list is sent as JSON), `expect_json` (dotted paths such as `items.0.id`
  with exact values), `expect_text`, `max_ms`, `timeout` and a `name`. A failed check
  rolls the deploy back and the event log, deploy note, dashboard and GitHub job summary
  say which check failed on which replica and why, for example
  `JSON status: expected "ok", got "error" (HTTP 201, 12 ms)`.
- `python -m app smoke [deploy.yaml] --url URL [--json]`: run a spec's health and smoke
  checks against any running copy of the app with the same rules a deploy uses; exits 1
  if one fails.
- Dashboard **Smoke checks** panel (what each check expects, the last result, and "Run
  checks on live replicas now"), backed by `POST /api/smoke` (token required) and a new
  `smoke` section in `/api/status`. New "Deploy wrong-answer build" demo: HTTP 200 with
  the wrong JSON, which a status-only check ships and the sample's JSON check rolls back.
- `CODE_OF_CONDUCT.md`.
- **Canary latency gate**: the traffic proxy now times every answer into a per-replica
  histogram, and a canary fails if its p95 is more than `max_p95_increase` (default 0.5,
  so 50%) slower than stable's, ignoring gaps under `latency_slack_ms` (25), or above an
  optional `max_p95_ms` ceiling. Judged only after `min_requests` timed answers per group.
  New `canary:` fields in `deploy.yaml`; `CANARY_MAX_P95_INCREASE`, `CANARY_LATENCY_SLACK_MS`
  and `CANARY_MAX_P95_MS` for `deploy --canary`. The dashboard shows p95 for both groups and
  the limit, the event log and the GitHub job summary show the p95 comparison, and the
  dashboard has a "Deploy slow build" demo (300 ms slower, no errors).
- **Prometheus `/metrics`** on the control API: per-replica requests, errors and a latency
  histogram labelled by version and role (stable or canary), plus replica, canary and live
  version gauges.
- **Deploy from GitHub Actions**: `action.yml` (use it as
  `Shreyash021104/cicd-self-healing@<sha>`) packs the app folder, uploads it to the
  deployer over HTTPS with `DEPLOY_API_TOKEN`, waits for the rollout and fails the job if
  it rolled back. Outputs `status`, `version`, `deploy-id`, `traffic-ok`,
  `traffic-failed`, plus a job summary with the event log. No SSH key, no `pip install`
  on the runner. New `POST /api/deploy/bundle` (needs a configured token; safe tar
  extraction with size and file-count limits), `GET /api/deploys/{id}` (one deploy and
  its events), `python -m app deploy --bundle DIR` and the stdlib-only client
  `python -m app.remote`. CI job `action` runs the action against a real deployer.
  Example workflow in `examples/github-actions/deploy.yml`.
- **Immutable releases and rollback**: every deploy copies the app folder into
  `RELEASES_DIR/<timestamp>-<version>` and runs from the copy; the spec it ran with is
  stored with the deployment. `python -m app releases` lists them, `python -m app
  rollback [--to VERSION | --id N]` (and `POST /api/rollback`, and a "Roll back here"
  button in the new dashboard Releases panel) starts an earlier release again through
  readiness and the smoke test. `release:` in `deploy.yaml` sets `keep` (5), `exclude`,
  `max_mb` (500) or `snapshot: false`. The container smoke test in CI now rolls back too.
- **Canary releases**: `canary:` in `deploy.yaml` or `deploy --canary` sends a growing
  slice of users (default steps 10% then 50%) to the new version after it passes the
  smoke test. The proxy splits by a sticky `canary_bucket` cookie and counts requests and
  errors per replica; the canary is rolled back if its error rate exceeds the stable
  version's by more than `max_error_rate`, if a canary replica dies, or on
  `python -m app canary abort`. `canary promote` skips the remaining steps. Dashboard
  panel with the live split, both error rates and Promote/Abort buttons.
- "Deploy flaky build" demo (1 in 3 requests fail; passes readiness and the smoke test).
- Deployment history shows how each version was released (rolling, canary, restore).

### Fixed
- Self-healing and restore after a restart started replicas from the app folder as it
  was at that moment, so after a rolled-back deploy (or any edit) a "v1" replica could
  run the broken new code. They now start the recorded release.
- The proxy merged repeated response headers such as several `Set-Cookie` lines into one
  comma-joined line, which broke cookies. They are now forwarded separately.

### Changed
- Unknown keys in a `health` or `smoke` check are now an error instead of being ignored,
  so a typo such as `expect_stauts` is reported by `validate` and at deploy time.
- The built-in sample's smoke check now also expects `"result": "ok"` from `/work`.
- The dashboard's traffic trickle uses the first GET smoke check without headers (or the
  health path), so it never replays a POST check.
- Health checks wait up to 1 s as before; smoke checks wait up to `timeout` (default 2 s).
- Canary releases that already have a `canary:` section are now also judged on latency
  (on by default). Set `max_p95_increase: null` to keep the old errors-only behaviour.
- `python -m app deploy` waits up to 600 s by default (was 120 s), to cover canaries.
- Only one deploy runs at a time; a deploy request during a canary gets HTTP 409.
- **Restart-safe deployer**: the live replica set is recorded on every switch. On start
  the deployer adopts replicas that are still running (verified by pid, exact command and
  health check) or redeploys the last good version; partial survivors keep serving during
  the redeploy. Status and dashboard show what happened. `RESTORE_ON_BOOT=0` disables it.
- **Zero-setup storage**: SQLite is the default (`.data/deploy.db`); Postgres still works
  via `DATABASE_URL`. CI runs the full suite on both.
- **One-command quick start**: `compose.yaml` and a new image that runs the deployer
  itself (non-root, ports published on 127.0.0.1, history in a volume). CI runs
  `scripts/container_smoke.sh` on the built image before publishing it.
- Startup warning when the control API listens on a non-loopback address without a token.
- Issue and pull request templates.
- **Traffic proxy** (`app/proxy.py`, port 8098): one address for your users that
  round-robins over the live replica set and switches atomically only after a new
  version passes readiness and the smoke test. Retries on a refused connection;
  retries idempotent requests if a replica dies mid-response.
- **Deploy your own app** with a `deploy.yaml` spec (command, replicas, env, health
  and smoke paths). Re-read on every deploy. See `examples/hello`.
- **CLI**: `python -m app deploy --version <sha>` (exit code 1 on rollback, 2 on a
  bad request, so CI fails visibly) and `python -m app validate deploy.yaml`.
- **Connection draining**: retired replicas keep serving for `DRAIN_SECONDS`.
- **Traffic probe** on the dashboard: counts real requests sent through the proxy
  and logs "N ok, M failed" for every deploy.
- Optional `DEPLOY_API_TOKEN` bearer auth for mutating endpoints.
- End-to-end zero-downtime test: about 1,500 requests through an upgrade, a
  rolled-back release and a crash, 0 failed.
- `SECURITY.md`, Dependabot, `pip-audit` in CI, least-privilege CI token.

### Changed
- The GHCR image now runs the deployer (`python -m app api`), not the sample service.

### Fixed
- After the deployer was killed, leftover replicas held their ports and answered the
  readiness probe for the next deploy, which could report a new version while old code
  served users. New replicas now only get free ports.
- Deploys cut off by a restart are marked `interrupted` instead of staying `deploying`.
- `certifi` 2026.7.22 had a known vulnerability (PYSEC-2026-4320); bumped to 2026.10.18.
- Self-healing now takes a dead replica out of rotation before restarting it.

## [1.0.0] - 2026-12-08

### Added
- Rolling updates gated on readiness probes, post-deploy smoke test, automatic
  rollback, liveness-based self-healing, Postgres audit trail, live dashboard,
  GitHub Actions CI with GHCR image publishing.
