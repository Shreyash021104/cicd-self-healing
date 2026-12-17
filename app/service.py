"""The sample application being deployed — a tiny HTTP service, one instance per
"pod". It exposes the two endpoints a real deploy pipeline probes:

  GET /health  — the readiness/liveness probe (is the pod up and serving?)
  GET /work    — the critical business path the post-deploy SMOKE TEST hits

Two failure modes can be injected via env, to model the two ways a deploy goes
bad:
  BROKEN_HEALTH=1 — /health never returns 200 (readiness gate never opens)
  BROKEN_WORK=1   — /health is fine but /work 500s (looks healthy, but the
                    critical path is broken — exactly what a smoke test catches)
  FLAKY_WORK=N    — every Nth /work request 500s, the first one succeeds. Passes
                    readiness AND the smoke test, fails real users under load:
                    the case only a canary with an error-rate gate catches.
  WRONG_WORK=1    — /work answers 200 quickly but with the wrong result. Passes a
                    status-only check; a smoke check with expect_json catches it.
  SLOW_WORK_MS=N  — /work answers correctly but N ms late. Passes readiness and the
                    smoke test with 0 errors: the case only a latency gate catches.
"""
from __future__ import annotations

import asyncio
import os

from fastapi import FastAPI, Response

VERSION = os.getenv("VERSION", "v1")
BROKEN_HEALTH = os.getenv("BROKEN_HEALTH") == "1"
BROKEN_WORK = os.getenv("BROKEN_WORK") == "1"
FLAKY_EVERY = int(os.getenv("FLAKY_WORK") or 0)
SLOW_MS = float(os.getenv("SLOW_WORK_MS") or 0)
WRONG_WORK = os.getenv("WRONG_WORK") == "1"
_calls = {"n": 0}

app = FastAPI()


@app.get("/health")
async def health():
    if BROKEN_HEALTH:
        return Response('{"ok":false}', status_code=503, media_type="application/json")
    return {"ok": True, "version": VERSION}


@app.get("/work")
async def work():
    if BROKEN_WORK:
        return Response('{"error":"critical path broken"}', status_code=500,
                        media_type="application/json")
    if WRONG_WORK:
        return {"result": "error", "detail": "price lookup returned nothing",
                "version": VERSION}
    if SLOW_MS > 0:
        await asyncio.sleep(SLOW_MS / 1000)
    _calls["n"] += 1
    if FLAKY_EVERY > 0 and _calls["n"] % FLAKY_EVERY == 0:
        return Response('{"error":"intermittent failure"}', status_code=500,
                        media_type="application/json")
    return {"result": "ok", "version": VERSION}


@app.get("/version")
async def version():
    return {"version": VERSION}
