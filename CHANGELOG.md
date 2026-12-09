# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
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

### Fixed
- `certifi` 2026.7.22 had a known vulnerability (PYSEC-2026-4320); bumped to 2026.10.18.
- Self-healing now takes a dead replica out of rotation before restarting it.

## [1.0.0] - 2026-12-08

### Added
- Rolling updates gated on readiness probes, post-deploy smoke test, automatic
  rollback, liveness-based self-healing, Postgres audit trail, live dashboard,
  GitHub Actions CI with GHCR image publishing.
