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
Each answer's duration (request sent to body received) also goes into a per-port
latency histogram (Prometheus-style buckets, see LATENCY_BUCKETS). The controller compares
canary and stable error rates and p95 latency from these counts, and the control
API exposes them at ``/metrics``.

Failover: if a replica refuses the connection (it just crashed, or was retired
a moment ago) the request is retried on the next replica, the other group last.
Requests whose replica dies mid-response are retried only for idempotent methods
(GET, HEAD, OPTIONS), so a POST is never sent twice.
"""
from __future__ import annotations

import itertools
import random
import threading
import time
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


# Upper bounds in seconds: Prometheus client libraries' defaults plus extra bounds
# between 100 ms and 2.5 s, where most web latency lives. A p95 estimate is off by at
# most one bucket's width, so finer buckets there make the latency gate sharper. The
# last bucket (+Inf) catches everything else.
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5,
                   0.75, 1.0, 1.5, 2.5, 5.0, 7.5, 10.0)


def quantile(buckets, q: float) -> float | None:
    """Estimate the ``q`` quantile (0..1) in seconds from per-bucket counts (not
    cumulative), like Prometheus' histogram_quantile: find the bucket holding the
    rank and interpolate linearly inside it. The error is at most that bucket's width.
    None if there are no observations."""
    total = sum(buckets)
    if total <= 0:
        return None
    rank = q * total
    seen = 0
    for i, n in enumerate(buckets):
        if n and seen + n >= rank:
            if i >= len(LATENCY_BUCKETS):          # +Inf bucket: no upper bound known
                return LATENCY_BUCKETS[-1]
            lower = LATENCY_BUCKETS[i - 1] if i else 0.0
            return lower + (LATENCY_BUCKETS[i] - lower) * max(0.0, rank - seen) / n
        seen += n
    return LATENCY_BUCKETS[-1]


def _bucket_index(seconds: float) -> int:
    for i, bound in enumerate(LATENCY_BUCKETS):
        if seconds <= bound:
            return i
    return len(LATENCY_BUCKETS)


class TrafficStats:
    """Thread-safe request, error and latency counters per replica port. The proxy
    writes, the controller reads snapshots and diffs them to judge a canary."""

    def __init__(self):
        self._lock = threading.Lock()
        # port -> [requests, errors]; port -> per-bucket counts; port -> sum of seconds
        self._by_port: dict[int, list[int]] = {}
        self._hist: dict[int, list[int]] = {}
        self._sum: dict[int, float] = {}

    def record(self, port: int, error: bool, seconds: float | None = None) -> None:
        """Count one answer. ``seconds`` is how long it took; None when there was no
        answer to time (the replica refused the connection)."""
        with self._lock:
            c = self._by_port.setdefault(port, [0, 0])
            c[0] += 1
            if error:
                c[1] += 1
            if seconds is not None:
                h = self._hist.setdefault(port, [0] * (len(LATENCY_BUCKETS) + 1))
                h[_bucket_index(seconds)] += 1
                self._sum[port] = self._sum.get(port, 0.0) + seconds

    def forget(self, ports) -> None:
        """Drop the counters of retired replicas, so a deployer that runs for months
        does not keep one histogram per replica it ever started. Ports are handed out
        increasing, so a forgotten port is not reused by the same control plane."""
        with self._lock:
            for p in ports:
                self._by_port.pop(p, None)
                self._hist.pop(p, None)
                self._sum.pop(p, None)

    def snapshot(self) -> dict[int, tuple[int, int]]:
        with self._lock:
            return {p: (c[0], c[1]) for p, c in self._by_port.items()}

    def latency_snapshot(self) -> dict[int, tuple[tuple[int, ...], float]]:
        """port -> (per-bucket counts, sum of seconds)."""
        with self._lock:
            return {p: (tuple(h), self._sum.get(p, 0.0)) for p, h in self._hist.items()}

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

    @staticmethod
    def latency_delta(now: dict, base: dict, ports) -> list[int]:
        """Per-bucket counts for ``ports`` between two latency snapshots, summed."""
        out = [0] * (len(LATENCY_BUCKETS) + 1)
        empty = ((0,) * len(out), 0.0)
        for p in ports:
            h1, h0 = now.get(p, empty)[0], base.get(p, empty)[0]
            for i in range(len(out)):
                out[i] += h1[i] - h0[i]
        return out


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

    def record(port: int, error: bool, seconds: float | None = None):
        if stats is not None:
            stats.record(port, error, seconds)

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
            started = time.perf_counter()
            try:
                upstream = await client().request(
                    request.method, f"http://127.0.0.1:{port}{path}",
                    headers=headers, content=body)
            except httpx.ConnectError:
                record(port, True)
                last_error = "connect"          # nothing was sent: always safe to retry
                continue
            except (httpx.RemoteProtocolError, httpx.ReadError):
                record(port, True, time.perf_counter() - started)
                last_error = "upstream closed"
                if request.method in IDEMPOTENT:
                    continue
                break
            except httpx.TimeoutException:
                record(port, True, time.perf_counter() - started)
                return JSONResponse({"error": "upstream timeout"}, status_code=504)
            # httpx has read the whole body by now, so this is the full answer time.
            record(port, upstream.status_code >= 500, time.perf_counter() - started)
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
