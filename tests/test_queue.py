"""The queue is mostly SQL, so these tests use a real database. They are skipped if it isn't reachable."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from sre_agent import db, server, store
from sre_agent.agent import Investigation
from sre_agent.alerts import parse
from sre_agent.diagnosis import Diagnosis
from sre_agent.settings import Settings

START = datetime(2026, 1, 1, 12, tzinfo=UTC)
TOKEN = "test-token"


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
        yield real.model_copy(
            update={
                "database_url": real.database_url.rsplit("/", 1)[0] + "/sre_test",
                "webhook_token": SecretStr(TOKEN),
            }
        )
        admin.execute("DROP DATABASE sre_test WITH (FORCE)")


@pytest.fixture
def connection(settings):
    with db.connect(settings) as connection:
        db.migrate(connection)
        connection.commit()
        connection.autocommit = True
        connection.execute("TRUNCATE incidents, alerts, investigations, tool_calls")
        yield connection


def payload(fingerprint="f1", status="firing", minutes=0, **labels) -> dict:
    return {
        "fingerprint": fingerprint,
        "status": status,
        "labels": {"alertname": "HighErrorRate", "namespace": "shop", "service": "shop"} | labels,
        "annotations": {},
        "startsAt": (START + timedelta(minutes=minutes)).isoformat(),
    }


def pod_alert(fingerprint: str, pod: str) -> dict:
    """Pod alerts carry the collector's name in the service label, like the real ones."""
    labels = {"alertname": "ContainerOOMKilled", "service": "kube-state-metrics", "container": "shop"}
    return payload(fingerprint, pod=pod, severity="critical", **labels)


def statuses(connection) -> list[str]:
    return [s for (s,) in connection.execute("SELECT status FROM investigations ORDER BY id")]


def open_incidents(connection) -> list[tuple[str, int]]:
    """Each open incident's problem, and how many of its alerts are still firing."""
    return connection.execute(
        "SELECT i.key, count(a.id) FILTER (WHERE a.resolved_at IS NULL) FROM incidents i"
        " JOIN alerts a ON a.incident_id = i.id WHERE i.resolved_at IS NULL GROUP BY i.id ORDER BY i.id"
    ).fetchall()


def test_a_repeated_alert_is_investigated_once(connection):
    assert store.receive(connection, parse(payload())) is True
    assert store.receive(connection, parse(payload())) is False
    assert statuses(connection) == ["queued"]


def test_an_alert_that_comes_back_is_new_even_if_resolved_was_never_received(connection):
    store.receive(connection, parse(payload()))
    assert store.receive(connection, parse(payload(minutes=30))) is True
    assert open_incidents(connection) == [("HighErrorRate/shop/shop", 1)]
    assert statuses(connection) == ["queued", "queued"]


def test_alerts_about_each_pod_are_one_incident(connection):
    assert store.receive(connection, parse(pod_alert("a", "shop-1"))) is True
    assert store.receive(connection, parse(pod_alert("b", "shop-2"))) is False
    assert open_incidents(connection) == [("ContainerOOMKilled/shop/shop", 2)]
    assert statuses(connection) == ["queued"]


def test_other_alerts_or_services_are_other_incidents(connection):
    store.receive(connection, parse(payload("f1")))
    store.receive(connection, parse(payload("f2", alertname="HighLatency")))
    store.receive(connection, parse(payload("f3", service="cart")))
    assert [key for key, _ in open_incidents(connection)] == [
        "HighErrorRate/shop/shop",
        "HighLatency/shop/shop",
        "HighErrorRate/shop/cart",
    ]


def test_an_incident_ends_when_all_its_alerts_have_cleared(connection):
    store.receive(connection, parse(pod_alert("a", "shop-1")))
    store.receive(connection, parse(pod_alert("b", "shop-2")))
    store.resolve_alert(connection, "a")
    assert open_incidents(connection) == [("ContainerOOMKilled/shop/shop", 1)]
    store.resolve_alert(connection, "b")
    assert open_incidents(connection) == []
    # The same problem later is a new incident with its own investigation.
    assert store.receive(connection, parse(pod_alert("c", "shop-3"))) is True


def test_alerts_that_alertmanager_no_longer_reports_are_cleared(connection):
    store.receive(connection, parse(pod_alert("a", "shop-1")))
    store.receive(connection, parse(payload("f1")))
    checked_at = connection.execute("SELECT now()").fetchone()[0]
    store.receive(connection, parse(payload("f2", alertname="HighLatency")))  # newer than the check
    store.receive(connection, parse(payload("f3", namespace="other")))  # not this namespace

    assert store.sync(connection, "shop", {"f1"}, checked_at) == 1
    keys = [key for key, _ in open_incidents(connection)]
    assert keys == ["HighErrorRate/shop/shop", "HighLatency/shop/shop", "HighErrorRate/other/shop"]


def test_work_whose_alerts_cleared_in_the_queue_is_skipped(connection):
    store.receive(connection, parse(payload("f1")))
    store.receive(connection, parse(payload("f2", alertname="HighLatency")))
    store.resolve_alert(connection, "f1")
    assert store.take_job(connection, "m", 20).alert.name == "HighLatency"
    assert statuses(connection) == ["skipped", "running"]


def test_critical_alerts_are_investigated_first(connection):
    store.receive(connection, parse(payload("f1", alertname="HighLatency", severity="warning")))
    store.receive(connection, parse(payload("f2", severity="critical")))
    assert store.take_job(connection, "m", 20).alert.name == "HighErrorRate"


def test_jobs_are_taken_once_in_order(connection):
    store.receive(connection, parse(payload("f1")))
    store.receive(connection, parse(payload("f2", alertname="HighLatency")))
    names = [store.take_job(connection, "m", 20).alert.name for _ in range(2)]
    assert names == ["HighErrorRate", "HighLatency"]
    assert store.take_job(connection, "m", 20) is None


def test_the_hourly_limit_leaves_work_in_the_queue(connection):
    for number in range(3):
        store.receive(connection, parse(payload(f"f{number}", service=f"service-{number}")))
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
    signed = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(server.create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.post("/alerts", json={"alerts": messages}, headers=signed).json() == {"opened": 1}
        client.post("/alerts", json={"alerts": [payload("f1", status="resolved")]}, headers=signed)
        assert client.post("/alerts", json={"nonsense": 1}, headers=signed).status_code == 422
    assert open_incidents(connection) == []


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}])
def test_the_webhook_refuses_alerts_without_the_token(connection, settings, monkeypatch, headers):
    monkeypatch.setattr(server, "work", lambda settings, stopping: stopping.wait())
    with TestClient(server.create_app(settings)) as client:
        assert client.post("/alerts", json={"alerts": [payload()]}, headers=headers).status_code == 401
    assert statuses(connection) == []


def test_the_service_needs_a_token_to_start(settings):
    with pytest.raises(RuntimeError, match="SRE_WEBHOOK_TOKEN"):
        server.create_app(settings.model_copy(update={"webhook_token": None}))
