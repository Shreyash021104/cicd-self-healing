"""Environment-driven configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Zero-setup default: a SQLite file next to the code. Set a postgres:// URL to use Postgres.
DEFAULT_DB = f"sqlite:///{ROOT / '.data' / 'deploy.db'}"


@dataclass(frozen=True)
class Config:
    database_url: str = os.getenv("DATABASE_URL", DEFAULT_DB)
    api_host: str = os.getenv("API_HOST", "127.0.0.1")
    api_port: int = int(os.getenv("API_PORT", "8097"))

    replicas: int = int(os.getenv("REPLICAS", "3"))
    pod_base_port: int = int(os.getenv("POD_BASE_PORT", "9200"))

    # Rolling update tuning
    readiness_timeout: float = float(os.getenv("READINESS_TIMEOUT", "8"))
    readiness_interval: float = float(os.getenv("READINESS_INTERVAL", "0.3"))
    smoke_attempts: int = int(os.getenv("SMOKE_ATTEMPTS", "3"))

    # How long retired replicas keep serving in-flight requests after a switch.
    drain_seconds: float = float(os.getenv("DRAIN_SECONDS", "1"))

    # Traffic proxy: the one address your users hit (forwards to the live version).
    proxy_host: str = os.getenv("PROXY_HOST", "127.0.0.1")
    proxy_port: int = int(os.getenv("PROXY_PORT", "8098"))

    # Path to a deploy.yaml describing YOUR app. Empty -> the built-in sample service.
    deploy_spec: str = os.getenv("DEPLOY_SPEC", "")

    # If set, POST /api/deploy and /api/crash require "Authorization: Bearer <token>".
    api_token: str = os.getenv("DEPLOY_API_TOKEN", "")

    # Seconds between synthetic requests sent through the proxy (0 disables the probe).
    traffic_probe_interval: float = float(os.getenv("TRAFFIC_PROBE_INTERVAL", "0.25"))

    # On start, bring back what was serving before a restart: adopt replicas that are
    # still running, or redeploy the last good version if they are gone.
    restore_on_boot: bool = os.getenv("RESTORE_ON_BOOT", "1").lower() not in ("0", "false", "no", "")

    # Canary defaults, used by `deploy --canary` when deploy.yaml has no `canary:` section.
    # Tuned for the dashboard demo (the probe sends about 4 requests per second).
    canary_steps: str = os.getenv("CANARY_STEPS", "25,50")
    canary_step_seconds: float = float(os.getenv("CANARY_STEP_SECONDS", "10"))
    canary_max_error_rate: float = float(os.getenv("CANARY_MAX_ERROR_RATE", "0.05"))
    canary_min_requests: int = int(os.getenv("CANARY_MIN_REQUESTS", "5"))
    # Latency gate: canary p95 at most this much slower than stable ("" turns it off),
    # differences under the slack never fail, and an optional hard ceiling in ms.
    canary_max_p95_increase: str = os.getenv("CANARY_MAX_P95_INCREASE", "0.5")
    canary_latency_slack_ms: float = float(os.getenv("CANARY_LATENCY_SLACK_MS", "25"))
    canary_max_p95_ms: str = os.getenv("CANARY_MAX_P95_MS", "")

    # Immutable releases: each deploy copies your app folder here and runs from the copy,
    # so self-healing, restore and rollback start exactly the code that was deployed.
    releases_dir: str = os.getenv("RELEASES_DIR", str(ROOT / ".data" / "releases"))

    # Liveness monitor
    liveness_interval: float = float(os.getenv("LIVENESS_INTERVAL", "2"))


cfg = Config()
