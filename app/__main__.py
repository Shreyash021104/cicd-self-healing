"""Entrypoint:

    python -m app api [--spec deploy.yaml]   # control plane + dashboard + traffic proxy
    python -m app deploy [--version V]       # ask a running control plane to roll out
    python -m app deploy --canary            # ...as a canary: a slice of users first
    python -m app canary promote|abort       # finish a running canary now
    python -m app validate deploy.yaml       # check a spec file without deploying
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


def _validate(path: str) -> int:
    from .spec import SpecError, load_spec
    try:
        spec = load_spec(path)
    except SpecError as e:
        print(f"invalid: {e}", file=sys.stderr)
        return 1
    print(f"ok: {spec.name}, {spec.replicas} replicas, command {spec.argv(0)[0]!r}, "
          f"health {spec.health.path}, smoke {[p.path for p in spec.smoke_probes()]}"
          + (f", canary {spec.canary.describe()}" if spec.canary else ""))
    return 0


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
    g = d.add_mutually_exclusive_group()
    g.add_argument("--canary", dest="canary", action="store_true", default=None,
                   help="release to a slice of users first (deploy.yaml `canary:` or CANARY_*)")
    g.add_argument("--no-canary", dest="canary", action="store_false",
                   help="plain rolling deploy even if deploy.yaml has a canary section")
    c = sub.add_parser("canary", help="promote or abort a running canary release")
    c.add_argument("action", choices=["promote", "abort"])
    c.add_argument("--url", help="control plane URL (default from API_HOST/API_PORT)")
    v = sub.add_parser("validate", help="check a deploy.yaml without deploying")
    v.add_argument("spec")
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
    if args.cmd == "validate":
        return _validate(args.spec)
    from .config import cfg
    from .db import open_store
    store = open_store(cfg.database_url)
    store.migrate()
    store.close()
    print(f"schema applied ({store.backend})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
