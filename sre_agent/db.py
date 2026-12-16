"""Database connections and schema migrations."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from importlib.resources import files

import boto3
import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.conninfo import conninfo_to_dict

from sre_agent.agent import SERIALIZER
from sre_agent.settings import Settings

_LOCK = "hashtext('sre_agent.migrate')"


@cache
def _rds(region: str):
    return boto3.client("rds", region_name=region)


def _sign_in(settings: Settings) -> dict:
    """On AWS there is no database password. Each connection gets a token instead, made from this
    program's AWS identity and valid for 15 minutes (RDS IAM database authentication). Making it is
    local signing, not a call to AWS. Locally, the password in the URL is used as before."""
    if not settings.database_iam_auth:
        return {}
    parts = conninfo_to_dict(settings.database_url)
    # The token works for 15 minutes, so it's only sent to a server whose certificate has been checked.
    if parts.get("sslmode") != "verify-full" or not parts.get("sslrootcert"):
        raise ValueError(
            "IAM sign-in needs sslmode=verify-full and sslrootcert in SRE_DATABASE_URL, "
            "so the token only goes to the real database"
        )
    if "password" in parts:
        raise ValueError("With IAM sign-in, SRE_DATABASE_URL must not contain a password")
    region = os.environ.get("AWS_REGION")
    if not region:
        raise ValueError("IAM sign-in to the database needs AWS_REGION")
    token = _rds(region).generate_db_auth_token(
        DBHostname=parts["host"],
        Port=int(parts.get("port", 5432)),
        DBUsername=parts["user"],
        Region=region,
    )
    return {"password": token}


def connect(settings: Settings) -> psycopg.Connection:
    return psycopg.connect(settings.database_url, connect_timeout=5, **_sign_in(settings))


@contextmanager
def checkpoints(settings: Settings) -> Iterator[PostgresSaver]:
    """Where LangGraph keeps investigations that are paused for a decision."""
    with psycopg.connect(
        settings.database_url,
        autocommit=True,
        prepare_threshold=0,
        connect_timeout=5,
        **_sign_in(settings),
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
