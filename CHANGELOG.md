# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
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
