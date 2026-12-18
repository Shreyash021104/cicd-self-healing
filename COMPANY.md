# COMPANY.md: cicd-self-healing

The operating document for this project, run as its own small company. Updated after every
leadership meeting (see `meetings/`). Written and maintained by Claude for Shreyash Patange.

## Product

**Name:** shown as "Helm" in the README and dashboard; the repo is `cicd-self-healing`.
Renaming is an open decision for Shreyash (see Open decisions).

**Pitch:** Zero-downtime deploys for any HTTP app on one machine: a readiness gate, smoke
checks that test real user actions (method, body, JSON fields, text, time) and explain
failures, canary releases judged on real error rates, automatic rollback,
one-command rollback to any recent release, clean recovery from a deployer crash mid-deploy,
a per-deploy report of what changed, a canary gate on errors and p95 latency,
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
| [Dokku](https://dokku.com/docs/deployment/zero-downtime-deploys) | Heroku-style PaaS; by default waits 10 s per container before switching; app.json healthchecks with `content` (text search), `httpHeaders`, `timeout`; old containers retire after a 60 s grace period | Full PaaS with Docker and buildpacks. We are much smaller and readable in one sitting; our checks also send a method and body and compare JSON fields. |
| [Kamal](https://kamal-deploy.org/docs/commands/rollback) rollback | `kamal rollback VERSION` restarts an old container still on the host, "Nothing needs to be downloaded"; old containers "pruned after 3 days" | Same idea without Docker: a copy of the app folder per release, kept by count (`keep`, default 5), started through readiness and smoke test. |
| [Argo Rollouts](https://argo-rollouts.readthedocs.io/en/stable/features/analysis) | Kubernetes progressive delivery; a failed analysis "causes the Rollout to abort, setting the canary weight back to zero" | Needs a cluster and a metrics provider. We do the same gate on one box with counters from our own proxy. |
| [Flagger](https://fluxcd.io/flagger/usage/metrics) | Kubernetes canaries with two builtin checks, "HTTP request success rate and duration" (P99 in ms, example max 500) | Needs a cluster, a mesh or ingress and Prometheus. We judge errors and p95 (relative to stable, or an absolute ceiling) from our own proxy's histograms, no Prometheus needed. |
| [Coolify](https://coolify.io/docs/applications/configuration/health-checks) health checks | HTTP check with method (`GET`, `HEAD`, `POST`, `OPTIONS`), "Expected code" and "Expected response text" | No request headers or JSON field checks in its docs. We add headers with env secrets, a body, exact JSON fields, a time limit and named failure reasons. |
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

| Seat | Status (2026-12-18 06:10) | Top risk |
|---|---|---|
| CEO | Crash mid-deploy now leaves nothing behind; every deploy has a report | No users yet; name conflict |
| CPO | Report: config and file changes since the previous release, timed steps | Smoke checks cannot chain requests yet |
| CTO | 174 tests on SQLite and Postgres; real kill -9 repro is a test | Ctrl+C during a long canary waits for it to finish |
| CISO | Report hides env, check headers and bodies; cleanup proves ownership first | Private vulnerability reporting still off |
| COO | No new dependencies; CI unchanged | `@main` moves: no tagged release to pin |
| CMO | README and LAUNCH.md updated with the repro numbers | Launch blocked on name and release |
| CFO | Leaked replicas (18.8 MB each for hello) now stopped; report diff 147 ms on 100 MB | Rolled-back release folders still cost disk until pruned |
| GC | No new dependencies; Kubernetes and Kamal ideas cited, not copied | "Helm" is a CNCF project name in the same field |

## Roadmap (priority order)

1. [ ] Smoke checks that read a value from one answer and use it in the next (create, then fetch). (CPO)
2. [ ] Per-path latency rules in the canary (for example only `/api/*`). (CTO)
3. [ ] Ctrl+C during a long canary: abort it (back to stable) instead of waiting for it to finish. (CTO)
4. [ ] Preview the server-side requirements of an upload: `validate --bundle` that dry-runs extraction and the spec. (CPO)
5. [ ] Grafana dashboard JSON for `/metrics` with deploy annotations. (CMO/CTO)
6. [ ] Line-level code diff in the deploy report for small text files. (CPO)
7. [ ] Contributor kit: 3-5 good first issues (templates and CODE_OF_CONDUCT done). (COO/CMO)
8. [ ] First tagged release v1.1.0 from CHANGELOG. (COO)
9. [ ] Multi-runtime images (Node, Go) or docs for building FROM the deployer image. (COO)
10. [ ] Research DevOps/SRE awesome-lists and verify awesome-selfhosted criteria. (CMO)
11. [x] Crash-safe rollouts (leftover replicas of a cut-off deploy stopped on boot, after proving ownership) + deploy report (config and file changes since the previous release, timed steps; dashboard, API, CLI). (CTO/CPO/CISO) 2026-12-18 06:10
12. [x] Smoke checks that test real user actions: method, headers with env secrets, body, JSON fields, text, time limit, named failures; `smoke --url` CLI; dashboard panel; wrong-answer demo; CODE_OF_CONDUCT. (CPO/CISO/CTO/COO) 2026-12-17 14:10
13. [x] Canary latency gate (p95 vs stable, slack floor, optional ceiling) + Prometheus `/metrics` + slow-build demo. (CTO/CPO/CMO) 2026-12-16 22:10
14. [x] Deploy from GitHub Actions: `action.yml`, `POST /api/deploy/bundle`, job summary and outputs, `deploy --bundle`, CI job running the action. (COO/CTO/CISO) 2026-12-16
15. [x] Immutable releases + rollback (API, CLI, dashboard); self-healing and restore run the recorded release. (CTO/CPO) 2026-12-15
16. [x] Canary releases: sticky split, error-rate gate vs stable, promote/abort, dashboard panel; LAUNCH.md drafts; Set-Cookie fix. (CPO/CTO/CMO) 2026-12-14
17. [x] One-command quick start: SQLite default, `compose.yaml`, deployer image smoke-tested in CI. (COO) 2026-12-10
18. [x] Restart-safe control plane: adopt or redeploy on boot; port-reuse bug fixed. (CTO) 2026-12-10
19. [x] Traffic proxy + deploy spec + measured zero downtime. (CTO/CPO) 2026-12-09
20. [x] SECURITY.md, Dependabot, pip-audit, least-privilege CI token. (CISO) 2026-12-09

## Launch readiness checklist

- [x] LICENSE present (MIT, already chosen) [GC]
- [x] Repo public [CEO]
- [x] CI green on every PR [CTO/COO]
- [x] One-command quick start on a clean machine with a free no-key path (`docker compose up`, SQLite, container smoke test in CI) [CPO/COO]
- [x] README as landing page: pitch, real demo (GIF + dashboard screenshot from real runs), usage, comparison with sources [CPO/CMO]
- [x] SECURITY.md, Dependabot, least-privilege CI tokens, no secrets, known vulns fixed [CISO]
- [x] Branch protection on main: CI checks only, no required reviews [CISO/COO]
- [ ] CONTRIBUTING.md, CODE_OF_CONDUCT.md, issue and PR templates (all done), 3-5 good first issues (drafted in PR, not opened) [COO/CMO]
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
5. **Good first issues.** Drafts are in the 2026-12-17 PR description. Open them yourself,
   or tell Claude it may open them in this repo.
6. **GitHub Marketplace listing for the action** (optional). `action.yml` has the name,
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
- Dokku app.json healthchecks, `content`: "Content to search in http path check output"; keys include `httpHeaders`, `timeout`, `attempts`; no method, body or JSON fields listed: https://dokku.com/docs/appendices/file-formats/app-json/ (read 2026-12-17)
- Coolify health checks, method "`GET`, `HEAD`, `POST`, or `OPTIONS`", "Expected code", "When **Expected response text** is set, the response body must also contain that text"; no request headers or JSON matching mentioned: https://coolify.io/docs/applications/configuration/health-checks (stored copy, read 2026-12-17)
- Kubernetes probes, httpGet success is a code from 200 to 399; body checking not described: https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/ (read 2026-12-17 via a summary of a truncated page, not verified verbatim)
- Kubernetes garbage collection, "Owner references tell the control plane which objects are dependent on others"; dependents left behind by a deleted owner are cleaned up (cascading deletion): https://kubernetes.io/docs/concepts/architecture/garbage-collection/ (read 2026-12-18; most of the page via a summary, not verbatim)
- Kamal prune, "Kamal keeps the last 5 deployed containers and the images they are using." "Pruning deletes all older containers and images.": https://kamal-deploy.org/docs/commands/prune (read 2026-12-18)
- Kamal issue #403, "mrsk deployments filling up disk without cleaning `overlay2` directory": https://github.com/basecamp/kamal/issues/403 (stored copy 2026-09-27, read 2026-12-18)
- Two PM2 issues on processes left after the daemon dies (Unitech/pm2 #1036, #5767) could not be fetched on 2026-12-18; not used.
- Contributor Covenant (linked from CODE_OF_CONDUCT.md, not copied): https://www.contributor-covenant.org/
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
- **2026-12-17 14:10** Seventh meeting ([minutes](meetings/2026-12-17-1410.md)). A build
  answering HTTP 200 with the wrong JSON passed the status-only smoke test. Shipped smoke
  checks with method, env-secret headers, body, JSON fields, text and time limits, named
  failure reasons, `smoke --url` and a dashboard panel. CTO wanted orphaned-canary cleanup;
  it is next once reproduced.
- **2026-12-18 06:10** Eighth meeting ([minutes](meetings/2026-12-18-0610.md)). Reproduced
  that a `kill -9` mid-canary left the canary processes running forever. Shipped
  crash-safe rollouts (leftovers stopped on boot after proving ownership) plus a deploy
  report with config and file changes. CPO first doubted the fix was worth a run; CISO
  made secret values hidden in the report.
