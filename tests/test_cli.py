"""The approval commands, against a real database. Skipped if it isn't reachable."""

from datetime import UTC, datetime

import pytest

from sre_agent import cli, store
from sre_agent.agent import Investigation
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis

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
def waiting(connection, monkeypatch) -> int:
    """An investigation whose proposed fix waits for a decision. Decisions are made by 'sam'."""
    monkeypatch.setattr(cli, "person", lambda: "sam")
    store.receive(connection, ALERT)
    job = store.take_job(connection, "m", 20)
    diagnosis = Diagnosis(outcome="diagnosed", root_cause="Traffic tripled", confidence="high", evidence=[])
    store.finish(connection, job.investigation_id, Investigation(diagnosis, [], [], 5, 1, 0.1, proposal=FIX))
    return job.investigation_id


def answering(monkeypatch, answer: str) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: answer)


def test_pending_shows_the_fix_as_code_described_it(connection, waiting, capsys):
    cli.show_pending(connection)
    out = capsys.readouterr().out
    assert f"Investigation {waiting}: HighErrorRate on shop, 29 min left" in out
    assert "Fix:      Scale shop from 2 to 4 pods" in out and "Cause:    Traffic tripled" in out
    assert f"sre approve {waiting}" in out


def test_approving_needs_a_typed_yes(connection, waiting, monkeypatch, capsys):
    answering(monkeypatch, "y")
    with pytest.raises(SystemExit, match="Not approved. Nothing was changed"):
        cli.approve(connection, waiting, without_asking=False)
    assert statuses(connection) == ["awaiting_approval"]

    answering(monkeypatch, "yes")
    cli.approve(connection, waiting, without_asking=False)
    assert "Approved by sam" in capsys.readouterr().out
    assert connection.execute("SELECT decided_by FROM approvals").fetchone() == ("sam",)
    assert statuses(connection) == ["approved"]


def test_without_a_terminal_only_yes_approves(connection, waiting, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit, match="add --yes"):
        cli.approve(connection, waiting, without_asking=False)
    cli.approve(connection, waiting, without_asking=True)
    assert statuses(connection) == ["approved"]


def test_a_refused_approval_says_why_before_asking(connection, waiting, monkeypatch):
    store.pause(connection, "kim", "database outage")
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("should not ask"))
    with pytest.raises(SystemExit, match="Not approved. Fixes are paused by kim"):
        cli.approve(connection, waiting, without_asking=False)
    with pytest.raises(SystemExit, match="has no proposed fix"):
        cli.approve(connection, waiting + 1, without_asking=False)


def test_rejecting_records_who_and_why(connection, waiting, capsys):
    cli.reject(connection, waiting, "a deploy is in progress")
    assert "Nothing will be changed" in capsys.readouterr().out
    row = connection.execute("SELECT decision, decided_by, reason FROM approvals").fetchone()
    assert row == ("rejected", "sam", "a deploy is in progress")
    with pytest.raises(SystemExit, match="already rejected by sam"):
        cli.reject(connection, waiting, "twice")
