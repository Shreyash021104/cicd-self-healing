"""The traffic proxy: the single front door your users hit.

Every request is forwarded round-robin to one replica of the CURRENT live set.
The controller swaps that set atomically only after a new version has passed
readiness and the smoke test, so during a rollout (and a rollback) users keep
being served by the old version. That is what makes "zero downtime" a property
you can measure, not just a claim: tests/test_zero_downtime.py hammers this
proxy through deploys, a failed deploy and a crash, and asserts every request
got a 200.

Failover: if a replica refuses the connection (it just crashed, or was retired
a moment ago) the request is retried on the next replica. Requests whose
replica dies mid-response are retried only for idempotent methods (GET, HEAD,
OPTIONS), so a POST is never sent twice.
"""
from __future__ import annotations

import itertools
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


Backends = Callable[[], "list[tuple[str, int]]"]   # -> [(version, port), ...]


def make_proxy(backends: Backends, *, timeout: float = 30.0,
               max_body: int = 10 * 1024 * 1024) -> Starlette:
    rr = itertools.count()
    state: dict = {"client": None}

    def client() -> httpx.AsyncClient:
        if state["client"] is None:
            state["client"] = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        return state["client"]

    async def handle(request: Request) -> Response:
        live = list(backends())
        if not live:
            return JSONResponse({"error": "no live version deployed"}, status_code=503)

        body = await request.body()
        if len(body) > max_body:
            return JSONResponse({"error": "request body too large"}, status_code=413)

        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
        client_ip = request.client.host if request.client else ""
        prior = request.headers.get("x-forwarded-for")
        headers["x-forwarded-for"] = f"{prior}, {client_ip}" if prior else client_ip
        headers["x-forwarded-proto"] = request.url.scheme
        if "host" in request.headers:
            headers["x-forwarded-host"] = request.headers["host"]

        path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        start = next(rr)
        last_error = "unknown"
        for i in range(len(live)):
            version, port = live[(start + i) % len(live)]
            try:
                upstream = await client().request(
                    request.method, f"http://127.0.0.1:{port}{path}",
                    headers=headers, content=body)
            except httpx.ConnectError:
                last_error = "connect"          # nothing was sent: always safe to retry
                continue
            except (httpx.RemoteProtocolError, httpx.ReadError):
                last_error = "upstream closed"
                if request.method in IDEMPOTENT:
                    continue
                break
            except httpx.TimeoutException:
                return JSONResponse({"error": "upstream timeout"}, status_code=504)
            out = {k: v for k, v in upstream.headers.items()
                   if k.lower() not in HOP_BY_HOP and k.lower() != "content-encoding"}
            out["x-served-by"] = version
            return Response(upstream.content, status_code=upstream.status_code, headers=out)
        return JSONResponse({"error": f"no replica could serve the request ({last_error})"},
                            status_code=502)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        if state["client"] is not None:
            await state["client"].aclose()

    return Starlette(routes=[Route("/{path:path}", handle, methods=METHODS)], lifespan=lifespan)
