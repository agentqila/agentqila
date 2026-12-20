"""A fresh, empty Postgres database per test, created from CC_TEST_POSTGRES_DSN and dropped afterwards.
Never the user's database: the name is always random and never `ccdb`."""
from __future__ import annotations

import contextlib
import os
import uuid

import pytest

from _isolate import ensure_throwaway

ensure_throwaway()  # dashboard and key state never in the real ~/.context-compiler, with or without conftest.py

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


@contextlib.contextmanager
def scratch_dsn(prefix: str = "cc_sec"):
    import psycopg
    name = f"{prefix}_{uuid.uuid4().hex[:10]}"
    assert name != "ccdb"
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    try:
        yield psycopg.conninfo.make_conninfo(POSTGRES_DSN, dbname=name)
    finally:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
