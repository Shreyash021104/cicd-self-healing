# LAUNCH.md (DRAFTS ONLY)

Everything here is a draft for Shreyash to rewrite in his own words before posting.
Nothing has been posted anywhere. Follow any platform rule that asks you to label
AI-assisted content (for example X's "Made with AI" label) when you post.

Written by Claude on 2026-12-14. Facts below come from the code and from tests that were
actually run; the numbers are from `tests/test_zero_downtime.py` and the README.

## Before posting (checklist)

- [ ] Rename decision made (the dashboard says "Helm", a CNCF project name; see COMPANY.md).
- [ ] GHCR package set to public so `docker compose up` works without a login.
- [ ] Tagged release (for example v1.1.0) so people can pin a version.
- [ ] Try the quick start on a clean machine yourself, right before posting.
- [ ] Be around for a few hours after posting to answer comments.

## Raw facts (verified, use any of these)

- One process: a traffic proxy plus a deployer for any HTTP app on one machine. No Docker
  or Kubernetes needed to run apps (Docker is optional for running the deployer).
- Rolling deploy with readiness probe, smoke test on your critical paths, automatic
  rollback. Zero-downtime test: about 1,500 to 2,100 requests per run through an upgrade, a
  rolled-back bad build and a crashed replica, 0 failed (several runs, 2026-12-09 and 2026-12-14).
- Deploy from GitHub Actions (new 2026-12-16): the action uploads the app folder as a
  .tar.gz over HTTPS with a token, no SSH key on the runner, no pip install. A good upload
  of examples/hello took 0.8 s; a broken one was rolled back by the smoke test in 1.7 s
  and failed the step, while the proxy kept answering 200. CI runs the real action.
- Smoke checks that look at the answer, not only the status (new 2026-12-17): method,
  headers with `${VAR}` secrets from the deployer's env, body, exact JSON fields, text and
  a time limit. A demo build answering HTTP 200 with `"result": "error"` passed the old
  status-only check; the JSON check rolled it back in 2.7 s with 10 of 10 proxy requests
  ok. Failures name the check and the value: `JSON result: expected "ok", got "error"`.
  `python -m app smoke deploy.yaml --url ...` runs the same checks against any running app.
- Crash mid-deploy (fixed 2026-12-18): `kill -9` of the deployer during a canary used to
  leave the canary processes running forever, untracked (about 19 MB each for the hello
  app). Now the next start stops them after checking pid, command and PORT, and logs it on
  that deploy. Repro run: 5 app processes before the kill, 2 after the restart.
- Deploy report (new 2026-12-18): click a deploy to see config fields and code files that
  changed since the release before it, plus every step with timings. Secret-looking values
  (env, check headers and bodies) are shown only as "changed".
- Control: a naive stop-then-start deploy in the same harness failed 392 of 665 requests.
- Canary releases (new 2026-12-14): sticky per-user split (cookie bucket 0 to 99), steps
  like 10% then 50%, rollback when the canary's error rate is more than 5 points above
  stable. A build where 1 in 3 requests fails passed readiness and the smoke test. As a
  canary it was rolled back after 13 to 14 canary requests and 4 to 5 of about 1,250
  requests failed (0.3 to 0.4%). As a plain rolling deploy it went live and failed 33%.
- Deployer restart: adopts still-running replicas in 0.39 to 0.44 s, or redeploys the last
  good version in 1.38 to 1.87 s. Found and fixed a bug where a restarted deployer could
  report a new version while old code was serving.
- 174 tests (2026-12-18), run on SQLite and Postgres in CI. Python, MIT license. Control
  plane about 70 MB RSS.
- Limits: single host only. Adopting processes after a restart, and stopping leftovers
  from a crashed deploy, need Linux `/proc`.

## Angle (one honest line)

Health checks catch builds that are broken; a canary catches builds that are only
sometimes broken, and this is small enough to read in one sitting.

## Show HN

Rule check (https://news.ycombinator.com/showhn.html): "Show HN is for something you've
made that other people can play with." "Please make it easy for users to try your thing
out, ideally without barriers such as signups or emails." "Please don't ask friends to
upvote or comment." The page has no rule about AI-written text, but post in your own words.

Title draft: `Show HN: A small deployer with canary releases and rollback for one server`

Draft:
> I built a deployer for small apps on a single VPS. It puts a proxy in front of your app,
> starts the new version next to the old one, checks health and a smoke test, and only then
> switches. This week I added canary releases: 10% of users first, then 50%, and it rolls
> back if the new version's error rate is worse than the old one's.
> In the test suite a build that fails 1 in 3 requests passed every health check. As a canary,
> 0.3% of requests failed before it was rolled back. Without it, 33% failed.
> It's single host only and it only looks at errors, not latency. `docker compose up` to try it.

Add one thing only you know: why you built this / what broke / what you learned.

## Reddit: r/selfhosted

Rule check (mirror of https://www.reddit.com/r/selfhosted/wiki/rules, read via
https://axebps-redlib.hf.space/r/selfhosted/wiki/rules on 2026-12-14; check the live page
before posting): Rule 5 "Must Be Self-Hosted". Self-promotion follows "Reddit
self-promotion Guidelines" and is treated as a "secondary offense". Their shilling guidance
says "Announce your affiliation with the product" and "Engage!". No AI-disclosure rule was
found on the mirror.

Draft:
> I made a small deployer for apps on my home server. It runs in Docker or as plain Python,
> keeps history in SQLite, and does zero-downtime deploys with a smoke test and automatic
> rollback. New: canary releases, where a slice of users gets the new version first.
> Disclosure: it's my project, MIT licensed. Single machine only for now.
> Question for you: what do you use today to update self-hosted apps without downtime?

Add one thing only you know: why you built this / what broke / what you learned.

## Reddit: r/devops

Rule check: the subreddit's rules page could not be read on 2026-12-14. A mirror of the
front page (https://r.datuan.dev/r/devops) shows a pinned "Weekly Self Promotion Thread":
"Feel free to use this thread to promote any projects, ideas, or any repos you're wanting
to share." Post there, not as a new thread, unless the live rules say otherwise.

Draft:
> Side project: a deployer for one box with canary releases. It compares the canary's error
> rate with stable instead of a fixed threshold, so a shared outage doesn't fail the canary.
> In my test a build that fails 1 in 3 requests passed health and smoke checks; the canary
> caught it after 14 requests. Single host, error rate only, no latency yet. Feedback welcome.

Add one thing only you know: why you built this / what broke / what you learned.

## X (under 280 characters)

> Added canary releases to my little deployer. A build that failed 1 in 3 requests passed
> every health check. As a canary 0.3% of requests failed before rollback. Without it, 33%.
> Single server only, Python, MIT. github.com/Shreyash021104/cicd-self-healing

(254 characters. Add the "Made with AI" label if X asks for it.)

## LinkedIn

> I've been building a small deployment tool to learn how rollouts really work. This week:
> canary releases. The new version gets 10% of users, then 50%, and is rolled back
> automatically if it errors more than the current one.
> The interesting part was a test build that fails 1 in 3 requests. It passed readiness and
> the smoke test. Only real traffic exposed it: 33% failures with a normal deploy, 0.3%
> with the canary.
> It's single-server only and judges errors, not latency, so there's more to do.

Add one thing only you know: why you built this / what broke / what you learned.

## Awesome lists (check each list's contribution rules first)

- awesome-selfhosted (https://github.com/awesome-selfhosted/awesome-selfhosted), section
  "Software Development - Continuous Integration & Continuous Deployment". Not verified
  this run: the list's inclusion criteria (for example a minimum project age) must be
  read before submitting.
- Not researched yet: DevOps or SRE focused lists. Next CMO task.
