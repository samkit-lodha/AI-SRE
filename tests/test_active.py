"""One active copy of each part of the agent (sre_agent/active.py, docs/scale.md, step 8). Each test plays
two copies of the agent with two database connections."""

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from sre_agent import active, db, decisions, server, verify


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(active, "TRY_EVERY_SECONDS", 0.05)


def copy(settings, name: str):
    """A connection as one copy of the agent would hold it, named so `holders` can tell them apart."""
    connection = db.connect(settings)
    connection.autocommit = True
    connection.execute(f"SET application_name = '{name}'")
    return connection


def eventually(check, seconds: float = 5) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def standing_by(connection, part: str) -> tuple[threading.Thread, threading.Event, list]:
    """Start `take_turn` in a thread, as the standby copy's loop would."""
    stopping, got = threading.Event(), []
    # A daemon, so that a failed test can't leave it waiting and hold up the rest.
    thread = threading.Thread(
        target=lambda: got.append(active.take_turn(connection, part, stopping)), daemon=True
    )
    thread.start()
    return thread, stopping, got


def test_one_copy_at_a_time_and_the_other_takes_over_when_it_goes(settings, connection):
    first, second = copy(settings, "copy-a/decisions"), copy(settings, "copy-b/decisions")
    with second:
        assert active.take_turn(first, "decisions", threading.Event())
        thread, stopping, got = standing_by(second, "decisions")
        time.sleep(0.3)
        assert got == [] and active.holders(connection) == {"decisions": "copy-a/decisions"}
        first.close()  # the active copy's pod is deleted: its connection ends
        assert eventually(lambda: got == [True])
        assert active.holders(connection) == {"decisions": "copy-b/decisions"}
        thread.join()


def test_a_lock_in_another_database_on_the_same_server_is_not_a_holder(settings, connection):
    """The tests' database shares a server with the agent's, whose copies hold the same lock numbers."""
    elsewhere = settings.model_copy(update={"database_url": settings.database_url + "_elsewhere"})
    connection.execute("DROP DATABASE IF EXISTS sre_test_elsewhere")
    connection.execute("CREATE DATABASE sre_test_elsewhere")
    try:
        with copy(elsewhere, "agent-x/decisions") as other, copy(settings, "copy-a/verifier") as mine:
            assert active.take_turn(other, "decisions", threading.Event())
            assert active.take_turn(mine, "verifier", threading.Event())
            assert active.holders(connection) == {"verifier": "copy-a/verifier"}
            assert active.holders(other) == {"decisions": "agent-x/decisions"}
            # Each database has locks of its own: the same part is free here.
            with copy(settings, "copy-b/decisions") as here:
                assert active.take_turn(here, "decisions", threading.Event())
    finally:
        connection.execute("DROP DATABASE sre_test_elsewhere WITH (FORCE)")


def test_each_part_has_a_turn_of_its_own(settings, connection):
    with copy(settings, "copy-a/housekeeping") as first, copy(settings, "copy-b/verifier") as second:
        assert active.take_turn(first, "housekeeping", threading.Event())
        assert active.take_turn(second, "verifier", threading.Event())
        assert active.holders(connection) == {
            "housekeeping": "copy-a/housekeeping",
            "verifier": "copy-b/verifier",
        }


def test_a_copy_the_database_cut_off_hands_over(settings, connection):
    with copy(settings, "copy-a/verifier") as first, copy(settings, "copy-b/verifier") as second:
        assert active.take_turn(first, "verifier", threading.Event())
        thread, stopping, got = standing_by(second, "verifier")
        pid = first.info.backend_pid
        # As when Postgres gives up on a connection whose pod vanished, or the database restarts.
        connection.execute("SELECT pg_terminate_backend(%s)", (pid,))
        assert eventually(lambda: got == [True])
        thread.join()


