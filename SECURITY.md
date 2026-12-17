# Security Policy

## Supported versions

Only the latest release on `main` receives security fixes.

## Reporting a vulnerability

Please do not open a public issue for security problems.

Use GitHub's private reporting: the **Security** tab of this repository, then
**Report a vulnerability**. If that button is not shown, contact the maintainer
through the email on his GitHub profile ([@Shreyash021104](https://github.com/Shreyash021104)).

You can expect an acknowledgement within 7 days. Please include the version or
commit, steps to reproduce, and the impact you observed.

## Security model (what to know before you run it)

- The control plane (`/api/deploy`, `/api/crash`) starts and stops processes. It
  binds to `127.0.0.1` by default. If you expose it on a network, set
  `DEPLOY_API_TOKEN`; mutating endpoints then require `Authorization: Bearer <token>`.
- The command that runs comes **only** from the `deploy.yaml` on disk. The API
  accepts a version label (validated: letters, digits, `.`, `_`, `-`) and never a
  command or environment variables.
- **Code uploads** (`POST /api/deploy/bundle`, used by the GitHub Action and
  `deploy --bundle`) replace the app's code, so whoever holds `DEPLOY_API_TOKEN` can run
  code as the deployer's user. Treat the token like an SSH key: store it as a CI secret,
  rotate it if it leaks. Uploads are refused (403) when no token is configured, even on
  localhost. The client refuses to send the token over plain `http` except to localhost.
  Archives are unpacked with Python's `data` extraction filter (no `..` paths, no links
  outside the release folder, no device files), and the unpacked size
  (`release.max_mb`) and file count are checked before anything is written.
- In the container both servers listen on `0.0.0.0` so Docker can publish them;
  `compose.yaml` publishes them on `127.0.0.1` only. The deployer prints a warning at
  start when the control API listens on a non-loopback address without a token. The
  container runs as an unprivileged user (uid 10001).
- On restart the deployer only re-attaches to (and may later stop) a recorded process if
  its pid still runs the exact command it started and answers the health check on the
  recorded port, so a pid reused by an unrelated process is never signalled.
- Read-only endpoints (`/api/status`, `/api/releases`, `/api/deploys/{id}` and the
  Prometheus `/metrics`) need no token. They show version labels, replica ports and
  request, error and latency counts, never code or environment variables. `/api/status`
  also lists each smoke check's name, method, path and expected values (never its
  headers or body), so do not put secrets in check names, paths or `expect_*` values. If that
  is too much for your network, keep the control API on `127.0.0.1` (the default) and
  let Prometheus scrape it locally, or put it behind an authenticating reverse proxy.
- **Smoke checks** can carry credentials in headers. Write them as `${NAME}` so the value
  comes from the deployer's environment instead of `deploy.yaml` (and the release copy
  of it). Header values and request bodies are never written to events, logs, the
  deploy note or API answers; a missing variable fails the check rather than sending
  an empty token. `POST /api/smoke` ("run checks on live replicas now") needs the API
  token when one is set, because a check may send a POST that changes data. Checks
  only ever call `127.0.0.1` replicas from the deployer, or the URL you pass to
  `python -m app smoke --url`.
- The traffic proxy forwards to replicas on `127.0.0.1` only. It caps request
  bodies at 10 MB and strips hop-by-hop headers. Put TLS in front of it (a
  reverse proxy such as Caddy or nginx) for internet traffic.
- CI runs `pip-audit` on every PR and fails on known vulnerabilities; Dependabot
  opens weekly update PRs.
