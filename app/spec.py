"""Deployment spec: describes YOUR app so the controller can roll it out.

A spec is a small YAML file (``deploy.yaml``). The controller re-reads it on
every deploy, so changing the command, env or probe paths and deploying again
rolls the change out with the same readiness -> smoke -> switch -> rollback
safety as code changes.

    name: hello
    command: ["{python}", "examples/hello/app.py"]   # or a single string
    replicas: 2
    env: {GREETING: "hi"}
    health: {path: /health}
    smoke:
      - {path: /, expect_status: 200}
    canary: {steps: [10, 50], step_seconds: 30}      # optional, see Canary
    release: {keep: 5}                               # optional, see Release

Each replica gets its own port: ``{port}`` in the command is replaced with it
and it is also exported as ``$PORT``. ``{python}`` is replaced with the Python
interpreter running the controller. No spec given -> the built-in sample
service (``app/service.py``) is deployed, which is what the demo uses.
"""
from __future__ import annotations

import shlex
import sys
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from .bundle import DEFAULT_EXCLUDE

ROOT = Path(__file__).resolve().parent.parent


class SpecError(ValueError):
    """The spec file is missing or invalid. The message is safe to show users."""


class Probe(BaseModel):
    path: str = "/health"
    expect_status: int = Field(200, ge=100, le=599)

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        if not v.startswith("/") or "://" in v or any(c.isspace() for c in v):
            raise ValueError("probe path must be a URL path starting with '/'")
        return v


class Canary(BaseModel):
    """Canary release: after readiness and the smoke test pass, send only a slice of
    real user traffic to the new version, compare its error rate and its p95 latency
    with the stable version's, and switch fully only if it holds up.

        canary:
          steps: [10, 50]        # % of traffic per step, increasing
          step_seconds: 30       # how long each step is watched
          max_error_rate: 0.05   # canary may fail at most 5 points more than stable
          min_requests: 20       # below this, any canary failure fails the canary
          max_p95_increase: 0.5  # canary p95 may be at most 50% slower than stable
          latency_slack_ms: 25   # ...but differences under 25 ms never fail it
          max_p95_ms: 800        # optional hard ceiling on the canary's p95
    """
    steps: list[int] = Field(default_factory=lambda: [10, 50], min_length=1, max_length=10)
    step_seconds: float = Field(30, gt=0, le=3600)
    max_error_rate: float = Field(0.05, ge=0, le=1)
    min_requests: int = Field(20, ge=1, le=1_000_000)
    # Latency gate. Relative to stable by default (a slow shared database slows both
    # versions and does not blame the new code); null turns the relative check off.
    max_p95_increase: float | None = Field(0.5, ge=0, le=100)
    latency_slack_ms: float = Field(25, ge=0, le=60_000)
    max_p95_ms: float | None = Field(None, gt=0, le=600_000)

    @field_validator("steps")
    @classmethod
    def _steps(cls, v: list[int]) -> list[int]:
        if any(not 1 <= s <= 99 for s in v):
            raise ValueError("each canary step is a percentage from 1 to 99")
        if any(b <= a for a, b in zip(v, v[1:])):
            raise ValueError("canary steps must increase, for example [10, 50]")
        return v

    def latency_limit_ms(self, stable_p95_ms: float | None) -> float | None:
        """The highest canary p95 (ms) that still passes, or None if latency is not
        judged (no rule set, or no stable p95 for the relative rule and no ceiling)."""
        limits = []
        if self.max_p95_increase is not None and stable_p95_ms is not None:
            limits.append(max(stable_p95_ms * (1 + self.max_p95_increase),
                              stable_p95_ms + self.latency_slack_ms))
        if self.max_p95_ms is not None:
            limits.append(self.max_p95_ms)
        return min(limits) if limits else None

    def describe_latency(self) -> str:
        parts = []
        if self.max_p95_increase is not None:
            parts.append(f"p95 at most +{self.max_p95_increase:.0%} over stable "
                         f"with gaps under {self.latency_slack_ms:g} ms ignored")
        if self.max_p95_ms is not None:
            parts.append(f"p95 at most {self.max_p95_ms:g} ms")
        return ", ".join(parts) or "latency not judged"

    def describe(self) -> str:
        return (f"steps {'/'.join(f'{s}%' for s in self.steps)}, {self.step_seconds:g}s each, "
                f"max error rate +{self.max_error_rate:.0%} over stable, "
                f"{self.describe_latency()}, min {self.min_requests} requests")


