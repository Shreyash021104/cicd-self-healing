"""Store for deployment history, rollout events and the live replica set: the audit
trail the dashboard reads, and the memory a restarted control plane uses to bring
your app back.

Two backends behind one interface, picked from ``DATABASE_URL``:

  sqlite:///relative/path.db  or  sqlite:////absolute/path.db   (default, zero setup)
  postgres://user:pass@host:5432/dbname                         (shared or managed DB)

Queries are written once with ``%s`` placeholders; the SQLite backend rewrites
them to ``?``. Both backends support ``RETURNING`` (SQLite 3.35+).
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Optional

PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS deployments (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  version    text NOT NULL,
  strategy   text NOT NULL DEFAULT 'rolling',
  status     text NOT NULL DEFAULT 'deploying',  -- deploying | deployed | rolled_back | interrupted
  note       text,
  started_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);
CREATE TABLE IF NOT EXISTS events (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  deploy_id  bigint REFERENCES deployments(id) ON DELETE CASCADE,
  kind       text NOT NULL DEFAULT 'rollout',    -- rollout | heal | restore
  message    text NOT NULL,
  ts         timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS live_replicas (
  slot       integer PRIMARY KEY,
  version    text NOT NULL,
  port       integer NOT NULL,
  pid        integer,
  argv       text NOT NULL DEFAULT '[]'
);
-- Every replica the controller starts, until it is switched in or stopped (added
-- 2026-12-18). Rows still here at boot belong to a deploy a crash cut off.
CREATE TABLE IF NOT EXISTS started_replicas (
  port       integer PRIMARY KEY,
  deploy_id  bigint,
  version    text NOT NULL,
  pid        integer,
  argv       text NOT NULL DEFAULT '[]'
);
-- Release record (added 2026-12-15): the spec a deploy ran with and its code snapshot.
ALTER TABLE deployments ADD COLUMN IF NOT EXISTS spec_json text;
ALTER TABLE deployments ADD COLUMN IF NOT EXISTS release_path text;
ALTER TABLE deployments ADD COLUMN IF NOT EXISTS release_bytes bigint;
"""

# Columns added after the first SQLite schema; added on migrate() if missing.
RELEASE_COLUMNS = (("spec_json", "TEXT"), ("release_path", "TEXT"), ("release_bytes", "INTEGER"))

