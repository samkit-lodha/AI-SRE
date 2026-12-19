"""The queue between alert intake and the worker on AWS. SQS is replaced by a fake that keeps its messages
in a list; the database is real, as in test_queue.py."""

import json
import threading
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi.testclient import TestClient
from test_queue import INCONCLUSIVE, FakeAgent, payload, statuses

from sre_agent import db, outbox, server, store, worker
from sre_agent.agent import Investigation
from sre_agent.alerts import parse

URL = "https://sqs.ap-southeast-2.amazonaws.com/123456789012/ai-sre-investigations"


def denied(operation: str) -> ClientError:
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, operation)


class FakeSqs:
    """Keeps sent messages in a list. `fail` names investigations whose message SQS turns down."""

    def __init__(self, fail=(), error=None):
        self.messages, self.deleted, self.fail, self.error = [], [], set(fail), error

    def send_message_batch(self, QueueUrl, Entries):
        assert QueueUrl == URL and len(Entries) <= 10
        if self.error:
            raise self.error
        sent = [e for e in Entries if int(e["Id"]) not in self.fail]
        self.messages += [json.loads(e["MessageBody"]) for e in sent]
        return {
            "Successful": [{"Id": e["Id"]} for e in sent],
            "Failed": [{"Id": e["Id"], "Code": "InternalError"} for e in Entries if e not in sent],
        }

    def receive_message(self, QueueUrl, MaxNumberOfMessages, WaitTimeSeconds):
        assert (MaxNumberOfMessages, WaitTimeSeconds) == (1, outbox.WAIT_SECONDS)
        if self.error:
            raise self.error
        if not self.messages:
            return {}
        return {"Messages": [{"ReceiptHandle": "r1", "Body": json.dumps(self.messages.pop(0))}]}

    def delete_message(self, QueueUrl, ReceiptHandle):
        if self.error:
            raise self.error
        self.deleted.append(ReceiptHandle)


def sent(fake: FakeSqs) -> list[int]:
    return [m["investigation_id"] for m in fake.messages]


# The SQS client


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ai-sre-investigations",
        "http://sqs.ap-southeast-2.amazonaws.com/123456789012/ai-sre-investigations",
        "https://sqs.ap-southeast-2.amazonaws.com.example.com/123456789012/ai-sre-investigations",
    ],
)
def test_only_an_sqs_queue_url_is_accepted(url):
    with pytest.raises(ValueError, match="not an SQS queue URL"):
        outbox.SqsQueue(url)


def test_the_client_uses_the_queues_own_region():
    assert outbox.SqsQueue(URL)._sqs.meta.region_name == "ap-southeast-2"


def test_a_hung_call_to_sqs_fails_within_seconds_but_a_long_poll_has_time_to_wait():
    config = outbox.SqsQueue(URL)._sqs.meta.config
    assert config.connect_timeout == 3
    assert outbox.WAIT_SECONDS < config.read_timeout <= outbox.WAIT_SECONDS + 5
    assert config.retries == {"total_max_attempts": 2, "mode": "standard"}


def test_without_a_queue_url_the_worker_uses_the_database(settings):
    assert isinstance(outbox.open_queue(settings), outbox.NoQueue)
    assert isinstance(outbox.open_queue(settings.model_copy(update={"queue_url": URL})), outbox.SqsQueue)


def test_a_message_names_its_investigation():
    fake = FakeSqs()
    queue = outbox.SqsQueue(URL, fake)
    assert queue.send([7, 8]) == [7, 8]
    assert queue.receive() == outbox.Message("r1", 7)
    queue.done(outbox.Message("r1", 7))
    assert fake.deleted == ["r1"]


def test_a_message_that_cant_be_read_still_counts():
    fake = FakeSqs()
    fake.messages = ["not ours"]
    assert outbox.SqsQueue(URL, fake).receive() == outbox.Message("r1", None)


def test_an_empty_queue_gives_nothing():
    assert outbox.SqsQueue(URL, FakeSqs()).receive() is None


@pytest.mark.parametrize("error", [denied("ReceiveMessage"), EndpointConnectionError(endpoint_url=URL)])
def test_the_worker_carries_on_if_sqs_cant_be_reached(monkeypatch, error):
    waited = []
    monkeypatch.setattr(outbox.time, "sleep", waited.append)
    queue = outbox.SqsQueue(URL, FakeSqs(error=error))
    assert queue.receive() is None
    assert waited == [outbox.WAIT_SECONDS]  # instead of asking again at once
    queue.done(outbox.Message("r1", 7))  # logged, not raised


# The relay


def queued(connection, count: int) -> list[int]:
    """Alerts about `count` services, each with a queued investigation. Returns their ids."""
    for number in range(count):
        store.receive(connection, parse(payload(f"f{number}", service=f"service-{number}")))
    return [i for (i,) in connection.execute("SELECT id FROM investigations ORDER BY id")]


