"""The traffic proxy: the single front door your users hit.

Every request is forwarded round-robin to one replica of the CURRENT live set.
The controller swaps that set atomically only after a new version has passed
readiness and the smoke test, so during a rollout (and a rollback) users keep
being served by the old version. That is what makes "zero downtime" a property
you can measure, not just a claim: tests/test_zero_downtime.py hammers this
proxy through deploys, a failed deploy and a crash, and asserts every request
got a 200.

Canary split: during a canary release the controller also publishes a canary
replica set and a percentage. Each user gets a stable bucket from 0 to 99 in the
``canary_bucket`` cookie (set on their first response while a canary runs), and
buckets below the percentage go to the canary. So the same user sees the same
version for the whole canary, and raising the percentage from 10 to 50 only adds
users, it never flips someone back and forth.

Traffic stats: every answer is counted per replica port (requests, errors) in
``TrafficStats``. An error is a 5xx answer or a replica that could not be reached.
The controller compares canary and stable error rates from these counts.

Failover: if a replica refuses the connection (it just crashed, or was retired
a moment ago) the request is retried on the next replica, the other group last.
Requests whose replica dies mid-response are retried only for idempotent methods
(GET, HEAD, OPTIONS), so a POST is never sent twice.
"""
from __future__ import annotations

import itertools
import random
import threading
from contextlib import asynccontextmanager
from typing import Callable

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

# Hop-by-hop headers (RFC 9110 section 7.6.1) must not be forwarded by a proxy.
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
              "trailer", "transfer-encoding", "upgrade", "host", "content-length"}
IDEMPOTENT = {"GET", "HEAD", "OPTIONS"}
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
CANARY_COOKIE = "canary_bucket"

Backends = Callable[[], "list[tuple[str, int]]"]   # -> [(version, port), ...]
# -> (stable pairs, canary pairs, percent of users routed to canary)
Routes = Callable[[], "tuple[list[tuple[str, int]], list[tuple[str, int]], int]"]


class TrafficStats:
    """Thread-safe request and error counters per replica port. The proxy writes,
    the controller reads snapshots and diffs them to judge a canary."""

    def __init__(self):
        self._lock = threading.Lock()
        self._by_port: dict[int, list[int]] = {}

    def record(self, port: int, error: bool) -> None:
        with self._lock:
            c = self._by_port.setdefault(port, [0, 0])
            c[0] += 1
            if error:
                c[1] += 1

    def snapshot(self) -> dict[int, tuple[int, int]]:
        with self._lock:
            return {p: (c[0], c[1]) for p, c in self._by_port.items()}

    @staticmethod
    def delta(now: dict, base: dict, ports) -> tuple[int, int]:
        """(requests, errors) for ``ports`` between two snapshots."""
        req = err = 0
        for p in ports:
            r1, e1 = now.get(p, (0, 0))
            r0, e0 = base.get(p, (0, 0))
            req += r1 - r0
            err += e1 - e0
        return req, err


def _bucket(raw: str | None) -> int | None:
    if raw and raw.isdigit() and len(raw) <= 2:
        return int(raw)
    return None


def make_proxy(backends: Backends, *, routes: Routes | None = None,
               stats: TrafficStats | None = None, timeout: float = 30.0,
               max_body: int = 10 * 1024 * 1024) -> Starlette:
    rr = itertools.count()
    state: dict = {"client": None}

    def client() -> httpx.AsyncClient:
        if state["client"] is None:
            state["client"] = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        return state["client"]

    def record(port: int, error: bool):
        if stats is not None:
            stats.record(port, error)

    async def handle(request: Request) -> Response:
        if routes is not None:
            stable, canary, percent = routes()
        else:
            stable, canary, percent = list(backends()), [], 0
        if not stable and not canary:
            return JSONResponse({"error": "no live version deployed"}, status_code=503)

        body = await request.body()
        if len(body) > max_body:
            return JSONResponse({"error": "request body too large"}, status_code=413)

        # Pick the group: the user's sticky bucket decides canary or stable.
        new_bucket = None
        if canary and percent > 0:
            bucket = _bucket(request.cookies.get(CANARY_COOKIE))
            if bucket is None:
                bucket = new_bucket = random.randrange(100)
            first, second = (canary, stable) if bucket < percent else (stable, canary)
        else:
            first, second = (stable or canary), []
        start = next(rr)
        candidates = ([first[(start + i) % len(first)] for i in range(len(first))]
                      + [second[(start + i) % len(second)] for i in range(len(second))])

        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
        client_ip = request.client.host if request.client else ""
        prior = request.headers.get("x-forwarded-for")
        headers["x-forwarded-for"] = f"{prior}, {client_ip}" if prior else client_ip
        headers["x-forwarded-proto"] = request.url.scheme
        if "host" in request.headers:
            headers["x-forwarded-host"] = request.headers["host"]

        path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        last_error = "unknown"
        for version, port in candidates:
            try:
                upstream = await client().request(
                    request.method, f"http://127.0.0.1:{port}{path}",
                    headers=headers, content=body)
            except httpx.ConnectError:
                record(port, True)
                last_error = "connect"          # nothing was sent: always safe to retry
                continue
            except (httpx.RemoteProtocolError, httpx.ReadError):
                record(port, True)
                last_error = "upstream closed"
                if request.method in IDEMPOTENT:
                    continue
                break
            except httpx.TimeoutException:
                record(port, True)
                return JSONResponse({"error": "upstream timeout"}, status_code=504)
            record(port, upstream.status_code >= 500)
            resp = Response(upstream.content, status_code=upstream.status_code)
            # multi_items keeps repeated headers (several Set-Cookie) as separate lines.
            for k, v in upstream.headers.multi_items():
                if k.lower() not in HOP_BY_HOP and k.lower() != "content-encoding":
                    resp.headers.append(k, v)
            resp.headers["x-served-by"] = version
            if new_bucket is not None:
                resp.set_cookie(CANARY_COOKIE, str(new_bucket), max_age=3600, path="/",
                                httponly=True, samesite="lax")
            return resp
        return JSONResponse({"error": f"no replica could serve the request ({last_error})"},
                            status_code=502)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        if state["client"] is not None:
            await state["client"].aclose()

    return Starlette(routes=[Route("/{path:path}", handle, methods=METHODS)], lifespan=lifespan)
