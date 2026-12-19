"""Decisions people make in the cluster, as the agent records them, and the proposals it posts there.
Against a real database and a stand-in for the cluster (tests/fake_cluster.py). Skipped if the database
isn't reachable."""

import json
import logging
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from kubernetes.client import ApiException

from sre_agent import clusters, decisions, store
from sre_agent.agent import Investigation
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis
from tests.fake_cluster import FakeCluster

FIX = {
    "action": "scale",
    "service": "shop",
    "replicas": 4,
    "change": "Scale shop from 2 to 4 pods",
    "reason": "two pods are full",
    "expected": "latency under 1 s",
}
SHOWN = decisions.fingerprint(FIX)


def waiting(connection, name="HighErrorRate") -> int:
    """An investigation whose proposed fix, FIX, waits for a decision."""
    alert = Alert(
        f"fp-{name}",
        {"alertname": name, "namespace": "shop", "service": "shop"},
        {},
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    store.receive(connection, alert, by_service=False)  # several incidents of shop, one per kind
    job = store.take_job(connection, "m", 20)
    diagnosis = Diagnosis(outcome="diagnosed", root_cause="Traffic tripled", confidence="high", evidence=[])
    store.finish(connection, job.investigation_id, Investigation(diagnosis, [], [], 5, 1, 0.1, proposal=FIX))
    return job.investigation_id


@pytest.fixture
def cluster() -> FakeCluster:
    return FakeCluster(user=None)


def answer(cluster, name) -> tuple[str, str]:
    status = cluster.objects["decisions"][name]["status"]
    return status["outcome"], status["message"]


def recorded(connection) -> list[tuple]:
    return connection.execute(
        "SELECT name, action, investigation_id, made_by, outcome FROM decisions ORDER BY recorded_at"
    ).fetchall()


def approval(connection, investigation) -> tuple:
    return connection.execute(
        "SELECT decision, decided_by FROM approvals WHERE investigation_id = %s", (investigation,)
    ).fetchone()


def test_an_approval_is_carried_out_once_with_the_name_kubernetes_vouched_for(connection, cluster):
    investigation = waiting(connection)
    name = decisions.make(cluster, "approve", "sam", investigation, proposal=SHOWN)

    assert decisions.handle_decisions(connection, cluster) == 1
    outcome, message = answer(cluster, name)
    assert outcome == "recorded" and message.startswith("Approved by sam. The fixer checks it again")
    assert approval(connection, investigation) == ("approved", "sam")
    assert recorded(connection) == [(name, "approve", investigation, "sam", "recorded")]

    assert decisions.handle_decisions(connection, cluster) == 0  # answered, so not handled again
    # If the answer was lost, recording the decision again gives the same answer and changes nothing.
    made = decisions.Made.of(cluster.objects["decisions"][name] | {"status": None})
    assert decisions.record(connection, made) == (outcome, message)
    assert len(recorded(connection)) == 1


def test_an_approval_of_a_fix_other_than_the_one_shown_is_refused(connection, cluster):
    investigation = waiting(connection)
    other = decisions.fingerprint(FIX | {"replicas": 5})
    name = decisions.make(cluster, "approve", "sam", investigation, proposal=other)

    decisions.handle_decisions(connection, cluster)
    assert answer(cluster, name) == (
        "refused",
        f"The fix proposed for investigation {investigation} isn't the one you were shown."
        " Look at it again with `sre pending`.",
    )
    assert approval(connection, investigation) == (None, None)
    assert recorded(connection)[0][-1] == "refused"


def test_during_a_pause_a_fix_can_be_rejected_but_not_approved(connection, cluster):
    investigation = waiting(connection)
    store.pause(connection, "kim", "deploy freeze")
    approving = decisions.make(cluster, "approve", "sam", investigation, proposal=SHOWN)
    decisions.handle_decisions(connection, cluster)
    outcome, message = answer(cluster, approving)
    assert outcome == "refused" and message.startswith("Fixes are paused by kim")

    rejecting = decisions.make(cluster, "reject", "sam", investigation, reason="not during a freeze")
    decisions.handle_decisions(connection, cluster)
    assert answer(cluster, rejecting)[0] == "recorded"
    assert approval(connection, investigation) == ("rejected", "sam")


def test_pausing_unpausing_and_forgetting_say_what_they_did(settings, connection, cluster):
    clusters.register_home(connection, settings)  # ai-sre, run by team payments
    investigation = waiting(connection)
    steps = [
        ("reject", {"investigation": investigation, "reason": "wrong service"}, "Rejected by sam."),
        ("reject", {"investigation": investigation, "reason": "twice"}, "already rejected by sam."),
        ("pause", {"reason": "database outage"}, "All fixes in ai-sre are paused by sam."),
        ("pause", {"reason": "again"}, "Fixes in ai-sre were already paused. Fixes are paused by sam since"),
        ("unpause", {}, "Fixes in ai-sre are allowed again, by sam."),
        ("unpause", {}, "Fixes in ai-sre weren't paused."),
        ("forget", {"memory": 999}, "There is no memory 999 in the history of team payments, or it was"),
        ("forget", {}, "Forgot 0 past incident(s) of team payments, by sam."),
    ]
    for action, fields, expected in steps:
        name = decisions.make(cluster, action, "sam", **fields)
        decisions.handle_decisions(connection, cluster)
        assert expected in answer(cluster, name)[1], action

    outcomes = [outcome for *_, outcome in recorded(connection)]
    assert outcomes == ["recorded", "refused"] * 3 + ["refused", "recorded"]
    assert store.current_pause(connection) is None


def test_decisions_are_carried_out_in_the_order_they_were_made(connection, cluster):
    investigation = waiting(connection)
    now = datetime.now(UTC)
    cluster.clock = now  # the pause is listed first, but was made a second after the approval
    decisions.make(cluster, "pause", "kim", reason="deploy freeze")
    cluster.clock = now - timedelta(seconds=1)
    approving = decisions.make(cluster, "approve", "sam", investigation, proposal=SHOWN)

    assert decisions.handle_decisions(connection, cluster) == 2
    assert answer(cluster, approving)[0] == "recorded"
    assert [action for _, action, *_ in recorded(connection)] == ["approve", "pause"]


def specs(cluster) -> dict[str, dict]:
    return {name: item["spec"] for name, item in cluster.objects["proposals"].items()}


def test_the_posted_proposals_follow_the_database(connection, cluster):
    first, second = waiting(connection), waiting(connection, "HighLatency")
    decisions.post_proposals(connection, cluster)
    posted = specs(cluster)
    assert list(posted) == [f"investigation-{first}", f"investigation-{second}"]
    spec = posted[f"investigation-{first}"]
    assert {key: spec[key] for key in ("investigation", "alert", "service", "change", "cause", "why")} == {
        "investigation": first,
        "alert": "HighErrorRate",
        "service": "shop",
        "change": "Scale shop from 2 to 4 pods",
        "cause": "Traffic tripled",
        "why": "two pods are full",
    }
    assert decisions.fingerprint(json.loads(spec["proposal"])) == SHOWN
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", spec["expiresAt"]) and "paused" not in spec
    labels = cluster.objects["proposals"][f"investigation-{first}"]["metadata"]["labels"]
    assert labels == {decisions.LABEL: str(first)}

    store.pause(connection, "kim", "deploy freeze")
    decisions.post_proposals(connection, cluster)
    assert all(s["paused"].startswith("Fixes are paused by kim") for s in specs(cluster).values())

    store.unpause(connection, "kim")
    store.decide(connection, first, approved=False, by="sam", reason="no")
    decisions.post_proposals(connection, cluster)
    assert list(specs(cluster)) == [f"investigation-{second}"]
    assert "paused" not in specs(cluster)[f"investigation-{second}"]  # removed, not left behind


def test_only_answered_decisions_older_than_a_day_are_tidied_away(connection, cluster):
    investigation = waiting(connection)
    cluster.clock = datetime.now(UTC) - timedelta(days=2)
    decisions.make(cluster, "reject", "sam", investigation, reason="no")  # answered, and old
    decisions.handle_decisions(connection, cluster)
    unanswered = decisions.make(cluster, "unpause", "sam")
    cluster.clock = None
    recent = decisions.make(cluster, "pause", "sam", reason="freeze")
    decisions.handle_decisions(connection, cluster)
    cluster.objects["decisions"][unanswered].pop("status")

    assert decisions.tidy(cluster) == 1
    assert set(cluster.objects["decisions"]) == {unanswered, recent}
    assert len(recorded(connection)) == 3  # the database keeps every one


def deadline_ahead():
    return datetime.now(UTC) + timedelta(minutes=30)


@pytest.mark.parametrize(
    ("made", "found"),
    [
        ({}, True),
        ({"by": "eve"}, False),
        ({"proposal": decisions.fingerprint(FIX | {"replicas": 5})}, False),
        ({"investigation": 8}, False),  # the label says 7, the decision 8
        ({"action": "reject", "proposal": None, "reason": "no"}, False),
        ({"late": True}, False),
        ({"outcome": None}, False),
        ({"outcome": "refused"}, False),
    ],
    ids=[
        "exactly this fix",
        "someone else",
        "another fix",
        "another investigation",
        "a rejection",
        "late",
        "not yet recorded by the agent",
        "refused by the agent",
    ],
)
def test_the_fixer_finds_only_an_approval_of_exactly_this_fix(cluster, made, found):
    spec = {
        "action": "approve",
        "by": "sam",
        "investigation": 7,
        "proposal": SHOWN,
        "outcome": "recorded",
    } | made
    deadline = deadline_ahead()
    if spec.pop("late", False):
        cluster.clock = deadline + timedelta(seconds=1)
    outcome = spec.pop("outcome")
    spec = {key: value for key, value in spec.items() if value is not None}
    body = {"metadata": {"generateName": "d-", "labels": {decisions.LABEL: "7"}}, "spec": spec}
    name = cluster.create_namespaced_custom_object(
        decisions.GROUP, decisions.VERSION, decisions.NAMESPACE, "decisions", body
    )["metadata"]["name"]
    if outcome:  # the agent's answer
        cluster.patch_namespaced_custom_object_status(
            decisions.GROUP,
            decisions.VERSION,
            decisions.NAMESPACE,
            "decisions",
            name,
            {"status": {"outcome": outcome}},
        )

    if found:
        assert decisions.approval_in_cluster(cluster, 7, "sam", FIX, deadline) == name
    else:
        with pytest.raises(decisions.Refused, match="No approval of this exact fix by sam"):
            decisions.approval_in_cluster(cluster, 7, "sam", FIX, deadline)


def eventually(condition, seconds=5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def test_the_watch_answers_decisions_and_logs_each_problem_once(
    settings, connection, cluster, monkeypatch, caplog
):
    monkeypatch.setattr(decisions, "POLL_SECONDS", 0.05)
    listing = cluster.list_namespaced_custom_object
    problems = iter([ApiException(404, "Not Found")] * 3)  # as if the resource type weren't installed yet

    def list_after_problems(*args, **kwargs):
        if error := next(problems, None):
            raise error
        return listing(*args, **kwargs)

    cluster.list_namespaced_custom_object = list_after_problems
    investigation = waiting(connection)
    stopping = threading.Event()
    connections = SimpleNamespace(
        get=lambda name: SimpleNamespace(kube=SimpleNamespace(custom=cluster)), drop=lambda name: None
    )
    watching = threading.Thread(target=decisions.watch, args=(settings, stopping, connections), daemon=True)
    with caplog.at_level(logging.WARNING, logger="sre_agent.decisions"):
        watching.start()
        try:
            posted = f"investigation-{investigation}"
            assert eventually(lambda: posted in cluster.objects["proposals"])
            name = decisions.make(cluster, "approve", "sam", investigation, proposal=SHOWN)
            outcome, _ = decisions.wait_for_answer(cluster, name, seconds=10)
            assert outcome == "recorded"
            # Approved, so marked for the fixer, and left up until the fixer's record is read back.
            assert eventually(lambda: cluster.objects["proposals"][posted]["spec"].get("approvedBy") == "sam")
            finished = {"state": "refused", "reason": "r", "finishedAt": "2026-01-01T00:00:00Z"}
            fix = {
                "investigation": investigation,
                "service": "shop",
                "action": "scale",
                "fixer": "f",
            } | finished
            cluster.create_namespaced_custom_object(
                decisions.GROUP,
                decisions.VERSION,
                decisions.NAMESPACE,
                "fixes",
                {"metadata": {"name": posted}, "spec": fix},
            )
            assert eventually(lambda: posted not in cluster.objects["proposals"])  # read back, so taken down
            assert connection.execute(
                "SELECT status FROM fixes WHERE investigation_id = %s", (investigation,)
            ).fetchone() == ("refused",)
        finally:
            stopping.set()
            watching.join(5)
    assert not watching.is_alive()
    assert len([r for r in caplog.records if "could not handle decisions" in r.message]) == 1
