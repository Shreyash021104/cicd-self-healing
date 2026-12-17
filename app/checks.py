"""Run one HTTP check (a spec ``Probe``) and explain the result in one line.

Used for readiness (the health probe), the post-deploy smoke test and
``python -m app smoke``. A check can send any method, headers and body, and can
expect a status code, a piece of text in the body, JSON fields with exact values,
and an answer within ``max_ms``. When it fails, ``CheckResult.reason`` says what
was expected and what came back, for example::

    POST /api/orders: JSON status: expected "ok", got "error" (HTTP 200, 12 ms)

Header values can reference the deployer's environment as ``${NAME}`` so tokens
never have to be written into deploy.yaml. Header values are never included in a
reason or an event, and neither is the request body.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass

import httpx

from .spec import Probe

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MISSING = object()
# Enough to find a JSON field or a short marker; bigger bodies are cut, not buffered.
MAX_BODY_BYTES = 1_000_000


@dataclass
class CheckResult:
    check: str               # "GET /work" or the check's name
    ok: bool
    status: int | None       # None when no HTTP answer came back
    ms: float | None
    reason: str              # "" when ok

    def to_dict(self) -> dict:
        return asdict(self)


def expand_headers(headers: dict[str, str], env: dict[str, str] | None = None) -> dict[str, str]:
    """Replace ``${NAME}`` in header values with the deployer's environment.
    Raises KeyError(NAME) when a referenced variable is not set."""
    env = os.environ if env is None else env
    out = {}
    for k, v in headers.items():
        def sub(m: re.Match) -> str:
            if m.group(1) not in env:
                raise KeyError(m.group(1))
            return env[m.group(1)]
        out[k] = _ENV_REF.sub(sub, v)
    return out


def json_path(data, path: str):
    """Follow a dotted path such as ``items.0.id`` into parsed JSON.
    Returns ``_MISSING`` when any step does not exist."""
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.lstrip("-").isdigit() and -len(cur) <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


def _show(v) -> str:
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 60 else s[:57] + "..."


def _same(expected, got) -> bool:
    # YAML `count: 3` must match JSON 3 and 3.0, but True must not match 1.
    if isinstance(expected, bool) or isinstance(got, bool):
        return type(expected) is type(got) and expected == got
    return expected == got


def evaluate(probe: Probe, status: int, body: bytes, ms: float) -> str:
    """Return "" if the answer meets every expectation, else the first problem."""
    if status != probe.expect_status:
        return f"expected HTTP {probe.expect_status}, got {status}"
    if probe.max_ms is not None and ms > probe.max_ms:
        return f"answered in {ms:.0f} ms, limit {probe.max_ms:g} ms"
    text = body.decode("utf-8", errors="replace")
    if probe.expect_text is not None and probe.expect_text not in text:
        snippet = " ".join(text.split())[:60]
        return f"body does not contain {_show(probe.expect_text)} (body starts {_show(snippet)})"
    if probe.expect_json:
        try:
            data = json.loads(text)
        except ValueError:
            return "expected a JSON body, got something that is not JSON"
        for path, want in probe.expect_json.items():
            got = json_path(data, path)
            if got is _MISSING:
                return f"JSON {path}: missing"
            if not _same(want, got):
                return f"JSON {path}: expected {_show(want)}, got {_show(got)}"
    return ""


def run_check(probe: Probe, base_url: str, *, env: dict[str, str] | None = None,
              client: httpx.Client | None = None, timeout: float | None = None) -> CheckResult:
    """Send ``probe`` to ``base_url`` (for example http://127.0.0.1:9201) and judge it."""
    label = probe.label()
    try:
        headers = expand_headers(probe.headers, env)
    except KeyError as e:
        return CheckResult(label, False, None, None,
                           f"header needs ${{{e.args[0]}}}, which is not set on the deployer")
    kwargs: dict = {"headers": headers}
    if isinstance(probe.body, (dict, list)):
        kwargs["json"] = probe.body
    elif probe.body is not None:
        kwargs["content"] = probe.body.encode()
    url = base_url.rstrip("/") + probe.path
    t0 = time.perf_counter()
    try:
        c = client or httpx
        with c.stream(probe.method, url, timeout=timeout or probe.timeout, **kwargs) as r:
            body = b""
            if probe.method != "HEAD" and (probe.expect_text is not None or probe.expect_json):
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) >= MAX_BODY_BYTES:
                        break
            else:
                r.close()
            status = r.status_code
    except httpx.TimeoutException:
        return CheckResult(label, False, None, None,
                           f"no answer within {timeout or probe.timeout:g} s")
    except httpx.HTTPError as e:
        return CheckResult(label, False, None, None, f"cannot connect ({e.__class__.__name__})")
    ms = (time.perf_counter() - t0) * 1000
    problem = evaluate(probe, status, body, ms)
    if not problem:
        reason = ""
    elif status != probe.expect_status:          # the status is already in the problem
        reason = f"{problem} ({ms:.0f} ms)"
    else:
        reason = f"{problem} (HTTP {status}, {ms:.0f} ms)"
    return CheckResult(label, not problem, status, round(ms, 1), reason)


def describe(probe: Probe) -> str:
    """What a check expects, in words (for the CLI and the dashboard)."""
    parts = [f"HTTP {probe.expect_status}"]
    if probe.expect_text is not None:
        parts.append(f"body contains {_show(probe.expect_text)}")
    for path, want in (probe.expect_json or {}).items():
        parts.append(f"{path} = {_show(want)}")
    if probe.max_ms is not None:
        parts.append(f"under {probe.max_ms:g} ms")
    return ", ".join(parts)
