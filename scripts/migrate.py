"""Apply the schema. For Postgres, also create the database if it is missing.
SQLite (the default) needs no setup: the file is created on first use. Idempotent."""
from __future__ import annotations

import os
import sys
from urllib.parse import urlparse

import psycopg

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.config import cfg  # noqa: E402
from app.db import open_store  # noqa: E402


def main():
    if not cfg.database_url.startswith("sqlite:"):
        _create_pg_database()
    store = open_store(cfg.database_url)
    store.migrate()
    store.close()
    print(f"schema applied ({store.backend})")


def _create_pg_database():
    url = urlparse(cfg.database_url.replace("postgres://", "postgresql://", 1))
    dbname = url.path.lstrip("/") or "deploydb"
    admin = url._replace(path="/postgres").geturl()
    with psycopg.connect(admin, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (dbname,)).fetchone():
            conn.execute(f'CREATE DATABASE "{dbname}"')
            print(f"created database {dbname}")


if __name__ == "__main__":
    main()
