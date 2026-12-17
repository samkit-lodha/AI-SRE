"""The queue is mostly SQL, so these tests use a real database. They are skipped if it isn't reachable."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from sre_agent import server, store
from sre_agent.agent import Investigation
from sre_agent.alerts import parse
from sre_agent.diagnosis import Diagnosis

START = datetime(2026, 1, 1, 12, tzinfo=UTC)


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
    """Counts requests as the real model does. `per_investigation` is what each investigation sends,
    and how many of those are throttled."""

    model_id = "m"

    def __init__(self, per_investigation=(0, 0)):
        self.requests = self.throttled = 0
        self.per_investigation = per_investigation

    def send(self):
        self.requests += self.per_investigation[0]
        self.throttled += self.per_investigation[1]


class FakeAgent:
    """Plays back investigations, or errors to raise, and records what it was asked to resume."""

    def __init__(self, *outcomes, requests=(0, 0)):
        self.outcomes = list(outcomes)
        self.resumed = []
        self.model = Model(requests)

    def next(self):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def investigate(self, alert, thread, on_call):
        self.model.send()
        return self.next()

    def resume(self, thread, decision):
        self.resumed.append((thread, decision))
        return self.next() if self.outcomes else None


INCONCLUSIVE = Diagnosis(outcome="inconclusive", root_cause="x", confidence="low", evidence=[])
DIAGNOSED = Diagnosis(outcome="diagnosed", root_cause="x", confidence="high", evidence=[])
FIX = {"action": "scale", "service": "shop", "replicas": 4}


def test_the_worker_saves_results_and_survives_errors(connection, settings):
    agent = FakeAgent(RuntimeError("boom"), Investigation(INCONCLUSIVE, [], [], 5, 1, 0.1))
    store.receive(connection, parse(payload()))
    assert server.work_once(connection, agent, settings) is True
    assert server.work_once(connection, agent, settings) is True
    assert server.work_once(connection, agent, settings) is False
    assert statuses(connection) == ["failed", "inconclusive"]


def test_each_investigation_records_its_model_requests_even_if_it_fails(connection, settings):
    agent = FakeAgent(
        RuntimeError("throttled"), Investigation(INCONCLUSIVE, [], [], 5, 1, 0.1), requests=(4, 1)
    )
    store.receive(connection, parse(payload()))
    server.work_once(connection, agent, settings)
    server.work_once(connection, agent, settings)
    rows = connection.execute(
        "SELECT status, model_requests, throttled_requests FROM investigations ORDER BY id"
    ).fetchall()
    assert rows == [("failed", 4, 1), ("inconclusive", 4, 1)]


def awaiting(connection, fingerprint="f1", **labels) -> int:
    """An investigation that proposed FIX, and now waits for a decision."""
    store.receive(connection, parse(payload(fingerprint, **labels)))
    job = store.take_job(connection, "m", 20)
    store.finish(connection, job.investigation_id, Investigation(DIAGNOSED, [], [], 5, 1, 0.1, proposal=FIX))
    return job.investigation_id


def approval(connection, investigation_id: int) -> tuple:
    return connection.execute(
        "SELECT decision, decided_by, reason, expires_at - requested_at FROM approvals"
        " WHERE investigation_id = %s",
        (investigation_id,),
    ).fetchone()


def test_a_proposed_fix_waits_30_minutes_for_a_decision(connection):
    investigation = awaiting(connection)
    assert statuses(connection) == ["awaiting_approval"]
    assert approval(connection, investigation) == (None, None, None, timedelta(minutes=30))
    assert store.next_decision(connection) is None


def test_a_decision_is_recorded_once(connection):
    investigation = awaiting(connection)
    store.decide(connection, investigation, approved=False, by="sam", reason="not now")
    with pytest.raises(store.NotDecided, match="already rejected by sam"):
        store.decide(connection, investigation, approved=True, by="kim")
    assert statuses(connection) == ["rejected"]
    assert approval(connection, investigation)[:3] == ("rejected", "sam", "not now")
    assert store.next_decision(connection) == store.Decision(investigation, "rejected", "sam", "not now")


def test_only_a_proposed_fix_can_be_decided_on(connection):
    store.receive(connection, parse(payload()))
    job = store.take_job(connection, "m", 20)
    store.finish(connection, job.investigation_id, Investigation(DIAGNOSED, [], [], 5, 1, 0.1))
    with pytest.raises(store.NotDecided, match="no proposed fix"):
        store.decide(connection, job.investigation_id, approved=True, by="sam")
    assert statuses(connection) == ["diagnosed"]


def test_a_proposed_fix_nobody_decided_on_in_time_expires(connection):
    investigation = awaiting(connection)
    connection.execute("UPDATE approvals SET expires_at = now() - interval '1 second'")
    # Too late even before the worker notices.
    with pytest.raises(store.NotDecided, match="ran out"):
        store.decide(connection, investigation, approved=True, by="sam")
    assert store.close_undecided(connection) == 1
    assert statuses(connection) == ["expired"]
    assert store.next_decision(connection).decision == "expired"


def test_a_proposed_fix_is_cancelled_when_its_alert_clears(connection):
    investigation = awaiting(connection)
    assert store.close_undecided(connection) == 0
    store.resolve_alert(connection, "f1")
    assert store.close_undecided(connection) == 1
    assert statuses(connection) == ["cancelled"]
    with pytest.raises(store.NotDecided, match="already cancelled"):
        store.decide(connection, investigation, approved=True, by="sam")


def test_a_pause_stops_approvals_but_not_rejections(connection):
    first, second = awaiting(connection, "f1"), awaiting(connection, "f2", service="cart")
    assert store.pause(connection, "kim", "investigating the database") is True
    assert store.pause(connection, "sam", "again") is False  # one pause at a time
    with pytest.raises(store.NotDecided, match="paused by kim since .*: investigating the database"):
        store.decide(connection, first, approved=True, by="sam")
    store.decide(connection, second, approved=False, by="sam", reason="not during a pause")
    assert statuses(connection) == ["awaiting_approval", "rejected"]

    assert store.unpause(connection, "kim") is True
    assert store.unpause(connection, "kim") is False
    store.decide(connection, first, approved=True, by="sam")
    assert statuses(connection) == ["approved", "rejected"]
    # Every pause is kept, with who started and ended it.
    assert connection.execute("SELECT paused_by, unpaused_by FROM pauses").fetchall() == [("kim", "kim")]


def test_pending_lists_only_undecided_fixes_oldest_first(connection):
    first, second, third = (awaiting(connection, f"f{n}", service=f"s{n}") for n in range(3))
    store.decide(connection, second, approved=False, by="sam", reason="no")
    connection.execute("UPDATE approvals SET expires_at = now() WHERE investigation_id = %s", (third,))
    [item] = store.pending(connection)
    assert (item["id"], item["proposal"], item["root_cause"]) == (first, FIX, "x")


def test_each_decision_is_carried_out_once_oldest_first(connection):
    first, second = awaiting(connection, "f1"), awaiting(connection, "f2", service="cart")
    store.decide(connection, second, approved=True, by="sam")
    store.decide(connection, first, approved=False, by="kim")
    agent = FakeAgent()
    assert [server.carry_on_once(connection, agent) for _ in range(3)] == [True, True, False]
    assert agent.resumed == [
        (f"investigation-{second}", {"decision": "approved", "by": "sam", "reason": None}),
        (f"investigation-{first}", {"decision": "rejected", "by": "kim", "reason": None}),
    ]


def test_a_decision_that_cant_be_carried_out_is_recorded_and_not_retried(connection):
    investigation = awaiting(connection)
    store.decide(connection, investigation, approved=True, by="sam")
    agent = FakeAgent(LookupError("no saved state"))
    assert server.carry_on_once(connection, agent) is True
    assert server.carry_on_once(connection, agent) is False
    assert statuses(connection) == ["failed"]


def signed(settings) -> dict:
    return {"Authorization": f"Bearer {settings.webhook_token.get_secret_value()}"}


def test_webhook(connection, settings, monkeypatch):
    monkeypatch.setattr(server, "work", lambda settings, stopping, queue: stopping.wait())
    monkeypatch.setattr(server.verify, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server.decisions, "watch", lambda settings, stopping: stopping.wait())
    messages = [
        payload("f1"),
        payload("f2", namespace="monitoring"),  # not ours
        {"status": "firing"},  # unreadable
    ]
    with TestClient(server.create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200
        response = client.post("/alerts", json={"alerts": messages}, headers=signed(settings))
        assert response.json() == {"opened": 1}
        client.post("/alerts", json={"alerts": [payload("f1", status="resolved")]}, headers=signed(settings))
        assert client.post("/alerts", json={"nonsense": 1}, headers=signed(settings)).status_code == 422
    assert open_incidents(connection) == []


@pytest.mark.parametrize("wrong", ["missing", "wrong", "without Bearer"])
def test_the_webhook_refuses_alerts_without_the_token(connection, settings, monkeypatch, wrong):
    monkeypatch.setattr(server, "work", lambda settings, stopping, queue: stopping.wait())
    monkeypatch.setattr(server.verify, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server.decisions, "watch", lambda settings, stopping: stopping.wait())
    headers = {
        "missing": {},
        "wrong": {"Authorization": "Bearer wrong"},
        "without Bearer": {"Authorization": settings.webhook_token.get_secret_value()},
    }[wrong]
    with TestClient(server.create_app(settings)) as client:
        assert client.post("/alerts", json={"alerts": [payload()]}, headers=headers).status_code == 401
    assert statuses(connection) == []


def test_on_aws_the_service_leaves_migrations_to_the_setup_job(settings, monkeypatch):
    monkeypatch.setattr(server, "work", lambda settings, stopping, queue: stopping.wait())
    monkeypatch.setattr(server.verify, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server.decisions, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server.db, "migrate", lambda settings: pytest.fail("the service migrated"))
    with TestClient(server.create_app(settings.model_copy(update={"migrate_on_start": False}))) as client:
        assert client.get("/healthz").status_code == 200


def test_the_service_needs_a_token_to_start(settings):
    with pytest.raises(RuntimeError, match="SRE_WEBHOOK_TOKEN"):
        server.create_app(settings.model_copy(update={"webhook_token": None}))
