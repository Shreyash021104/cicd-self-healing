"""Entrypoint:

    python -m app api [--spec deploy.yaml]   # control plane + dashboard + traffic proxy
    python -m app deploy [--version V]       # ask a running control plane to roll out
    python -m app deploy --canary            # ...as a canary: a slice of users first
    python -m app deploy --bundle DIR --url U # upload DIR's code to a remote deployer
    python -m app canary promote|abort       # finish a running canary now
    python -m app releases                   # successful releases you can go back to
    python -m app report N                   # deploy #N: what changed, timeline, result
    python -m app rollback [--to V | --id N] # start an earlier release again, exactly
    python -m app validate deploy.yaml       # check a spec file without deploying
    python -m app smoke deploy.yaml --url U  # run its smoke checks against a running app
    python -m app migrate                    # create schema

Storage: SQLite at .data/deploy.db by default (no setup). Set DATABASE_URL to a
postgres:// URL to use Postgres instead.
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def _serve():
    import asyncio

    import uvicorn

    from .api import app as control_app
    from .api import backends, routes, stats
    from .config import cfg
    from .proxy import make_proxy

    control = uvicorn.Server(uvicorn.Config(control_app, host=cfg.api_host, port=cfg.api_port,
                                            log_level="warning"))
    proxy = uvicorn.Server(uvicorn.Config(make_proxy(backends, routes=routes, stats=stats), host=cfg.proxy_host,
                                          port=cfg.proxy_port, log_level="warning"))
    print(f"dashboard + API  -> http://{cfg.api_host}:{cfg.api_port}")
    print(f"your users hit   -> http://{cfg.proxy_host}:{cfg.proxy_port}  (traffic proxy)")

    async def both():
        await asyncio.gather(control.serve(), proxy.serve())

    asyncio.run(both())


def _deploy(args) -> int:
    import httpx

    from .config import cfg
    url = args.url or f"http://{cfg.api_host}:{cfg.api_port}"
    if args.bundle:
        # Upload the folder's code instead of asking the server to copy its own folder:
        # how CI on another machine deploys (see action.yml).
        from . import remote
        from .bundle import DEFAULT_EXCLUDE
        strategy = "" if args.canary is None else ("canary" if args.canary else "rolling")
        return remote.run(url, args.bundle, token=cfg.api_token, version=args.version or "",
                          strategy=strategy, exclude=DEFAULT_EXCLUDE + (args.exclude or []),
                          timeout=args.timeout, allow_insecure_http=args.allow_insecure_http)
    headers = {"Authorization": f"Bearer {cfg.api_token}"} if cfg.api_token else {}
    body = {"version": args.version} if args.version else {}
    if args.canary is not None:
        body["strategy"] = "canary" if args.canary else "rolling"
    try:
        r = httpx.post(f"{url}/api/deploy", json=body, headers=headers, timeout=args.timeout)
    except httpx.HTTPError as e:
        print(f"cannot reach control plane at {url}: {e}", file=sys.stderr)
        return 2
    try:
        data = r.json()
    except ValueError:
        data = {"detail": r.text}
    if r.status_code != 200:
        print(f"deploy request failed ({r.status_code}): {data.get('detail', data)}",
              file=sys.stderr)
        return 2
    print(json.dumps(data, indent=2, default=str))
    # Non-zero exit on rollback, so a CI job running this step fails visibly.
    return 0 if data.get("status") == "deployed" else 1


def _canary(args) -> int:
    import httpx

    from .config import cfg
    url = args.url or f"http://{cfg.api_host}:{cfg.api_port}"
    headers = {"Authorization": f"Bearer {cfg.api_token}"} if cfg.api_token else {}
    try:
        r = httpx.post(f"{url}/api/canary/{args.action}", headers=headers, timeout=10)
    except httpx.HTTPError as e:
        print(f"cannot reach control plane at {url}: {e}", file=sys.stderr)
        return 2
    if r.status_code != 200:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        print(f"{args.action} failed ({r.status_code}): {detail}", file=sys.stderr)
        return 1
    print(f"{args.action} accepted; the deploy command that started the canary prints the result")
    return 0


def _releases(args) -> int:
    import httpx

    from .config import cfg
    url = args.url or f"http://{cfg.api_host}:{cfg.api_port}"
    try:
        r = httpx.get(f"{url}/api/releases", params={"limit": args.limit}, timeout=10)
        r.raise_for_status()
    except httpx.HTTPError as e:
        print(f"cannot list releases from {url}: {e}", file=sys.stderr)
        return 2
    rows = r.json()["releases"]
    if not rows:
        print("no successful releases yet")
        return 0
    print(f"{'ID':>5}  {'VERSION':<20} {'HOW':<9} {'CODE':<10} {'ROLLBACK':<9} DEPLOYED")
    for x in rows:
        code = (f"{x['bytes'] / 1024:.0f} KB" if x["bytes"] is not None else "copy") \
            if x["snapshot"] else "in place"
        back = "current" if x["current"] else ("yes" if x["available"] else "no")
        print(f"{x['id']:>5}  {x['version']:<20} {x['strategy']:<9} {code:<10} {back:<9} "
              f"{x['started_at']}")
    return 0


def _report(args) -> int:
    import httpx

    from .config import cfg
    from .report import render_text
    url = args.url or f"http://{cfg.api_host}:{cfg.api_port}"
    try:
        r = httpx.get(f"{url}/api/deploys/{args.id}", timeout=30)
    except httpx.HTTPError as e:
        print(f"cannot reach control plane at {url}: {e}", file=sys.stderr)
        return 2
    if r.status_code != 200:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        print(f"report failed ({r.status_code}): {detail}", file=sys.stderr)
        return 2
    data = r.json()
    print(json.dumps(data, indent=2, default=str) if args.json else render_text(data))
    return 0


def _rollback(args) -> int:
    import httpx

    from .config import cfg
    url = args.url or f"http://{cfg.api_host}:{cfg.api_port}"
    headers = {"Authorization": f"Bearer {cfg.api_token}"} if cfg.api_token else {}
    body = {"id": args.id} if args.id else ({"version": args.to} if args.to else {})
    try:
        r = httpx.post(f"{url}/api/rollback", json=body, headers=headers, timeout=args.timeout)
    except httpx.HTTPError as e:
        print(f"cannot reach control plane at {url}: {e}", file=sys.stderr)
        return 2
    try:
        data = r.json()
    except ValueError:
        data = {"detail": r.text}
    if r.status_code != 200:
        print(f"rollback refused ({r.status_code}): {data.get('detail', data)}", file=sys.stderr)
        return 2
    print(json.dumps(data, indent=2, default=str))
    # The old release goes through readiness and the smoke test like any deploy; if it
    # fails them, what is serving now keeps serving and this exits 1.
    return 0 if data.get("status") == "deployed" else 1


def _validate(path: str) -> int:
    from .spec import SpecError, load_spec
    try:
        spec = load_spec(path)
    except SpecError as e:
        print(f"invalid: {e}", file=sys.stderr)
        return 1
    print(f"ok: {spec.name}, {spec.replicas} replicas, command {spec.argv(0)[0]!r}, "
          f"health {spec.health.path}, smoke {[p.label() for p in spec.smoke_probes()]}"
          + (f", canary {spec.canary.describe()}" if spec.canary else "")
          + (f", each release copies {spec.cwd} (keep {spec.release.keep})"
             if spec.release.snapshot else ", no release snapshots"))
    return 0


def _smoke(args) -> int:
    """Run a spec's health and smoke checks against any running copy of the app (your
    laptop, staging, production) with the exact rules a deploy uses. Lets you test
    new checks before a deploy depends on them."""
    from .checks import describe, run_check
    from .spec import SpecError, default_spec, load_spec
    try:
        spec = load_spec(args.spec) if args.spec else default_spec()
    except SpecError as e:
        print(f"invalid: {e}", file=sys.stderr)
        return 2
    url = args.url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        print("--url must start with http:// or https://", file=sys.stderr)
        return 2
    probes = [("health", spec.health)] + [("smoke", p) for p in spec.smoke_probes()]
    results = [(kind, p, run_check(p, url)) for kind, p in probes]
    if args.json:
        print(json.dumps({"url": url, "ok": all(r.ok for _, _, r in results),
                          "results": [{"kind": k, "expects": describe(p), **r.to_dict()}
                                      for k, p, r in results]}, indent=2))
    else:
        print(f"checking {url} with {args.spec or 'the built-in sample spec'}")
        for kind, p, r in results:
            mark = "PASS" if r.ok else "FAIL"
            took = f"{r.ms:.0f} ms" if r.ms is not None else "-"
            print(f"  {mark}  {kind:<6} {r.check:<32} {took:>8}   {describe(p) if r.ok else r.reason}")
    failed = sum(not r.ok for _, _, r in results)
    if not args.json:
        print(f"{len(results) - failed} passed, {failed} failed")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("api", help="run control plane, dashboard and traffic proxy")
    a.add_argument("--spec", help="deploy.yaml describing your app (default: sample service)")
    d = sub.add_parser("deploy", help="roll out a new version via a running control plane")
    d.add_argument("--version", help="release label, e.g. a git sha (default: v1, v2, ...)")
    d.add_argument("--url", help="control plane URL (default from API_HOST/API_PORT)")
    d.add_argument("--timeout", type=float, default=600,
                   help="seconds to wait for the result, canary included (default 600)")
    d.add_argument("--bundle", metavar="DIR",
                   help="upload DIR's code (packed as .tar.gz) instead of using the folder on "
                        "the server; needs the server to run your deploy.yaml")
    d.add_argument("--exclude", action="append", metavar="GLOB",
                   help="with --bundle: also leave out these names (repeatable)")
    d.add_argument("--allow-insecure-http", action="store_true",
                   help="with --bundle: allow sending the token over plain http")
    g = d.add_mutually_exclusive_group()
    g.add_argument("--canary", dest="canary", action="store_true", default=None,
                   help="release to a slice of users first (deploy.yaml `canary:` or CANARY_*)")
    g.add_argument("--no-canary", dest="canary", action="store_false",
                   help="plain rolling deploy even if deploy.yaml has a canary section")
    c = sub.add_parser("canary", help="promote or abort a running canary release")
    c.add_argument("action", choices=["promote", "abort"])
    c.add_argument("--url", help="control plane URL (default from API_HOST/API_PORT)")
    r = sub.add_parser("releases", help="list successful releases you can roll back to")
    r.add_argument("--url", help="control plane URL (default from API_HOST/API_PORT)")
    r.add_argument("--limit", type=int, default=20)
    rp = sub.add_parser("report", help="one deploy: what changed since the release before it, "
                                       "its timeline and its result")
    rp.add_argument("id", type=int, help="deployment id (from the dashboard or `releases`)")
    rp.add_argument("--url", help="control plane URL (default from API_HOST/API_PORT)")
    rp.add_argument("--json", action="store_true", help="print the raw report as JSON")
    b = sub.add_parser("rollback", help="start an earlier successful release again")
    who = b.add_mutually_exclusive_group()
    who.add_argument("--to", metavar="VERSION", help="newest successful release of this version")
    who.add_argument("--id", type=int, help="deployment id from `releases`")
    b.add_argument("--url", help="control plane URL (default from API_HOST/API_PORT)")
    b.add_argument("--timeout", type=float, default=600)
    v = sub.add_parser("validate", help="check a deploy.yaml without deploying")
    v.add_argument("spec")
    s = sub.add_parser("smoke", help="run a spec's health and smoke checks against a running app")
    s.add_argument("spec", nargs="?", help="deploy.yaml (default: the built-in sample's checks)")
    s.add_argument("--url", required=True, help="base URL of the running app, e.g. http://localhost:8080")
    s.add_argument("--json", action="store_true", help="print the results as JSON")
    sub.add_parser("migrate", help="create the database schema")
    args = ap.parse_args(argv)

    if args.cmd == "api":
        if args.spec:
            os.environ["DEPLOY_SPEC"] = os.path.abspath(args.spec)   # read by app.config
        _serve()
        return 0
    if args.cmd == "deploy":
        return _deploy(args)
    if args.cmd == "canary":
        return _canary(args)
    if args.cmd == "releases":
        return _releases(args)
    if args.cmd == "rollback":
        return _rollback(args)
    if args.cmd == "report":
        return _report(args)
    if args.cmd == "validate":
        return _validate(args.spec)
    if args.cmd == "smoke":
        return _smoke(args)
    from .config import cfg
    from .db import open_store
    store = open_store(cfg.database_url)
    store.migrate()
    store.close()
    print(f"schema applied ({store.backend})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