def test_each_queued_investigation_is_sent_once(connection):
    ids = queued(connection, 2)
    fake = FakeSqs()
    queue = outbox.SqsQueue(URL, fake)
    assert outbox.relay_once(connection, queue) == 2
    assert outbox.relay_once(connection, queue) == 0
    assert sent(fake) == ids


def test_a_burst_goes_out_in_batches_of_ten(connection):
    ids = queued(connection, 12)
    fake = FakeSqs()
    queue = outbox.SqsQueue(URL, fake)
    assert [outbox.relay_once(connection, queue) for _ in range(3)] == [10, 2, 0]
    assert sent(fake) == ids


def test_work_that_is_no_longer_queued_is_not_sent(connection):
    queued(connection, 3)
    store.take_job(connection, "m", 20)
    store.resolve_alert(connection, "f1")
    store.take_job(connection, "m", 20)  # skips the cleared one, takes the third
    fake = FakeSqs()
    assert outbox.relay_once(connection, outbox.SqsQueue(URL, fake)) == 0
    assert statuses(connection) == ["running", "skipped", "running"]


def test_a_message_sqs_turned_down_is_sent_again(connection):
    first, second = queued(connection, 2)
    fake = FakeSqs(fail={first})
    queue = outbox.SqsQueue(URL, fake)
    assert outbox.relay_once(connection, queue) == 1
    fake.fail.clear()
    assert outbox.relay_once(connection, queue) == 1
    assert sent(fake) == [second, first]


def test_if_sqs_cant_be_reached_nothing_is_marked_as_sent(connection):
    queued(connection, 1)
    fake = FakeSqs(error=denied("SendMessageBatch"))
    queue = outbox.SqsQueue(URL, fake)
    with pytest.raises(ClientError):
        outbox.relay_once(connection, queue)
    assert connection.execute("SELECT count(sent_at) FROM investigations").fetchone()[0] == 0
    fake.error = None
    assert outbox.relay_once(connection, queue) == 1


def test_two_relays_never_send_the_same_investigation(connection, settings):
    ids = queued(connection, 1)
    fake = FakeSqs()
    queue = outbox.SqsQueue(URL, fake)
    with db.connect(settings) as other, other.transaction():
        assert store.claim_unsent(other, outbox.BATCH) == ids  # the other relay is marking it
        assert outbox.relay_once(connection, queue) == 0
    assert outbox.relay_once(connection, queue) == 0  # and has marked it
    assert sent(fake) == []


def test_if_the_relay_stops_before_sending_the_workers_own_check_finds_the_work(connection, run_worker):
    queued(connection, 1)
    store.claim_unsent(connection, outbox.BATCH)  # marked as sent, then the relay stopped
    assert outbox.relay_once(connection, outbox.SqsQueue(URL, FakeSqs())) == 0
    run_worker(FakeAgent(DONE), None)
    assert statuses(connection) == ["inconclusive"]


def test_a_worker_woken_before_the_send_returns_finds_the_work(connection, settings):
    """SQS can hand a message to a waiting worker before the call that sent it has returned. On EKS
    this cost an investigation a minute: the worker found nothing, and waited for its own check."""
    ids = queued(connection, 1)
    taken = []

    class Quick(FakeSqs):
        def send_message_batch(self, QueueUrl, Entries):
            response = super().send_message_batch(QueueUrl, Entries)
            with db.connect(settings) as worker:  # the worker's own connection
                worker.autocommit = True
                taken.append(store.take_job(worker, "m", 20))
            return response

    assert outbox.relay_once(connection, outbox.SqsQueue(URL, Quick())) == 1
    assert [job.investigation_id for job in taken if job] == ids
    assert statuses(connection) == ["running"]


def test_a_retry_gets_its_own_message(connection):
    queued(connection, 1)
    fake = FakeSqs()
    queue = outbox.SqsQueue(URL, fake)
    outbox.relay_once(connection, queue)
    store.fail(connection, store.take_job(connection, "m", 20).investigation_id, "boom")
    assert outbox.relay_once(connection, queue) == 1
    assert sent(fake) == queued(connection, 0)  # the first attempt and the retry


def test_the_relay_keeps_going_after_an_error(monkeypatch, settings):
    stopping = threading.Event()
    calls = []

    def relay_once(connection, queue):
        calls.append(1)
        if len(calls) == 1:
            raise denied("SendMessageBatch")
        stopping.set()
        return 0

    monkeypatch.setattr(outbox, "relay_once", relay_once)
    monkeypatch.setattr(outbox, "POLL_SECONDS", 0)
    outbox.relay(settings, outbox.SqsQueue(URL, FakeSqs()), stopping)
    assert len(calls) == 2


# The worker


DONE = Investigation(INCONCLUSIVE, [], [], 5, 1, 0.1)


