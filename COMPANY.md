# COMPANY.md: cicd-self-healing

The operating document for this project, run as its own small company. Updated after every
leadership meeting (see `meetings/`). Written and maintained by Claude for Shreyash Patange.

## Product

**Name:** shown as "Helm" in the README and dashboard; the repo is `cicd-self-healing`.
Renaming is an open decision for Shreyash (see Open decisions).

**Pitch:** Zero-downtime deploys for any HTTP app on one machine: a readiness gate, a smoke
test on your critical path, canary releases judged on real error rates, automatic rollback,
one-command rollback to any recent release, a canary gate on errors and p95 latency,
self-healing, Prometheus metrics, and a GitHub Action that deploys
on every push, with a dashboard that shows the number of failed requests (it should be 0).

**Problem:** Small apps on a single server are usually deployed with "stop, pull, start",
which drops requests and ships broken builds. Kubernetes fixes this but is heavy for one box.

**Target user:** a developer running a small web app or side project on one VPS or a home
server, and students who want to understand how rolling deploys actually work.

## Competitors

| Product | What it does | How we differ |
|---|---|---|
| [kamal-proxy](https://github.com/basecamp/kamal-proxy) (MIT) | "a tiny HTTP proxy, designed to make it easy to coordinate zero-downtime deployments"; health checks `GET /up` once per second, routes new traffic once healthy, waits for the old instance to drain | Needs Docker and Kamal; health check only. We add a smoke test on business paths, auto-rollback, runtime self-healing, and run plain processes. |
| [Dokku](https://dokku.com/docs/deployment/zero-downtime-deploys) | Heroku-style PaaS; by default waits 10 s per container before switching; app.json healthchecks; old containers retire after a 60 s grace period | Full PaaS with Docker and buildpacks. We are much smaller and readable in one sitting. |
| [Kamal](https://kamal-deploy.org/docs/commands/rollback) rollback | `kamal rollback VERSION` restarts an old container still on the host, "Nothing needs to be downloaded"; old containers "pruned after 3 days" | Same idea without Docker: a copy of the app folder per release, kept by count (`keep`, default 5), started through readiness and smoke test. |
| [Argo Rollouts](https://argo-rollouts.readthedocs.io/en/stable/features/analysis) | Kubernetes progressive delivery; a failed analysis "causes the Rollout to abort, setting the canary weight back to zero" | Needs a cluster and a metrics provider. We do the same gate on one box with counters from our own proxy. |
| [Flagger](https://fluxcd.io/flagger/usage/metrics) | Kubernetes canaries with two builtin checks, "HTTP request success rate and duration" (P99 in ms, example max 500) | Needs a cluster, a mesh or ingress and Prometheus. We judge errors and p95 (relative to stable, or an absolute ceiling) from our own proxy's histograms, no Prometheus needed. |
| [dokku/github-action](https://github.com/dokku/github-action) | Deploys from GitHub Actions by git push over SSH; requires `ssh_private_key` "that has push access to the Dokku instance" | Our Action uploads the folder over HTTPS with an API token; no SSH key on the runner, job fails if the release rolled back, summary shows the event log. |
| [Helm](https://www.cncf.io/announcements/2020/04/30/cloud-native-computing-foundation-announces-helm-graduation/) + Kubernetes | Package manager and rollouts on a cluster | Requires a cluster. Also the source of our naming conflict. |

## Business model

Open source (MIT), free. No paid tier planned. Value to Shreyash: portfolio and learning
credibility; possible later paid support or a hosted dashboard, not planned.

**User running cost (measured 2026-12-10, local Linux, Python 3.13):** control plane 70 MB
RSS, 3 sample replicas 143 MB total. Storage is now SQLite by default: a 148 KB file after a
few deploys, no extra service. The old requirement, an idle Postgres, was about 82 MB RSS
across its processes for a 7.8 MB database. No LLM or paid API calls, so a user's cost is
only the host they already run. (2026-12-09 numbers: 86 MB control plane, 48 MB per replica.)

**Disk for release copies (measured 2026-12-15):** 2 KB per release for `examples/hello`.
A real app costs its folder size times `keep` (default 5), minus excluded folders;
`max_mb` (default 500) refuses a deploy before it can fill the disk.

## Executive status

| Seat | Status (2026-12-16 22:10) | Top risk |
|---|---|---|
| CEO | Canary now checks errors and latency, like Flagger's two builtins | No users yet; name conflict |
| CPO | Dashboard shows p95 for both groups and the limit; "Deploy slow build" demo | Smoke checks still look at status codes only |
| CTO | 136 tests on SQLite and Postgres; latency gate tested with real processes | p95 is a bucket estimate (error up to one bucket width) |
| CISO | `/metrics` read-only like `/api/status`, labels escaped, documented | Private vulnerability reporting still off |
| COO | No new services, no new dependencies | `@main` moves: no tagged release to pin |
| CMO | `/metrics` works with existing Prometheus/Grafana; README has measured latency numbers | Launch blocked on name and release |
| CFO | Retired replicas' counters are dropped, memory stays flat | Big app folders times `keep` on a small VPS disk |
| GC | No new dependencies, no code copied | "Helm" is a CNCF project name in the same field |

## Roadmap (priority order)

1. [ ] Smoke checks on response body (JSON field or text match), not only status. (CPO) Next.
2. [ ] Per-deploy detail page: events, traffic numbers, canary p95 and the spec diff against the previous release. (CPO)
3. [ ] Preview the server-side requirements of an upload: `validate --bundle` that dry-runs extraction and the spec. (CPO)
4. [ ] Grafana dashboard JSON for `/metrics` with deploy annotations. (CMO/CTO)
5. [ ] Per-path latency rules in the canary (for example only `/api/*`). (CTO)
6. [ ] Clean up canary replicas left by a deployer that died mid-canary. (CTO)
7. [ ] Contributor kit: CODE_OF_CONDUCT and 3-5 good first issues (templates done). (COO/CMO)
8. [ ] First tagged release v1.1.0 from CHANGELOG. (COO)
9. [ ] Multi-runtime images (Node, Go) or docs for building FROM the deployer image. (COO)
10. [ ] Research DevOps/SRE awesome-lists and verify awesome-selfhosted criteria. (CMO)
11. [x] Canary latency gate (p95 vs stable, slack floor, optional ceiling) + Prometheus `/metrics` + slow-build demo. (CTO/CPO/CMO) 2026-12-16 22:10
12. [x] Deploy from GitHub Actions: `action.yml`, `POST /api/deploy/bundle`, job summary and outputs, `deploy --bundle`, CI job running the action. (COO/CTO/CISO) 2026-12-16
13. [x] Immutable releases + rollback (API, CLI, dashboard); self-healing and restore run the recorded release. (CTO/CPO) 2026-12-15
14. [x] Canary releases: sticky split, error-rate gate vs stable, promote/abort, dashboard panel; LAUNCH.md drafts; Set-Cookie fix. (CPO/CTO/CMO) 2026-12-14
15. [x] One-command quick start: SQLite default, `compose.yaml`, deployer image smoke-tested in CI. (COO) 2026-12-10
16. [x] Restart-safe control plane: adopt or redeploy on boot; port-reuse bug fixed. (CTO) 2026-12-10
17. [x] Traffic proxy + deploy spec + measured zero downtime. (CTO/CPO) 2026-12-09
18. [x] SECURITY.md, Dependabot, pip-audit, least-privilege CI token. (CISO) 2026-12-09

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
- [x] LAUNCH.md drafted per social post rules (2026-12-14) [CMO]

**Status: 10 of 13. Not launch ready.**

## Open decisions for Shreyash

1. **Product name.** "Helm" is the name of a CNCF graduated project (the Kubernetes package
   manager). Keep, or pick a new name? New files already avoid the name.
2. **Private vulnerability reporting.** Turn it on in Settings, Code security, so SECURITY.md's
   preferred route works.
3. **GHCR package visibility.** After this PR merges, the `docker` job publishes
   `ghcr.io/shreyash021104/cicd-self-healing`. New packages start private; make it public
   in the package's settings so `docker pull` works without a login.
4. **First release and launch timing.** LAUNCH.md has drafts to rewrite in your own words.
   Tagging v1.1.0 also lets users pin the GitHub Action (`@v1.1.0`) instead of `@main`.
5. **GitHub Marketplace listing for the action** (optional). `action.yml` has the name,
   description and branding the Marketplace needs; publishing is done from a release and
   requires your account to accept the Marketplace agreement.

## Sources

- kamal-proxy README: https://github.com/basecamp/kamal-proxy (read 2026-12-09)
- Dokku zero-downtime deploys: https://dokku.com/docs/deployment/zero-downtime-deploys (read 2026-12-09)
- CNCF Helm graduation: https://www.cncf.io/announcements/2020/04/30/cloud-native-computing-foundation-announces-helm-graduation/
- RFC 9110 section 7.6.1 (hop-by-hop headers): https://www.rfc-editor.org/rfc/rfc9110#section-7.6.1
- Kamal proxy command docs: `kamal proxy reboot` "is going to cause a small outage on each server": https://kamal-deploy.org/docs/commands/proxy/ (read 2026-12-10)
- PM2 startup docs, "keep your process list intact across expected or unexpected machine restarts" via `pm2 save` / `pm2 resurrect`: https://pm2.keymetrics.io/docs/usage/startup/ (read 2026-12-10). Users of process managers expect restore after reboot.
- kamal-proxy README has no mention of persisted routing state; not verified either way: https://github.com/basecamp/kamal-proxy (read 2026-12-10)
- Argo Rollouts analysis docs, failed analysis aborts and sets canary weight to zero: https://argo-rollouts.readthedocs.io/en/stable/features/analysis (read 2026-12-14)
- kamal-proxy traffic controls, third-party summary of its code (not upstream docs): rollout split by `kamal-rollout` cookie, "Observe the rollout and adjust the split as needed": https://www.greptile.com/grepository/basecamp/kamal-proxy/docs/traffic-controls (read 2026-12-14)
- Gateway API traffic splitting, "`weight` indicates a proportional split of traffic": https://gateway-api.sigs.k8s.io/guides/traffic-splitting/ (read 2026-12-14)
- Show HN guidelines: https://news.ycombinator.com/showhn.html (read 2026-12-14)
- r/selfhosted rules via mirror https://axebps-redlib.hf.space/r/selfhosted/wiki/rules (read 2026-12-14, date of copy unknown)
- r/devops weekly self-promotion thread via mirror https://r.datuan.dev/r/devops (read 2026-12-14; live rules page not read)
- Kamal rollback docs: rollback to "a previous image", "Nothing needs to be downloaded from the registry", old containers "pruned after 3 days": https://kamal-deploy.org/docs/commands/rollback (stored copy of the Kamal 2.12.0 docs, read 2026-12-15)
- Capistrano configuration, `:keep_releases` default 5, "The last `n` releases are kept for possible rollbacks": https://capistranorb.com/documentation/getting-started/configuration/ (read 2026-12-15)
- Capistrano structure, "`current` is a symlink pointing to the latest release": https://capistranorb.com/documentation/getting-started/structure (read 2026-12-15)
- dokku/github-action README, required inputs `git_remote_url` (SSH format) and `ssh_private_key` "that has push access to the Dokku instance": https://github.com/dokku/github-action (stored copy 2026-10-20, read 2026-12-16)
- Dokku GitHub Actions docs, example step "Push to dokku" with `ssh_private_key`: https://dokku.com/docs/deployment/continuous-integration/github-actions/ (read 2026-12-16)
- Python tarfile docs, `data` filter "disallows some dangerous features such as links to absolute paths or paths outside of the destination"; default filter since 3.14: https://docs.python.org/3/library/tarfile.html (read 2026-12-16)
- GitHub workflow commands, job summary via `GITHUB_STEP_SUMMARY`, outputs via `GITHUB_OUTPUT`: https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands (stored copy 2026-11-01, read 2026-12-16; the 1 MiB per-step summary limit was not verified against the page text)
- Flagger metrics docs, builtin checks "HTTP request success rate and duration", duration is "maximum req duration P99" in "milliseconds", example `thresholdRange: max: 500`: https://fluxcd.io/flagger/usage/metrics (read 2026-12-16)
- Prometheus histograms and summaries, `histogram_quantile()` "applies linear interpolation"; "Error is limited in the dimension of observed values by the width of the relevant bucket": https://next.prometheus.io/docs/practices/histograms/ (mirror of the Prometheus docs, read 2026-12-16; the page predates native histograms)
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
- **2026-12-14 22:10** Third meeting ([minutes](meetings/2026-12-14-2210.md)). Shipped
  canary releases with an error-rate gate vs stable: a flaky build failed 0.3% of requests
  as a canary vs 33% as a plain rolling deploy. COO wanted the GitHub Action deploy step
  first; it is next. Bundled LAUNCH.md drafts and a Set-Cookie forwarding fix.
- **2026-12-15 14:10** Fourth meeting ([minutes](meetings/2026-12-15-1410.md)). Found that
  self-healing after a rolled-back deploy restarted "v1" with the broken new code (3 of 6
  requests 500). Shipped immutable per-release copies plus rollback (API, CLI, dashboard).
  COO wanted the GitHub Action deploy step; it is next.
- **2026-12-16 06:10** Fifth meeting ([minutes](meetings/2026-12-16-0610.md)). CI could not
  deploy: the server only ever copied its own folder. Shipped a GitHub Action that uploads
  the code over HTTPS (no SSH key), fails the job on rollback and writes a job summary.
  CTO wanted the canary latency gate; it is next. CISO made a configured token mandatory.
- **2026-12-16 22:10** Sixth meeting ([minutes](meetings/2026-12-16-2210.md)). A build
  that is 300 ms slower with zero errors passed every check. Shipped a canary p95 gate
  (on by default, relative to stable with a 25 ms floor) plus Prometheus `/metrics`.
  COO wanted a tagged release (Shreyash's call); CTO moved to default-on after debate.
