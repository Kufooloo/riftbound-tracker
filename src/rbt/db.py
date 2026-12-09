"""Database helpers: connections, schema setup, collector state and run tracking."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Any, Iterator

import psycopg
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)

SCHEMA_FILE = Path(__file__).resolve().parents[2] / "db" / "init" / "001_schema.sql"


def connect(database_url: str) -> psycopg.Connection:
    return psycopg.connect(database_url, autocommit=False)


def apply_schema(conn: psycopg.Connection, schema_path: Path | None = None) -> None:
    path = schema_path or SCHEMA_FILE
    if not path.exists():  # installed as a package inside the container
        path = Path("/app/db/init/001_schema.sql")
    conn.execute(path.read_text())
    conn.commit()


def get_state(conn: psycopg.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM collector_state WHERE key = %s", (key,)).fetchone()
    return row[0] if row else default


def set_state(conn: psycopg.Connection, key: str, value: Any) -> None:
    conn.execute(
        """
        INSERT INTO collector_state (key, value, updated_at) VALUES (%s, %s, now())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """,
        (key, Jsonb(value)),
    )


class RunCounter:
    def __init__(self) -> None:
        self.items = 0

    def add(self, n: int = 1) -> None:
        self.items += n


@contextlib.contextmanager
def tracked_run(conn: psycopg.Connection, collector: str) -> Iterator[RunCounter]:
    """Record a collector run. Data is committed on success and rolled back on failure."""
    run_id = conn.execute(
        "INSERT INTO collector_run (collector) VALUES (%s) RETURNING id", (collector,)
    ).fetchone()[0]
    conn.commit()
    counter = RunCounter()
    try:
        yield counter
    except Exception as exc:
        conn.rollback()
        conn.execute(
            "UPDATE collector_run SET finished_at = now(), status = 'error', items = %s, error = %s WHERE id = %s",
            (counter.items, f"{type(exc).__name__}: {exc}"[:2000], run_id),
        )
        conn.commit()
        log.exception("collector %s failed", collector)
        raise
    else:
        conn.execute(
            "UPDATE collector_run SET finished_at = now(), status = 'ok', items = %s WHERE id = %s",
            (counter.items, run_id),
        )
        conn.commit()
        log.info("collector %s ok, %d items", collector, counter.items)