def test_a_message_brings_the_most_urgent_work_not_the_one_it_names(connection, settings):
    store.receive(connection, parse(payload("f1", alertname="HighLatency", severity="warning")))
    store.receive(connection, parse(payload("f2", severity="critical", service="cart")))
    fake = FakeSqs()
    queue = outbox.SqsQueue(URL, fake)
    agent = FakeAgent(DONE)
    assert worker.work_once(connection, agent, settings, queue, outbox.Message("r1", 1)) is True
    assert statuses(connection) == ["queued", "inconclusive"]
    assert fake.deleted == ["r1"]


def test_a_repeated_message_finds_nothing_and_is_deleted(connection, settings):
    fake = FakeSqs()
    assert (
        worker.work_once(
            connection, FakeAgent(), settings, outbox.SqsQueue(URL, fake), outbox.Message("r2", 1)
        )
        is False
    )
    assert fake.deleted == ["r2"]


def test_the_hourly_limit_deletes_the_message_but_keeps_the_work(connection, settings):
    queued(connection, 1)
    fake = FakeSqs()
    limited = settings.model_copy(update={"max_investigations_per_hour": 0})
    assert (
        worker.work_once(
            connection, FakeAgent(), limited, outbox.SqsQueue(URL, fake), outbox.Message("r1", 1)
        )
        is False
    )
    assert fake.deleted == ["r1"]
    assert statuses(connection) == ["queued"]


class ScriptedQueue:
    """Hands the worker these messages in turn (None: the wait ended with none), then stops it."""

    check_every = 60

    def __init__(self, stopping, *deliveries):
        self.stopping, self.deliveries, self.deleted = stopping, list(deliveries), []

    def receive(self):
        if not self.deliveries:
            self.stopping.set()
            return None
        return self.deliveries.pop(0)

    def done(self, message):
        self.deleted.append(message)


@pytest.fixture
def run_worker(monkeypatch, settings):
    """Runs the real worker loop with a fake agent, and no calls to Bedrock."""

    histories = []  # what each agent's fix proposer found applied to shop, read while the worker ran

    def run(agent, *deliveries) -> ScriptedQueue:
        monkeypatch.setattr(worker, "BedrockModel", lambda model_id: agent.model)
        monkeypatch.setattr(worker, "TitanEmbedder", lambda model_id: None)
        cluster = SimpleNamespace(sources=lambda namespace: None)
        monkeypatch.setattr(
            worker.clusters, "Connections", lambda settings: SimpleNamespace(get=lambda name: cluster)
        )
        monkeypatch.setattr(
            worker, "FixProposer", lambda model, sources, history: histories.append(history("shop"))
        )
        monkeypatch.setattr(worker, "Memory", lambda embedder, connection, team: None)
        monkeypatch.setattr(worker, "Agent", lambda *args, **kwargs: agent)
        stopping = threading.Event()
        queue = ScriptedQueue(stopping, *deliveries)
        worker.work(settings, stopping, queue)
        return queue

    run.histories = histories
    return run


def test_with_sqs_the_worker_checks_the_database_once_a_minute(connection, run_worker):
    queued(connection, 2)
    # The first check finds the first; the second waits for its message or the next check.
    run_worker(FakeAgent(DONE), None, None, None)
    assert statuses(connection) == ["inconclusive", "queued"]


def test_the_worker_s_fix_proposer_reads_the_fixes_from_its_database(connection, run_worker, monkeypatch):
    reads, applied_fixes = [], store.applied_fixes
    monkeypatch.setattr(
        store,
        "applied_fixes",
        lambda connection, cluster, service: (
            reads.append((cluster, service)) or applied_fixes(connection, cluster, service)
        ),
    )
    queued(connection, 1)
    run_worker(FakeAgent(DONE), None)
    assert reads == [("ai-sre", "shop")]  # the alert's cluster
    assert run_worker.histories == [[]]  # read from the database while the worker ran; none applied yet


def test_with_sqs_a_message_starts_the_next_investigation_at_once(connection, run_worker):
    queued(connection, 2)
    message = outbox.Message("r1", 2)
    queue = run_worker(FakeAgent(DONE, DONE), None, message, None)
    assert statuses(connection) == ["inconclusive", "inconclusive"]
    assert queue.deleted == [message]


def test_the_service_starts_a_relay_only_with_sqs(connection, settings, monkeypatch):
    monkeypatch.setattr(server, "keep_house", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server.verify, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server.decisions, "watch", lambda settings, stopping: stopping.wait())
    relayed = []
    monkeypatch.setattr(
        outbox, "relay", lambda settings, queue, stopping: relayed.append(queue) or stopping.wait()
    )
    with TestClient(server.create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200
    assert relayed == []
    with TestClient(server.create_app(settings.model_copy(update={"queue_url": URL}))) as client:
        assert client.get("/healthz").status_code == 200
    assert [queue.url for queue in relayed] == [URL]
