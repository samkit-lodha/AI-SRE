"""Many workers at once (docs/scale.md, steps 2 and 3). Each worker has its own database connection, as
each pod does, and the tests race them against each other on a real database. They are skipped if it
isn't reachable."""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from sre_agent import db, model, outbox, server, store, worker
from sre_agent.agent import Investigation
from sre_agent.alerts import parse
from sre_agent.model import ModelBusy
from tests.test_queue import DIAGNOSED, FIX, INCONCLUSIVE, FakeAgent, payload, statuses

WORKERS = 6


def queue_alerts(connection, count: int) -> None:
    for number in range(count):
        store.receive(connection, parse(payload(f"f{number}", service=f"service-{number}")))


def race(settings, work) -> list:
    """Run `work(connection, number)` in WORKERS threads at once, each with its own connection, and
    return what each returned."""
    start = threading.Barrier(WORKERS)
    results: list = [None] * WORKERS

    def run(number: int) -> None:
        with db.connect(settings) as connection:
            connection.autocommit = True
            start.wait()
            results[number] = work(connection, number)

    threads = [threading.Thread(target=run, args=(n,)) for n in range(WORKERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return results


def finished(connection, job: store.Job) -> None:
    store.finish(connection, job.investigation_id, Investigation(INCONCLUSIVE, [], [], 5, 1, 0.1))
    store.release(connection, job.investigation_id)


def lock_is_free(connection, investigation_id: int) -> bool:
    """Whether no other connection holds the investigation's lock. Takes it and lets it go again."""
    free = connection.execute(
        f"SELECT pg_try_advisory_lock({store.INVESTIGATIONS}, %s)", (investigation_id,)
    ).fetchone()[0]
    if free:
        store.release(connection, investigation_id)
    return free


def test_racing_workers_take_each_investigation_once(connection, settings):
    queue_alerts(connection, 30)

    def take_all(worker_connection, number: int) -> list[int]:
        taken = []
        while job := store.take_job(worker_connection, "m", 100, worker=f"worker-{number}"):
            taken.append(job.investigation_id)
            finished(worker_connection, job)
        return taken

    taken = race(settings, take_all)
    every = [investigation for each in taken for investigation in each]
    assert sorted(every) == sorted(set(every)) and len(every) == 30
    # Each investigation names the worker that took it.
    for number, each in enumerate(taken):
        for investigation in each:
            assert connection.execute(
                "SELECT worker FROM investigations WHERE id = %s", (investigation,)
            ).fetchone() == (f"worker-{number}",)


def test_racing_workers_keep_to_the_hourly_limit(connection, settings):
    queue_alerts(connection, 20)

    def take_all(worker_connection, number: int) -> int:
        count = 0
        while store.take_job(worker_connection, "m", 7) is not None:
            count += 1
        return count

    assert sum(race(settings, take_all)) == 7
    assert statuses(connection).count("queued") == 13


def test_work_whose_worker_is_gone_is_taken_back_and_live_work_is_left_alone(connection, settings):
    queue_alerts(connection, 3)
    live, crashed, cut_off = (db.connect(settings) for _ in range(3))
    for each in (live, crashed, cut_off):
        each.autocommit = True
    running = store.take_job(live, "m", 20)
    store.take_job(crashed, "m", 20)
    store.take_job(cut_off, "m", 20)
    crashed.close()  # the worker's process ended
    # The database ended the connection, as when the network to a worker goes.
    pid = cut_off.info.backend_pid
    connection.execute("SELECT pg_terminate_backend(%s)", (pid,))

    assert store.recover(connection) == 2
    assert statuses(connection) == ["running", "failed", "failed", "queued", "queued"]
    finished(live, running)
    assert statuses(connection)[0] == "inconclusive"
    live.close()
    cut_off.close()


def test_a_late_clean_up_changes_nothing_once_the_work_is_finished(connection):
    queue_alerts(connection, 1)
    job = store.take_job(connection, "m", 20)
    finished(connection, job)
    assert store.fail(connection, job.investigation_id, "The worker stopped before finishing") is False
    assert statuses(connection) == ["inconclusive"]


def test_unfinished_work_is_retried_once_then_given_up(connection, settings):
    store.receive(connection, parse(payload()))
    for _ in range(2):
        with db.connect(settings) as stopped_worker:
            stopped_worker.autocommit = True
            store.take_job(stopped_worker, "m", 20)
        store.recover(connection)
    assert statuses(connection) == ["failed", "failed"]


def test_the_worker_lets_go_of_each_investigation_it_finishes_or_fails(connection, settings):
    store.receive(connection, parse(payload("f1")))
    store.receive(connection, parse(payload("f2", service="cart")))
    agent = FakeAgent(RuntimeError("boom"), Investigation(INCONCLUSIVE, [], [], 5, 1, 0.1))
    with db.connect(settings) as other:
        other.autocommit = True
        for _ in range(2):
            assert worker.work_once(connection, agent, settings) is True
        for investigation_id, status in connection.execute("SELECT id, status FROM investigations"):
            assert lock_is_free(other, investigation_id), status


def awaiting_decision(connection, fingerprint: str, service: str) -> int:
    store.receive(connection, parse(payload(fingerprint, service=service)))
    job = store.take_job(connection, "m", 20)
    store.finish(connection, job.investigation_id, Investigation(DIAGNOSED, [], [], 5, 1, 0.1, proposal=FIX))
    store.release(connection, job.investigation_id)
    store.decide(connection, job.investigation_id, approved=False, by="sam", reason="no")
    return job.investigation_id


def test_racing_workers_carry_out_each_decision_once(connection, settings):
    decided = [awaiting_decision(connection, f"f{n}", f"service-{n}") for n in range(10)]

    def carry_on_all(worker_connection, number: int) -> list[str]:
        agent = FakeAgent()
        while worker.carry_on_once(worker_connection, agent):
            pass
        return [thread for thread, _ in agent.resumed]

    resumed = [thread for each in race(settings, carry_on_all) for thread in each]
    assert sorted(resumed) == sorted(f"investigation-{n}" for n in decided)


def test_a_decision_being_carried_out_is_skipped_by_other_workers(connection, settings):
    first, second = awaiting_decision(connection, "f1", "shop"), awaiting_decision(connection, "f2", "cart")
    with db.connect(settings) as one, db.connect(settings) as two, one.transaction(), two.transaction():
        assert store.next_decision(one).investigation_id == first
        assert store.next_decision(two).investigation_id == second
        assert store.next_decision(connection) is None


class Waits:
    """Stands in for the stop signal, and records how long the worker was told to wait."""

    def __init__(self):
        self.waited = []

    def wait(self, seconds: float) -> bool:
        self.waited.append(seconds)
        return False


def test_work_turned_away_by_bedrock_goes_back_in_the_queue_without_using_an_attempt(connection, settings):
    busy = ModelBusy("ThrottlingException: Too many requests")
    agent = FakeAgent(busy, busy, RuntimeError("boom"), Investigation(INCONCLUSIVE, [], [], 5, 1, 0.1))
    store.receive(connection, parse(payload()))
    waits = Waits()
    for _ in range(4):
        assert worker.work_once(connection, agent, settings, stopping=waits) is True
    assert statuses(connection) == ["throttled", "throttled", "failed", "inconclusive"]
    # The worker waits after each time Bedrock turned it away, and only then.
    assert waits.waited == [worker.BUSY_SECONDS] * 2


def test_work_turned_away_too_often_counts_as_failed(connection, settings, monkeypatch):
    monkeypatch.setattr(store, "MAX_THROTTLED", 1)
    busy = ModelBusy("ThrottlingException: Too many requests")
    agent = FakeAgent(busy, busy, busy)
    store.receive(connection, parse(payload()))
    for _ in range(3):
        worker.work_once(connection, agent, settings)
    assert statuses(connection) == ["throttled", "failed", "failed"]


def test_investigation_locks_never_meet_the_migration_lock(connection, settings):
    queue_alerts(connection, 1)
    job = store.take_job(connection, "m", 20)
    migrated = threading.Thread(target=db.migrate, args=(settings,), daemon=True)
    migrated.start()
    migrated.join(20)
    assert not migrated.is_alive(), "migrating waited for an investigation's lock"
    # The two-number form, which Postgres lists apart from the one-number form.
    assert connection.execute(
        "SELECT objsubid FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
    ).fetchall() == [(2,)]
    store.release(connection, job.investigation_id)


class StopsMidway(FakeAgent):
    """An investigation during which the worker is told to stop."""

    def __init__(self, stopping: threading.Event, *outcomes):
        super().__init__(*outcomes)
        self.stopping = stopping

    def investigate(self, alert, thread, on_call, others=()):
        self.stopping.set()
        return super().investigate(alert, thread, on_call, others)


def test_a_worker_told_to_stop_finishes_its_investigation_and_takes_no_more(
    connection, settings, monkeypatch
):
    queue_alerts(connection, 2)
    stopping = threading.Event()
    agent = StopsMidway(stopping, Investigation(INCONCLUSIVE, [], [], 5, 1, 0.1))
    worker.serve(connection, agent, settings, outbox.NoQueue(), stopping)
    assert statuses(connection) == ["inconclusive", "queued"]


def test_the_worker_s_pod_waits_for_its_investigation_before_it_stops(settings, monkeypatch):
    done = threading.Event()

    def busy_worker(settings, stopping, queue):
        stopping.wait()
        time.sleep(0.5)  # finishing its investigation
        done.set()

    monkeypatch.setattr(worker, "work", busy_worker)
    with TestClient(worker.create_app(settings)):
        pass
    assert done.is_set()


def test_the_worker_s_health_page_says_when_the_worker_has_stopped(settings, monkeypatch):
    monkeypatch.setattr(worker, "work", lambda settings, stopping, queue: None)  # ends at once
    with TestClient(worker.create_app(settings)) as client:
        for _ in range(50):
            if client.get("/healthz").status_code == 503:
                break
            time.sleep(0.05)
        assert client.get("/healthz").json() == {"detail": "stopped: worker"}


def test_the_worker_needs_no_webhook_token(settings, monkeypatch):
    """Only the agent's pod receives alerts, so only it holds the token Alertmanager shows."""
    monkeypatch.setattr(worker, "work", lambda settings, stopping, queue: stopping.wait())
    with TestClient(worker.create_app(settings.model_copy(update={"webhook_token": None}))) as client:
        assert client.get("/healthz").status_code == 200


def test_the_agent_s_pod_runs_no_worker_and_never_makes_a_model_client(settings, monkeypatch):
    """So it needs no Bedrock key (docs/scale.md, step 3)."""

    def no_model(*args, **kwargs):
        pytest.fail("the agent's pod made a model client")

    monkeypatch.setattr(model.BedrockModel, "__init__", no_model)
    monkeypatch.setattr(model.TitanEmbedder, "__init__", no_model)
    monkeypatch.setattr(worker, "work", lambda *args: pytest.fail("the agent's pod started a worker"))
    monkeypatch.setattr(server.verify, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server.decisions, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server, "keep_house", lambda settings, stopping: stopping.wait())
    with TestClient(server.create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200


def test_the_agent_s_housekeeping_takes_back_work_whose_worker_is_gone(connection, settings, monkeypatch):
    """The housekeeping runs at once and then every minute, on a connection of its own, so it takes back
    a crashed worker's investigation while another worker's live one goes on."""
    monkeypatch.setattr(
        server, "sync_alerts", lambda connection, settings, connections: None
    )  # no Alertmanager
    monkeypatch.setattr(server, "SYNC_SECONDS", 0.05)
    queue_alerts(connection, 2)
    live = db.connect(settings)
    live.autocommit = True
    running = store.take_job(live, "m", 20)
    with db.connect(settings) as crashed:
        crashed.autocommit = True
        store.take_job(crashed, "m", 20)
    stopping = threading.Event()
    housekeeping = threading.Thread(target=server.keep_house, args=(settings, stopping), daemon=True)
    housekeeping.start()
    for _ in range(100):
        if "failed" in statuses(connection):
            break
        time.sleep(0.05)
    time.sleep(0.2)  # a few more rounds, which must leave the live one alone
    stopping.set()
    housekeeping.join(5)
    assert not housekeeping.is_alive()
    assert statuses(connection) == ["running", "failed", "queued"]
    finished(live, running)
    live.close()


@pytest.mark.parametrize(
    "failing", ["SELECT id, fingerprint", "UPDATE investigations SET status = 'running'"]
)
def test_a_claim_that_fails_lets_go_of_its_lock(connection, settings, failing, monkeypatch):
    """If anything goes wrong after the investigation's lock is taken, the lock isn't left behind."""
    queue_alerts(connection, 1)
    real = connection.execute

    def execute(query, *args, **kwargs):
        if isinstance(query, str) and query.startswith(failing):
            raise RuntimeError("lost")
        return real(query, *args, **kwargs)

    monkeypatch.setattr(connection, "execute", execute)
    with pytest.raises(RuntimeError):
        store.take_job(connection, "m", 20)
    monkeypatch.undo()
    with db.connect(settings) as other:
        other.autocommit = True
        investigation_id = connection.execute("SELECT id FROM investigations").fetchone()[0]
        assert lock_is_free(other, investigation_id)
    assert statuses(connection) == ["queued"]
