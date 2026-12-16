"""Deploy from CI: pack a folder, upload it to a control plane, report the result.

Used by the GitHub Action in action.yml and by ``python -m app deploy --bundle DIR``.
Standard library only, so the Action runs on a stock runner with no ``pip install``:

    DEPLOY_API_TOKEN=... python3 -m app.remote --url https://deploy.example.com \
        --path . --version "$GITHUB_SHA"

Exit codes: 0 deployed, 1 rolled back (the new version never took traffic, the old one
kept serving), 2 the request itself failed (unreachable, refused, bad bundle).

Inside GitHub Actions it also writes step outputs (``$GITHUB_OUTPUT``) and a job summary
(``$GITHUB_STEP_SUMMARY``): the result, traffic numbers and the deploy's event log.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .bundle import DEFAULT_EXCLUDE, BundleError, pack, sha256

ICON = {"deployed": "OK", "rolled_back": "ROLLED BACK"}


class RemoteError(Exception):
    """Could not get a deploy result. The message is safe to print."""


def insecure(url: str, token: str) -> bool:
    """True if ``url`` would send the token in clear text over the network."""
    parts = urllib.parse.urlsplit(url)
    if not token or parts.scheme == "https":
        return False
    host = parts.hostname or ""
    if host == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def _request(url: str, *, data: bytes | None = None, token: str = "", timeout: float = 30,
             content_type: str = "") -> tuple[int, dict]:
    headers = {"Accept": "application/json", "User-Agent": "cicd-self-healing-remote"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise RemoteError(f"cannot reach the control plane at {url}: {reason}") from None
    try:
        return status, json.loads(raw or b"{}")
    except ValueError:
        return status, {"detail": raw[:300].decode(errors="replace")}


def deploy_bundle(url: str, folder: str | Path, *, token: str = "", version: str = "",
                  strategy: str = "", exclude: list[str] | None = None,
                  timeout: float = 600) -> dict:
    """Pack ``folder``, upload it, wait for the rollout. Returns the deploy result
    (``status`` is "deployed" or "rolled_back") plus ``bundle`` info."""
    try:
        data = pack(folder, exclude)
    except BundleError as e:
        raise RemoteError(str(e)) from None
    query = {k: v for k, v in (("version", version), ("strategy", strategy)) if v}
    endpoint = f"{url.rstrip('/')}/api/deploy/bundle"
    if query:
        endpoint += "?" + urllib.parse.urlencode(query)
    status, body = _request(endpoint, data=data, token=token, timeout=timeout,
                            content_type="application/gzip")
    if status != 200:
        raise RemoteError(f"deploy refused ({status}): {body.get('detail', body)}")
    return {**body, "bundle": {"bytes": len(data), "sha256": sha256(data)}}


def deploy_detail(url: str, deploy_id: int, timeout: float = 15) -> dict | None:
    """The deploy's row and events, or None if they cannot be read (best effort)."""
    try:
        status, body = _request(f"{url.rstrip('/')}/api/deploys/{deploy_id}", timeout=timeout)
    except RemoteError:
        return None
    return body if status == 200 else None


