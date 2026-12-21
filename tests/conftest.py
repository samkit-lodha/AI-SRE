"""A real database for the tests that need one. They are skipped if it isn't reachable, except on GitHub,
where the workflow provides one (tests/needs.py)."""

import psycopg
import pytest
from pydantic import SecretStr

from sre_agent import db
from sre_agent.settings import Settings
from tests.needs import missing

TOKEN = "test-token"


@pytest.fixture(scope="session")
def settings():
    """A database of its own, so tests never touch saved incidents."""
    real = Settings()
    try:
        admin = psycopg.connect(real.database_url, autocommit=True, connect_timeout=2)
    except psycopg.OperationalError:
        missing("the database isn't reachable; run `make connect`")
    with admin:
        admin.execute("DROP DATABASE IF EXISTS sre_test")
        admin.execute("CREATE DATABASE sre_test")
        test = real.model_copy(
            update={
                "database_url": real.database_url.rsplit("/", 1)[0] + "/sre_test",
                "webhook_token": SecretStr(TOKEN),
            }
        )
        db.migrate(test)
        yield test
        admin.execute("DROP DATABASE sre_test WITH (FORCE)")


@pytest.fixture
def connection(settings):
    with db.connect(settings) as connection:
        connection.autocommit = True
        connection.execute(
            "TRUNCATE incidents, alerts, investigations, tool_calls, approvals, pauses, fixes, verifications,"
            " memories, decisions, clusters, checkpoints, checkpoint_blobs, checkpoint_writes"
        )
        yield connection
