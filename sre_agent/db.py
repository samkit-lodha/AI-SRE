"""Database connections and schema migrations."""

from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver

from sre_agent.agent import SERIALIZER
from sre_agent.settings import Settings

_LOCK = "hashtext('sre_agent.migrate')"


def connect(settings: Settings) -> psycopg.Connection:
    return psycopg.connect(settings.database_url, connect_timeout=5)


@contextmanager
def checkpoints(settings: Settings) -> Iterator[PostgresSaver]:
    """Where LangGraph keeps investigations that are paused for a decision."""
    with psycopg.connect(
        settings.database_url, autocommit=True, prepare_threshold=0, connect_timeout=5
    ) as connection:
        yield PostgresSaver(connection, serde=SERIALIZER)


def migrate(settings: Settings) -> list[str]:
    """Apply any of our migrations that haven't run yet, in name order, then LangGraph's own.
    Returns the names of ours that ran."""
    scripts = sorted(
        (f for f in files("sre_agent").joinpath("migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    applied = []
    with connect(settings) as connection, connection.transaction():
        # Stops two processes from migrating at the same time.
        connection.execute(f"SELECT pg_advisory_xact_lock({_LOCK})")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations"
            " (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {name for (name,) in connection.execute("SELECT name FROM schema_migrations")}
        for script in scripts:
            if script.name in done:
                continue
            connection.execute(script.read_text())
            connection.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (script.name,))
            applied.append(script.name)

    # LangGraph builds some indexes CONCURRENTLY, which can't run inside a transaction.
    with checkpoints(settings) as saver:
        saver.conn.execute(f"SELECT pg_advisory_lock({_LOCK})")
        try:
            saver.setup()
        finally:
            saver.conn.execute(f"SELECT pg_advisory_unlock({_LOCK})")
    return applied