class Release(BaseModel):
    """Immutable releases: on every deploy the app's folder (``cwd``) is copied into
    its own release folder and the replicas run from that copy. Self-healing, restore
    after a restart and rollback then always start exactly the code that version was
    deployed with, not whatever is on disk at the time.

        release:
          snapshot: true        # default for your own app
          exclude: [.git, "*.log"]   # names or glob patterns, matched at any depth
          keep: 5               # successful releases kept on disk for rollback
          max_mb: 500           # refuse to deploy a folder bigger than this
    """
    snapshot: bool = True
    exclude: list[str] = Field(default_factory=lambda: list(DEFAULT_EXCLUDE), max_length=100)
    keep: int = Field(5, ge=1, le=100)
    max_mb: float = Field(500, gt=0, le=100_000)

    @field_validator("exclude")
    @classmethod
    def _exclude(cls, v: list[str]) -> list[str]:
        if any(not p or "/" in p.strip("/") or p in (".", "..") for p in v):
            raise ValueError("exclude entries are file or folder names or glob patterns "
                             "such as node_modules or *.log, without '/'")
        return [p.strip("/") for p in v]


class Spec(BaseModel):
    name: str = Field("app", min_length=1, max_length=64)
    command: list[str]
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    replicas: int = Field(3, ge=1, le=32)
    health: Probe = Field(default_factory=Probe)
    # Critical-path checks run against every new replica after all are ready.
    # Empty -> the health probe doubles as the smoke test.
    smoke: list[Probe] = Field(default_factory=list)
    # Present -> deploys are canary releases by default (`deploy --no-canary` skips it).
    canary: Canary | None = None
    release: Release = Field(default_factory=Release)

    @field_validator("command", mode="before")
    @classmethod
    def _command(cls, v):
        if isinstance(v, str):
            v = shlex.split(v)
        if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v):
            raise ValueError("command must be a non-empty string or list of strings")
        return v

    @field_validator("env", mode="before")
    @classmethod
    def _env(cls, v):
        if v is None:
            return {}
        if not isinstance(v, dict):
            raise ValueError("env must be a mapping of NAME: value")
        # YAML turns `PORT: 80` into an int; env values must be strings.
        return {str(k): "" if val is None else str(val) for k, val in v.items()}

    def smoke_probes(self) -> list[Probe]:
        return self.smoke or [self.health]

    def argv(self, port: int) -> list[str]:
        return [a.replace("{port}", str(port)).replace("{python}", sys.executable)
                for a in self.command]

    def workdir(self, base: Path) -> str:
        if not self.cwd:
            return str(base)
        p = Path(self.cwd)
        return str(p if p.is_absolute() else (base / p).resolve())


def default_spec(replicas: int = 3) -> Spec:
    """The built-in sample service: what the demo dashboard deploys."""
    return Spec(
        name="sample-service",
        command=["{python}", "-m", "uvicorn", "app.service:app", "--host", "127.0.0.1",
                 "--port", "{port}", "--log-level", "error"],
        cwd=str(ROOT), replicas=replicas,
        health=Probe(path="/health"), smoke=[Probe(path="/work")],
        # The sample's code ships inside the deployer itself, so there is nothing to copy.
        release=Release(snapshot=False),
    )


def parse_spec(text: str, source: str = "spec") -> Spec:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SpecError(f"{source}: not valid YAML ({e.__class__.__name__})") from None
    if not isinstance(data, dict):
        raise SpecError(f"{source}: expected a YAML mapping at the top level")
    try:
        return Spec.model_validate(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'spec'}: {err['msg']}" for err in e.errors())
        raise SpecError(f"{source}: {problems}") from None


def load_spec(path: str | Path) -> Spec:
    p = Path(path)
    try:
        text = p.read_text()
    except OSError as e:
        raise SpecError(f"cannot read spec {p}: {e.strerror}") from None
    spec = parse_spec(text, str(p))
    # Commands (and a relative cwd) resolve from the spec file's folder, like docker-compose.
    return spec.model_copy(update={"cwd": spec.workdir(p.resolve().parent)})