def test_a_standby_told_to_stop_takes_nothing(settings, connection):
    with copy(settings, "copy-a/housekeeping") as first, copy(settings, "copy-b/housekeeping") as second:
        assert active.take_turn(first, "housekeeping", threading.Event())
        thread, stopping, got = standing_by(second, "housekeeping")
        stopping.set()
        thread.join(timeout=2)
        assert got == [False] and active.holders(connection) == {"housekeeping": "copy-a/housekeeping"}


def test_connections_are_named_after_their_pod_and_part_and_kept_alive(settings):
    with db.connect(settings, "verifier") as connection:
        assert connection.execute("SHOW application_name").fetchone()[0] == db.name("verifier")
        assert db.name("verifier").endswith("/verifier")
        assert connection.execute("SHOW tcp_keepalives_idle").fetchone()[0] == "10"
        assert connection.execute("SHOW tcp_keepalives_count").fetchone()[0] == "3"


def run_housekeeping(settings, monkeypatch, done: list, stopping):
    monkeypatch.setattr(server, "housekeeping", lambda connection, settings, connections: done.append(1))
    server.keep_house(settings, stopping)


def run_decisions(settings, monkeypatch, done: list, stopping):
    monkeypatch.setattr(
        decisions, "serve_cluster", lambda connection, custom, cluster, tidy_now: done.append(cluster) or 0
    )
    monkeypatch.setattr(decisions, "POLL_SECONDS", 0.05)
    connections = SimpleNamespace(
        get=lambda name: SimpleNamespace(kube=SimpleNamespace(custom=None)), drop=lambda name: None
    )
    decisions.watch(settings, stopping, connections)


def run_verifier(settings, monkeypatch, done: list, stopping):
    monkeypatch.setattr(
        verify, "verify_once", lambda connection, connections, namespace: bool(done.append(1))
    )
    monkeypatch.setattr(verify, "POLL_SECONDS", 0.05)
    verify.watch(settings, stopping, connections=SimpleNamespace())


@pytest.mark.parametrize(
    ("part", "run"),
    [("housekeeping", run_housekeeping), ("decisions", run_decisions), ("verifier", run_verifier)],
)
def test_each_part_works_only_in_the_active_copy(settings, connection, monkeypatch, part, run):
    other = copy(settings, f"copy-a/{part}")
    assert active.take_turn(other, part, threading.Event())
    done, stopping = [], threading.Event()
    thread = threading.Thread(target=run, args=(settings, monkeypatch, done, stopping))
    thread.start()
    try:
        time.sleep(0.5)
        assert done == []  # standing by while the other copy is active
        other.close()
        assert eventually(lambda: done)  # took over, and worked
        assert active.holders(connection)[part].endswith(f"/{part}")
    finally:
        stopping.set()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_the_two_copies_must_go_to_different_nodes_where_there_are_several():
    """Step 11: as a preference, a rolling update on EKS left both copies on one node, so losing it
    would have stopped both. Each release's two copies are now always placed apart, a node closed to
    new pods doesn't count, and one copy at a time may be taken away."""
    agent = Path(__file__).resolve().parent.parent / "deploy" / "local" / "agent" / "agent.yaml"
    found = {doc["kind"]: doc for doc in yaml.safe_load_all(agent.read_text()) if doc}
    deployment = found["Deployment"]
    assert deployment["spec"]["replicas"] == 2
    [spread] = deployment["spec"]["template"]["spec"]["topologySpreadConstraints"]
    assert spread["topologyKey"] == "kubernetes.io/hostname" and spread["maxSkew"] == 1
    assert spread["whenUnsatisfiable"] == "DoNotSchedule"  # a rule, not a preference
    assert spread["matchLabelKeys"] == ["pod-template-hash"]  # counted within one release
    assert spread["nodeTaintsPolicy"] == "Honor"  # a node being emptied doesn't count
    assert spread["labelSelector"] == {"matchLabels": {"app": "sre-agent"}}
    assert found["PodDisruptionBudget"]["spec"]["minAvailable"] == 1
