# COMPANY.md: cicd-self-healing

The operating document for this project, run as its own small company. Updated after every
leadership meeting (see `meetings/`). Written and maintained by Claude for Shreyash Patange.

## Product

**Name:** shown as "Helm" in the README and dashboard; the repo is `cicd-self-healing`.
Renaming is an open decision for Shreyash (see Open decisions).

**Pitch:** Zero-downtime deploys for any HTTP app on one machine: a readiness gate, a smoke
test on your critical path, automatic rollback, and self-healing, with a dashboard that shows
the number of failed requests (it should be 0).

**Problem:** Small apps on a single server are usually deployed with "stop, pull, start",
which drops requests and ships broken builds. Kubernetes fixes this but is heavy for one box.

**Target user:** a developer running a small web app or side project on one VPS or a home
server, and students who want to understand how rolling deploys actually work.

## Competitors

| Product | What it does | How we differ |
|---|---|---|
| [kamal-proxy](https://github.com/basecamp/kamal-proxy) (MIT) | "a tiny HTTP proxy, designed to make it easy to coordinate zero-downtime deployments"; health checks `GET /up` once per second, routes new traffic once healthy, waits for the old instance to drain | Needs Docker and Kamal; health check only. We add a smoke test on business paths, auto-rollback, runtime self-healing, and run plain processes. |
| [Dokku](https://dokku.com/docs/deployment/zero-downtime-deploys) | Heroku-style PaaS; by default waits 10 s per container before switching; app.json healthchecks; old containers retire after a 60 s grace period | Full PaaS with Docker and buildpacks. We are much smaller and readable in one sitting. |
| [Helm](https://www.cncf.io/announcements/2020/04/30/cloud-native-computing-foundation-announces-helm-graduation/) + Kubernetes | Package manager and rollouts on a cluster | Requires a cluster. Also the source of our naming conflict. |

## Business model

Open source (MIT), free. No paid tier planned. Value to Shreyash: portfolio and learning
credibility; possible later paid support or a hosted dashboard, not planned.

**User running cost (measured 2026-12-10, local Linux, Python 3.13):** control plane 70 MB
RSS, 3 sample replicas 143 MB total. Storage is now SQLite by default: a 148 KB file after a
few deploys, no extra service. The old requirement, an idle Postgres, was about 82 MB RSS
across its processes for a 7.8 MB database. No LLM or paid API calls, so a user's cost is
only the host they already run. (2026-12-09 numbers: 86 MB control plane, 48 MB per replica.)

## Executive status

| Seat | Status (2026-12-10) | Top risk |
|---|---|---|
| CEO | Deploys survive deployer crashes and reboots; one-command start | No users yet; name conflict |
| CPO | `docker compose up` or `python -m app api`, no database to install | No canary deploys yet |
| CTO | 65 tests on SQLite and Postgres; port-reuse wrong-version bug fixed | Single host; adoption needs Linux `/proc` (elsewhere it redeploys) |
| CISO | Non-root image, loopback-only compose ports, exposure warning | Private vulnerability reporting still disabled |
| COO | Image runs the deployer, smoke-tested in CI before publishing | GHCR package visibility not yet public; no tagged release |
| CMO | README has restart section with measured numbers and screenshot | No LAUNCH.md yet |
| CFO | Postgres no longer needed; footprint re-measured | None new |
| GC | No new dependencies (sqlite3 is stdlib) | "Helm" is a CNCF project name in the same field |

## Roadmap (priority order)

1. [ ] Canary deploys: send N% of proxy traffic to the new version and compare error rates before full switch. (CPO/CTO)
2. [ ] GitHub Action step `deploy` example: CI job that deploys and fails on rollback. (COO)
3. [ ] Deploy history detail page with per-deploy traffic numbers and one-click rollback to any previous version. (CPO)
4. [ ] Smoke checks on response body (JSON field or text match), not only status. (CPO)
5. [ ] Prometheus `/metrics` on the proxy (requests, errors, latency by version). (CTO)
6. [ ] LAUNCH.md drafts per social post rules; record a new demo with a user app and a restart. (CMO)
7. [ ] Contributor kit: CODE_OF_CONDUCT and 3-5 good first issues (templates done). (COO/CMO)
8. [ ] First tagged release v1.1.0 from CHANGELOG. (COO)
9. [ ] Multi-runtime images (Node, Go) or docs for building FROM the deployer image. (COO)
10. [x] One-command quick start: SQLite default, `compose.yaml`, deployer image smoke-tested in CI. (COO) 2026-12-10
11. [x] Restart-safe control plane: adopt or redeploy on boot; port-reuse bug fixed. (CTO) 2026-12-10
12. [x] Traffic proxy + deploy spec + measured zero downtime. (CTO/CPO) 2026-12-09
13. [x] SECURITY.md, Dependabot, pip-audit, least-privilege CI token. (CISO) 2026-12-09

## Launch readiness checklist

- [x] LICENSE present (MIT, already chosen) [GC]
- [x] Repo public [CEO]
- [x] CI green on every PR [CTO/COO]
- [x] One-command quick start on a clean machine with a free no-key path (`docker compose up`, SQLite, container smoke test in CI) [CPO/COO]
- [x] README as landing page: pitch, real demo (GIF + dashboard screenshot from real runs), usage, comparison with sources [CPO/CMO]
- [x] SECURITY.md, Dependabot, least-privilege CI tokens, no secrets, known vulns fixed [CISO]
- [x] Branch protection on main: CI checks only, no required reviews [CISO/COO]
- [ ] CONTRIBUTING.md (done), CODE_OF_CONDUCT.md, issue and PR templates (done), 3-5 good first issues [COO/CMO]
- [ ] Semver tagged GitHub release with CHANGELOG.md (CHANGELOG done) [COO]
- [x] Package or container publishing workflow with exact steps for Shreyash (GHCR image of the deployer, tested before push; Shreyash: set package visibility to public) [COO]
- [x] Cost and business model section with measured numbers [CFO]
- [ ] Repo description, homepage and topics (description and topics set; no homepage) [CMO]
- [ ] LAUNCH.md drafted per social post rules [CMO]

**Status: 9 of 13. Not launch ready.**

## Open decisions for Shreyash

1. **Product name.** "Helm" is the name of a CNCF graduated project (the Kubernetes package
   manager). Keep, or pick a new name? New files already avoid the name.
2. **Private vulnerability reporting.** Turn it on in Settings, Code security, so SECURITY.md's
   preferred route works.
3. **GHCR package visibility.** After this PR merges, the `docker` job publishes
   `ghcr.io/shreyash021104/cicd-self-healing`. New packages start private; make it public
   in the package's settings so `docker pull` works without a login.
4. **First release and launch timing.**

## Sources

- kamal-proxy README: https://github.com/basecamp/kamal-proxy (read 2026-12-09)
- Dokku zero-downtime deploys: https://dokku.com/docs/deployment/zero-downtime-deploys (read 2026-12-09)
- CNCF Helm graduation: https://www.cncf.io/announcements/2020/04/30/cloud-native-computing-foundation-announces-helm-graduation/
- RFC 9110 section 7.6.1 (hop-by-hop headers): https://www.rfc-editor.org/rfc/rfc9110#section-7.6.1
- Kamal proxy command docs: `kamal proxy reboot` "is going to cause a small outage on each server": https://kamal-deploy.org/docs/commands/proxy/ (read 2026-12-10)
- PM2 startup docs, "keep your process list intact across expected or unexpected machine restarts" via `pm2 save` / `pm2 resurrect`: https://pm2.keymetrics.io/docs/usage/startup/ (read 2026-12-10). Users of process managers expect restore after reboot.
- kamal-proxy README has no mention of persisted routing state; not verified either way: https://github.com/basecamp/kamal-proxy (read 2026-12-10)
- pip-audit result for certifi: PYSEC-2026-4320, run locally 2026-12-09

## Decision Log

- **2026-12-09** Shreyash approved running this repo without required PR approvals
  (approving review count 0) while keeping the required CI status checks (`build-test`, `docker`).
- **2026-12-09 14:10** First meeting ([minutes](meetings/2026-12-09-1410.md)). Shipped deploy
  spec + traffic proxy + measured zero downtime (0 failed of about 1,500 requests). COO/CFO
  wanted SQLite + compose first; that is next. Name conflict with Helm sent to Shreyash.
- **2026-12-10 06:10** Second meeting ([minutes](meetings/2026-12-10-0610.md)). Found that
  after a deployer crash a deploy could report a new version while old code served users.
  Shipped restart safety (adopt or redeploy) plus SQLite default, compose and a CI-tested
  deployer image. CPO wanted canary first; it is next.