_NOW = "(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
SQLITE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS deployments (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  version     TEXT NOT NULL,
  strategy    TEXT NOT NULL DEFAULT 'rolling',
  status      TEXT NOT NULL DEFAULT 'deploying',
  note        TEXT,
  started_at  TEXT NOT NULL DEFAULT {_NOW},
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  deploy_id  INTEGER REFERENCES deployments(id) ON DELETE CASCADE,
  kind       TEXT NOT NULL DEFAULT 'rollout',
  message    TEXT NOT NULL,
  ts         TEXT NOT NULL DEFAULT {_NOW}
);
CREATE TABLE IF NOT EXISTS live_replicas (
  slot       INTEGER PRIMARY KEY,
  version    TEXT NOT NULL,
  port       INTEGER NOT NULL,
  pid        INTEGER,
  argv       TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS started_replicas (
  port       INTEGER PRIMARY KEY,
  deploy_id  INTEGER,
  version    TEXT NOT NULL,
  pid        INTEGER,
  argv       TEXT NOT NULL DEFAULT '[]'
);
"""


class _BaseStore:
    """Shared queries. Subclasses provide ``_run(sql, params, fetch)`` and ``_script``."""

    backend = "base"

    # -- backend hooks ------------------------------------------------------
    def _run(self, sql: str, params: tuple = (), fetch: str = ""):   # pragma: no cover
        raise NotImplementedError

    def close(self):   # pragma: no cover
        pass

    # -- deployments & events ----------------------------------------------
    def start_deploy(self, version: str, strategy: str) -> int:
        return self._run("INSERT INTO deployments (version, strategy) VALUES (%s,%s) RETURNING id",
                         (version, strategy), "one")["id"]

    def event(self, deploy_id: Optional[int], message: str, kind: str = "rollout"):
        self._run("INSERT INTO events (deploy_id, kind, message) VALUES (%s,%s,%s)",
                  (deploy_id, kind, message))

    def finish_deploy(self, deploy_id: int, status: str, note: str) -> dict:
        return self._run(
            f"UPDATE deployments SET status=%s, note=%s, finished_at={self._now} "
            "WHERE id=%s RETURNING *", (status, note, deploy_id), "one")

    def history(self, limit: int = 20) -> list[dict]:
        rows = self._run("SELECT * FROM deployments ORDER BY id DESC LIMIT %s", (limit,), "all")
        return [{k: v for k, v in r.items() if k != "spec_json"} for r in rows]

    # -- releases -----------------------------------------------------------
    def set_release(self, deploy_id: int, release: dict):
        """Record what a deploy runs: its spec (JSON) and code snapshot folder."""
        self._run("UPDATE deployments SET spec_json=%s, release_path=%s, release_bytes=%s "
                  "WHERE id=%s", (release.get("spec_json"), release.get("path"),
                                  release.get("bytes"), deploy_id))

    def get_deploy(self, deploy_id: int) -> Optional[dict]:
        return self._run("SELECT * FROM deployments WHERE id=%s", (deploy_id,), "one")

    def releases(self, limit: int = 20) -> list[dict]:
        """Successful deploys, newest first: the versions you can roll back to."""
        return self._run("SELECT * FROM deployments WHERE status='deployed' "
                         "ORDER BY id DESC LIMIT %s", (limit,), "all")

    def recent_events(self, limit: int = 40) -> list[dict]:
        return self._run(
            """SELECT e.*, d.version FROM events e
               LEFT JOIN deployments d ON d.id = e.deploy_id
               ORDER BY e.id DESC LIMIT %s""", (limit,), "all")

    def events_for(self, deploy_id: int, limit: int = 200) -> list[dict]:
        """One deploy's events, oldest first: the story a CI job summary shows."""
        return self._run("SELECT * FROM events WHERE deploy_id=%s ORDER BY id LIMIT %s",
                         (deploy_id, limit), "all")

    def last_deployed(self) -> Optional[dict]:
        """The most recent deploy that succeeded: what should be serving right now."""
        return self._run("SELECT * FROM deployments WHERE status='deployed' "
                         "ORDER BY id DESC LIMIT 1", (), "one")

    def mark_interrupted(self) -> int:
        """Deploys still 'deploying' at boot were cut off by a control-plane restart."""
        rows = self._run(
            f"UPDATE deployments SET status='interrupted', finished_at={self._now}, "
            "note='control plane restarted mid-deploy' WHERE status='deploying' RETURNING id",
            (), "all")
        return len(rows)

    # -- live replica set ---------------------------------------------------
    def save_live(self, replicas: list[dict]):
        """Replace the recorded live set: [{version, port, pid, argv}, ...]."""
        self._replace_live([(i, r["version"], r["port"], r.get("pid"), json.dumps(r.get("argv") or []))
                            for i, r in enumerate(replicas)])

    def live(self) -> list[dict]:
        rows = self._run("SELECT * FROM live_replicas ORDER BY slot", (), "all")
        return [{**r, "argv": json.loads(r["argv"] or "[]")} for r in rows]

    # -- replicas started but not (yet) switched in --------------------------
    def record_started(self, deploy_id: Optional[int], version: str, port: int,
                       pid: Optional[int], argv: list[str]):
        """Remember a replica the moment it is started, before it is ready. If the control
        plane dies before the replica is switched in or stopped, the row survives and the
        next boot stops the process instead of leaving it running forever."""
        self._run("DELETE FROM started_replicas WHERE port=%s", (port,))
        self._run("INSERT INTO started_replicas (port, deploy_id, version, pid, argv) "
                  "VALUES (%s,%s,%s,%s,%s)", (port, deploy_id, version, pid, json.dumps(argv)))

    def forget_started(self, ports: list[int]):
        for port in ports:
            self._run("DELETE FROM started_replicas WHERE port=%s", (port,))

    def started(self) -> list[dict]:
        rows = self._run("SELECT * FROM started_replicas ORDER BY port", (), "all")
        return [{**r, "argv": json.loads(r["argv"] or "[]")} for r in rows]

    def previous_release(self, deploy_id: int) -> Optional[dict]:
        """The newest successful deploy before ``deploy_id``: what it replaced."""
        return self._run("SELECT * FROM deployments WHERE status='deployed' AND id < %s "
                         "ORDER BY id DESC LIMIT 1", (deploy_id,), "one")

    def reset(self):
        """Delete all data (tests and `python -m app reset`)."""
        for table in ("started_replicas", "live_replicas", "events", "deployments"):
            self._run(f"DELETE FROM {table}")


class PostgresStore(_BaseStore):
    backend = "postgres"
    _now = "now()"

    def __init__(self, database_url: str):
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool
        conninfo = database_url.replace("postgres://", "postgresql://", 1)
        self.pool = ConnectionPool(conninfo, min_size=1, max_size=6, open=True,
                                   kwargs={"row_factory": dict_row})

    def close(self):
        self.pool.close()

    def migrate(self):
        with self.pool.connection() as conn:
            conn.execute(PG_SCHEMA)

    def _run(self, sql, params=(), fetch=""):
        with self.pool.connection() as conn:
            cur = conn.execute(sql, params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return None

    def _replace_live(self, rows):
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM live_replicas")
            for row in rows:
                conn.execute("INSERT INTO live_replicas (slot, version, port, pid, argv) "
                             "VALUES (%s,%s,%s,%s,%s)", row)


class SqliteStore(_BaseStore):
    """One connection guarded by a lock: the control plane writes a handful of rows
    per deploy, so this is plenty, and it needs no server."""

    backend = "sqlite"
    _now = _NOW

    def __init__(self, database_url: str):
        path = database_url[len("sqlite:///"):] or ":memory:"
        if path != ":memory:":
            Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None,
                                    timeout=10)
        self.conn.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
        self.conn.execute("PRAGMA foreign_keys=ON")
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")

    def close(self):
        with self._lock:
            self.conn.close()

    def migrate(self):
        with self._lock:
            self.conn.executescript(SQLITE_SCHEMA)
            have = {r["name"] for r in self.conn.execute("PRAGMA table_info(deployments)")}
            for name, kind in RELEASE_COLUMNS:
                if name not in have:      # database created by an older version
                    self.conn.execute(f"ALTER TABLE deployments ADD COLUMN {name} {kind}")

    def _run(self, sql, params=(), fetch=""):
        with self._lock:
            cur = self.conn.execute(sql.replace("%s", "?"), params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return None

    def _replace_live(self, rows):
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.execute("DELETE FROM live_replicas")
                self.conn.executemany("INSERT INTO live_replicas (slot, version, port, pid, argv) "
                                      "VALUES (?,?,?,?,?)", rows)
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise


def open_store(database_url: str) -> _BaseStore:
    if database_url.startswith("sqlite:"):
        if not database_url.startswith("sqlite:///"):
            raise ValueError("SQLite URLs look like sqlite:///relative.db or sqlite:////abs/path.db")
        return SqliteStore(database_url)
    if database_url.startswith(("postgres://", "postgresql://")):
        return PostgresStore(database_url)
    raise ValueError("DATABASE_URL must start with sqlite:/// or postgres://")


# Backwards-compatible name used by older scripts and tests.
Store = open_store
