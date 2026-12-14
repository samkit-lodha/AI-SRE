"""The queue is mostly SQL, so these tests use a real database. They are skipped if it isn't reachable."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from sre_agent import db, server, store
from sre_agent.agent import Investigation
from sre_agent.alerts import parse
from sre_agent.diagnosis import Diagnosis
from sre_agent.settings import Settings

START = datetime(2026, 1, 1, 12, tzinfo=UTC)


@pytest.fixture(scope="module")
def settings():
    """A database of its own, so tests never touch saved incidents."""
    real = Settings()
    try:
        admin = psycopg.connect(real.database_url, autocommit=True, connect_timeout=2)
    except psycopg.OperationalError:
        pytest.skip("the database isn't reachable; run `make connect`")
    with admin:
        admin.execute("DROP DATABASE IF EXISTS sre_test")
        admin.execute("CREATE DATABASE sre_test")
        yield real.model_copy(update={"database_url": real.database_url.rsplit("/", 1)[0] + "/sre_test"})
        admin.execute("DROP DATABASE sre_test WITH (FORCE)")


@pytest.fixture
def connection(settings):
    with db.connect(settings) as connection:
        db.migrate(connection)
        connection.commit()
        connection.autocommit = True
        connection.execute("TRUNCATE incidents, investigations, tool_calls")
        yield connection


def payload(fingerprint="f1", status="firing", minutes=0, **labels) -> dict:
    return {
        "fingerprint": fingerprint,
        "status": status,
        "labels": {"alertname": "HighErrorRate", "namespace": "shop", "service": "shop"} | labels,
        "annotations": {},
        "startsAt": (START + timedelta(minutes=minutes)).isoformat(),
    }


def statuses(connection) -> list[str]:
    return [s for (s,) in connection.execute("SELECT status FROM investigations ORDER BY id")]


def test_a_repeated_alert_is_investigated_once(connection):
    assert store.receive(connection, parse(payload())) is True
    assert store.receive(connection, parse(payload())) is False
    assert statuses(connection) == ["queued"]


def test_an_alert_that_comes_back_is_new_even_if_resolved_was_never_received(connection):
    store.receive(connection, parse(payload()))
    assert store.receive(connection, parse(payload(minutes=30))) is True
    assert connection.execute("SELECT count(*) FROM incidents WHERE resolved_at IS NULL").fetchone()[0] == 1


def test_jobs_are_taken_once_in_order(connection):
    store.receive(connection, parse(payload("f1")))
    store.receive(connection, parse(payload("f2", alertname="HighLatency")))
    names = [store.take_job(connection, "m", 20).alert.name for _ in range(2)]
    assert names == ["HighErrorRate", "HighLatency"]
    assert store.take_job(connection, "m", 20) is None


def test_the_hourly_limit_leaves_work_in_the_queue(connection):
    for number in range(3):
        store.receive(connection, parse(payload(f"f{number}")))
    assert [store.take_job(connection, "m", 2) is not None for _ in range(3)] == [True, True, False]
    assert statuses(connection) == ["running", "running", "queued"]


def test_unfinished_work_is_retried_once_then_given_up(connection):
    store.receive(connection, parse(payload()))
    store.take_job(connection, "m", 20)
    assert store.recover(connection) == 1
    assert statuses(connection) == ["failed", "queued"]
    store.take_job(connection, "m", 20)
    store.recover(connection)
    assert statuses(connection) == ["failed", "failed"]


class Model:
    model_id = "m"


def test_the_worker_saves_results_and_survives_errors(connection, settings, monkeypatch):
    diagnosis = Diagnosis(outcome="inconclusive", root_cause="x", confidence="low", evidence=[])
    outcomes = [RuntimeError("boom"), Investigation(diagnosis, [], [], 5, 1, 0.1)]

    def investigate(*_):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(server, "investigate", investigate)
    store.receive(connection, parse(payload()))
    assert server.work_once(connection, Model, None, settings) is True
    assert server.work_once(connection, Model, None, settings) is True
    assert server.work_once(connection, Model, None, settings) is False
    assert statuses(connection) == ["failed", "inconclusive"]


def test_webhook(connection, settings, monkeypatch):
    monkeypatch.setattr(server, "work", lambda settings, stopping: stopping.wait())
    messages = [
        payload("f1"),
        payload("f2", namespace="monitoring"),  # not ours
        {"status": "firing"},  # unreadable
    ]
    with TestClient(server.create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.post("/alerts", json={"alerts": messages}).json() == {"opened": 1}
        client.post("/alerts", json={"alerts": [payload("f1", status="resolved")]})
        assert client.post("/alerts", json={"nonsense": 1}).status_code == 422
    assert connection.execute("SELECT count(*) FROM incidents WHERE resolved_at IS NULL").fetchone()[0] == 0
