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

**User running cost (measured 2026-12-09, local Linux, Python 3.13):** control plane 86 MB
RSS, each sample replica 48 MB, 228 MB for 3 replicas, plus a Postgres instance. No LLM or
paid API calls. So a user's cost is only the host they already run.

## Executive status

| Seat | Status (2026-12-09) | Top risk |
|---|---|---|
| CEO | Product now deploys a user's own app through one URL | No users yet; name conflict |
| CPO | `deploy.yaml` + CLI + example app shipped | Install still needs manual Postgres |
| CTO | 39 tests incl. end-to-end zero-downtime test | Single host only, no persistence of live set across control-plane restarts |
| CISO | certifi fixed, pip-audit in CI, read-only CI token, optional API token | Private vulnerability reporting disabled |
| COO | CI green, Dependabot, CHANGELOG | No compose quick start; GHCR image runs sample, not controller |
| CMO | README has comparison table and measured numbers | No LAUNCH.md, no release |
| CFO | Footprint measured | Postgres is most of the idle cost |
| GC | MIT, deps permissive | "Helm" is a CNCF project name in the same field |

## Roadmap (priority order)

1. [ ] One-command quick start: SQLite fallback, `docker compose up`, clean-machine test. (COO)
2. [ ] Container image that runs the controller and proxy, published to GHCR. (COO)
3. [ ] Canary deploys: send N% of proxy traffic to the new version and compare error rates before full switch. (CTO)
4. [ ] Restart-safe control plane: re-adopt or restart the last good version on boot. (CTO)
5. [ ] GitHub Action step `deploy` example: CI job that deploys and fails on rollback. (COO)
6. [ ] Deploy history detail page with per-deploy traffic numbers and a one-click rollback to any previous version. (CPO)
7. [ ] Smoke checks on response body (JSON field or text match), not only status. (CPO)
8. [ ] LAUNCH.md drafts per social post rules; record a new demo with a user app. (CMO)
9. [ ] Contributor kit: CODE_OF_CONDUCT, issue/PR templates, 3-5 good first issues. (COO/CMO)
10. [ ] First tagged release v1.1.0 from CHANGELOG. (COO)
11. [ ] Prometheus `/metrics` on the proxy (requests, errors, latency by version). (CTO)
12. [x] Traffic proxy + deploy spec + measured zero downtime. (CTO/CPO) 2026-12-09
13. [x] SECURITY.md, Dependabot, pip-audit, least-privilege CI token. (CISO) 2026-12-09

## Launch readiness checklist

- [x] LICENSE present (MIT, already chosen) [GC]
- [x] Repo public [CEO]
- [x] CI green on every PR [CTO/COO]
- [ ] One-command quick start on a clean machine with a free no-key path (needs Postgres today) [CPO/COO]
- [x] README as landing page: pitch, real demo (GIF + dashboard screenshot from real runs), usage, comparison with sources [CPO/CMO]
- [x] SECURITY.md, Dependabot, least-privilege CI tokens, no secrets, known vulns fixed [CISO]
- [x] Branch protection on main: CI checks only, no required reviews [CISO/COO]
- [ ] CONTRIBUTING.md (done), CODE_OF_CONDUCT.md, issue and PR templates, 3-5 good first issues [COO/CMO]
- [ ] Semver tagged GitHub release with CHANGELOG.md (CHANGELOG done) [COO]
- [ ] Package or container publishing workflow with exact steps for Shreyash (GHCR workflow exists but ships the sample service) [COO]
- [x] Cost and business model section with measured numbers [CFO]
- [ ] Repo description, homepage and topics (description and topics set; no homepage) [CMO]
- [ ] LAUNCH.md drafted per social post rules [CMO]

**Status: 7 of 13. Not launch ready.**

## Open decisions for Shreyash

1. **Product name.** "Helm" is the name of a CNCF graduated project (the Kubernetes package
   manager). Keep, or pick a new name? New files already avoid the name.
2. **Private vulnerability reporting.** Turn it on in Settings, Code security, so SECURITY.md's
   preferred route works.
3. **First release and launch timing.**

## Sources

- kamal-proxy README: https://github.com/basecamp/kamal-proxy (read 2026-12-09)
- Dokku zero-downtime deploys: https://dokku.com/docs/deployment/zero-downtime-deploys (read 2026-12-09)
- CNCF Helm graduation: https://www.cncf.io/announcements/2020/04/30/cloud-native-computing-foundation-announces-helm-graduation/
- RFC 9110 section 7.6.1 (hop-by-hop headers): https://www.rfc-editor.org/rfc/rfc9110#section-7.6.1
- pip-audit result for certifi: PYSEC-2026-4320, run locally 2026-12-09

## Decision Log

- **2026-12-09** Shreyash approved running this repo without required PR approvals
  (approving review count 0) while keeping the required CI status checks (`build-test`, `docker`).
- **2026-12-09 14:10** First meeting ([minutes](meetings/2026-12-09-1410.md)). Shipped deploy
  spec + traffic proxy + measured zero downtime (0 failed of about 1,500 requests). COO/CFO
  wanted SQLite + compose first; that is next. Name conflict with Helm sent to Shreyash.
