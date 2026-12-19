"""The decision commands, against a real database and a stand-in for the cluster in which the agent
answers each decision at once (tests/fake_cluster.py). Skipped if the database isn't reachable."""

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from kubernetes.client import ApiException

from sre_agent import cli, decisions, store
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


ALERT = Alert(
    "f1",
    {"alertname": "HighErrorRate", "namespace": "shop", "service": "shop"},
    {},
    datetime(2026, 1, 1, tzinfo=UTC),
)


def statuses(connection) -> list[str]:
    return [s for (s,) in connection.execute("SELECT status FROM investigations ORDER BY id")]


@pytest.fixture
def cluster(connection) -> FakeCluster:
    """Signed in as sam. The agent answers each decision as soon as it's read."""
    return FakeCluster(user="sam", agent=connection)


@pytest.fixture
def sam(cluster) -> cli.Person:
    return cli.Person("sam", cluster)


@pytest.fixture
def waiting(connection, cluster) -> int:
    """An investigation whose proposed fix waits for a decision, posted in the cluster by the agent."""
    store.receive(connection, ALERT)
    job = store.take_job(connection, "m", 20)
    diagnosis = Diagnosis(outcome="diagnosed", root_cause="Traffic tripled", confidence="high", evidence=[])
    store.finish(connection, job.investigation_id, Investigation(diagnosis, [], [], 5, 1, 0.1, proposal=FIX))
    decisions.post_proposals(connection, cluster)
    return job.investigation_id


def answering(monkeypatch, answer: str) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: answer)


def test_pending_shows_the_fix_as_the_agent_posted_it(sam, waiting, settings, capsys):
    cli.show_pending(sam, settings)
    out = capsys.readouterr().out
    # 30 if this computer's clock is a few milliseconds behind the database's, which set the deadline.
    assert re.search(
        f"Investigation {waiting}: HighErrorRate on shop in cluster ai-sre, (29|30) min left", out
    )
    assert "Fix:      Scale shop from 2 to 4 pods" in out and "Cause:    Traffic tripled" in out
    assert f"sre approve {waiting}" in out and "PAUSED" not in out


def test_approving_needs_a_typed_yes_and_covers_exactly_the_fix_shown(
    connection, sam, cluster, waiting, monkeypatch, capsys
):
    answering(monkeypatch, "y")
    with pytest.raises(SystemExit, match="Not approved. Nothing was changed"):
        cli.approve(sam, waiting, without_asking=False)
    assert cluster.objects["decisions"] == {} and statuses(connection) == ["awaiting_approval"]

    answering(monkeypatch, "yes")
    cli.approve(sam, waiting, without_asking=False)
    assert "Approved by sam" in capsys.readouterr().out
    assert connection.execute("SELECT decided_by FROM approvals").fetchone() == ("sam",)
    assert statuses(connection) == ["approved"]
    [made] = cluster.objects["decisions"].values()
    assert made["spec"] == {
        "action": "approve",
        "by": "sam",
        "investigation": waiting,
        "proposal": decisions.fingerprint(FIX),
    }
    assert made["status"]["outcome"] == "recorded"


def test_without_a_terminal_only_yes_approves(connection, sam, waiting, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit, match="add --yes"):
        cli.approve(sam, waiting, without_asking=False)
    cli.approve(sam, waiting, without_asking=True)
    assert statuses(connection) == ["approved"]


def test_a_paused_or_missing_fix_is_refused_before_asking(connection, sam, cluster, waiting, monkeypatch):
    store.pause(connection, "kim", "database outage")
    decisions.post_proposals(connection, cluster)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("should not ask"))
    with pytest.raises(SystemExit, match="Not approved. Fixes are paused by kim"):
        cli.approve(sam, waiting, without_asking=False)
    with pytest.raises(SystemExit, match=f"Investigation {waiting + 1} has no fix waiting for a decision"):
        cli.approve(sam, waiting + 1, without_asking=False)
    assert cluster.objects["decisions"] == {}


def test_a_fix_changed_after_it_was_shown_is_not_approved(connection, sam, waiting):
    # The agent hasn't posted the change yet, so sam sees and approves the old fix.
    connection.execute(
        "UPDATE approvals SET proposal = proposal || %s::jsonb", (json.dumps({"replicas": 6}),)
    )
    with pytest.raises(SystemExit, match="Not approved. The fix proposed for investigation .* isn't the one"):
        cli.approve(sam, waiting, without_asking=True)
    assert statuses(connection) == ["awaiting_approval"]


def test_rejecting_records_who_and_why(connection, sam, waiting, capsys):
    cli.reject(sam, waiting, "a deploy is in progress")
    assert "Nothing will be changed" in capsys.readouterr().out
    row = connection.execute("SELECT decision, decided_by, reason FROM approvals").fetchone()
    assert row == ("rejected", "sam", "a deploy is in progress")
    with pytest.raises(SystemExit, match="Not rejected. Investigation .* was already rejected by sam"):
        cli.reject(sam, waiting, "twice")


@pytest.mark.parametrize(
    ("person", "refusal"),
    [
        # Kubernetes signs sam in, but sam has no role that lets them decide.
        (cli.Person("sam", FakeCluster(refuse=403)), "you may not. Deciding on fixes needs the sre-approver"),
        # The admission policy: the name in a decision must be the one Kubernetes knows its maker by.
        (cli.Person("kim", FakeCluster(user="sam")), "spec.by must be your own name"),
    ],
    ids=["no role", "someone else's name"],
)
def test_kubernetes_refusing_a_decision_says_why(person, refusal):
    with pytest.raises(SystemExit, match=f"Not rejected. Kubernetes refused it: {refusal}"):
        cli.reject(person, 7, "no")


def test_without_the_role_the_fixes_waiting_cannot_be_read(monkeypatch, settings):
    cluster = FakeCluster()

    def forbidden(*args, **kwargs):
        raise ApiException(403, "Forbidden")

    monkeypatch.setattr(cluster, "list_namespaced_custom_object", forbidden)
    person = cli.Person("sam", cluster)
    expected = "Could not read the proposed fixes in the cluster: 403 Forbidden. Deciding on fixes needs"
    with pytest.raises(SystemExit, match=f"^{expected}"):
        cli.show_pending(person, settings)
    with pytest.raises(SystemExit, match=f"^Not approved. {expected}"):
        cli.approve(person, 7, without_asking=True)


def test_a_decision_nobody_answers_says_where_it_is(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        decisions,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, sleep=lambda s: setattr(clock, "now", clock.now + s)),
    )
    person = cli.Person("sam", FakeCluster())  # no agent is running
    with pytest.raises(SystemExit, match="in the cluster as pause-1, but the agent hasn't answered in 30 s"):
        cli.decide(person, "pause", reason="freeze")
    assert clock.now >= 30


def test_pausing_and_unpausing_by_command(connection, sam, capsys):
    print(cli.decide(sam, "pause", reason="deploy freeze"))
    assert "All fixes in ai-sre are paused by sam" in capsys.readouterr().out
    assert store.current_pause(connection).reason == "deploy freeze"
    with pytest.raises(
        SystemExit, match="Not paused. Fixes in ai-sre were already paused. Fixes are paused by sam"
    ):
        cli.decide(sam, "pause", reason="again")
    cli.decide(sam, "unpause")
    assert store.current_pause(connection) is None