def _md(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def summary_markdown(result: dict, detail: dict | None, dashboard: str = "") -> str:
    """The GitHub job summary: what happened, in a form you can read in 10 seconds."""
    status = result.get("status", "?")
    lines = [f"### Deploy {_md(result.get('version', '?'))}: {ICON.get(status, status)}", ""]
    if status == "rolled_back":
        lines += [f"The new version was rolled back ({_md(result.get('note', ''))}). "
                  "It never took all traffic; the previous version kept serving.", ""]
    rows = [("Result", status), ("Deploy", f"#{result.get('id', '?')}"),
            ("Strategy", result.get("strategy", "?")), ("Note", result.get("note", ""))]
    traffic = result.get("traffic")
    if traffic:
        rows.append(("Requests through the proxy during the deploy",
                     f"{traffic.get('ok', 0)} ok, {traffic.get('failed', 0)} failed"))
    canary = result.get("canary")
    if canary:
        rows.append(("Canary", f"{canary.get('phase', '?')}: {canary.get('result', '')}"))
        lat = canary.get("latency") or {}
        if lat.get("canary_p95_ms") is not None or lat.get("stable_p95_ms") is not None:
            def ms(v):
                return "n/a" if v is None else f"{v:.0f} ms"
            rows.append(("Canary p95 latency",
                         f"{ms(lat.get('canary_p95_ms'))} vs stable {ms(lat.get('stable_p95_ms'))}"
                         + (f", limit {ms(lat.get('limit_ms'))}"
                            if lat.get("limit_ms") is not None else "")))
    b = result.get("bundle")
    if b:
        rows.append(("Uploaded bundle", f"{max(1, round(b['bytes'] / 1024))} KB gzipped, "
                                        f"sha256 `{b['sha256'][:12]}`"))
    if dashboard:
        rows.append(("Dashboard", dashboard))
    lines += ["| | |", "|---|---|"] + [f"| {k} | {_md(v)} |" for k, v in rows]
    events = (detail or {}).get("events") or []
    if events:
        lines += ["", "<details><summary>Event log</summary>", "", "```"]
        lines += [f"{str(e.get('ts', ''))[11:19]}  {e.get('message', '')}" for e in events]
        lines += ["```", "", "</details>"]
    return "\n".join(lines) + "\n"


def write_github(result: dict, detail: dict | None, dashboard: str = "") -> None:
    """Step outputs and job summary, when running inside GitHub Actions."""
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        traffic = result.get("traffic") or {}
        with open(out, "a", encoding="utf-8") as f:
            for k, v in (("status", result.get("status", "")),
                         ("version", result.get("version", "")),
                         ("deploy-id", result.get("id", "")),
                         ("traffic-ok", traffic.get("ok", "")),
                         ("traffic-failed", traffic.get("failed", ""))):
                f.write(f"{k}={v}\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(summary_markdown(result, detail, dashboard))


def run(url: str, folder: str, *, token: str = "", version: str = "", strategy: str = "",
        exclude: list[str] | None = None, timeout: float = 600,
        allow_insecure_http: bool = False, out=None, err=None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    if not url:
        print("no control plane URL: pass --url or set DEPLOY_URL", file=err)
        return 2
    if insecure(url, token) and not allow_insecure_http:
        print(f"refusing to send the API token over plain http to {url}: put the control "
              "plane behind https (for example Caddy), or pass --allow-insecure-http if the "
              "network is private (VPN, Tailscale)", file=err)
        return 2
    try:
        result = deploy_bundle(url, folder, token=token, version=version, strategy=strategy,
                               exclude=exclude, timeout=timeout)
    except RemoteError as e:
        print(str(e), file=err)
        return 2
    detail = deploy_detail(url, result["id"]) if result.get("id") else None
    print(json.dumps(result, indent=2, default=str), file=out)
    write_github(result, detail, url.rstrip("/") + "/")
    if result.get("status") != "deployed":
        # GitHub shows ::error:: lines as annotations on the run.
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error title=Deploy rolled back::{result.get('version')} was rolled back: "
                  f"{result.get('note', '')}", file=out)
        return 1
    return 0


def _flag(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.remote", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("DEPLOY_URL", ""),
                    help="control plane URL (default $DEPLOY_URL)")
    ap.add_argument("--path", default=os.environ.get("DEPLOY_PATH") or ".",
                    help="folder to upload; must hold what deploy.yaml's cwd holds")
    ap.add_argument("--version", default=os.environ.get("DEPLOY_VERSION", ""))
    ap.add_argument("--strategy", choices=["", "auto", "rolling", "canary"],
                    default=os.environ.get("DEPLOY_STRATEGY", ""))
    ap.add_argument("--exclude", default=os.environ.get("DEPLOY_EXCLUDE", ""),
                    help="extra comma-separated names or globs to leave out")
    ap.add_argument("--timeout", type=float,
                    default=float(os.environ.get("DEPLOY_TIMEOUT") or 600))
    ap.add_argument("--allow-insecure-http", action="store_true",
                    default=_flag(os.environ.get("DEPLOY_ALLOW_INSECURE_HTTP", "")))
    a = ap.parse_args(argv)
    extra = [x.strip() for x in a.exclude.split(",") if x.strip()]
    # The token only ever comes from the environment, never argv (visible in `ps`).
    return run(a.url, a.path, token=os.environ.get("DEPLOY_API_TOKEN", ""),
               version=a.version, strategy="" if a.strategy == "auto" else a.strategy,
               exclude=DEFAULT_EXCLUDE + extra, timeout=a.timeout,
               allow_insecure_http=a.allow_insecure_http)


if __name__ == "__main__":
    sys.exit(main())
