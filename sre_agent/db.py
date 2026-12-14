"""Database connection and schema migrations."""

from importlib.resources import files

import psycopg

from sre_agent.settings import Settings


def connect(settings: Settings) -> psycopg.Connection:
    return psycopg.connect(settings.database_url, connect_timeout=5)


def migrate(connection: psycopg.Connection) -> list[str]:
    """Apply any migrations that haven't run yet, in name order, and return their names."""
    scripts = sorted(
        (f for f in files("sre_agent").joinpath("migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    applied = []
    with connection.transaction():
        # Stops two processes from migrating at the same time.
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('sre_agent.migrate'))")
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
    return applied
