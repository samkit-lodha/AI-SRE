"""How queued investigations reach the worker.

The database is the record of what needs doing. When an alert opens an incident, its investigation is
saved as "queued" in the same transaction, so neither can exist without the other (decision 12).

Locally, the worker asks the database for queued work every 2 seconds. On AWS there is also an SQS queue
(decisions 29 and 31). A relay sends one message for each queued investigation, and the worker waits on
the queue instead. This is the "outbox" pattern: the message is sent after the work is safely saved, never
instead.

A message only says that there is work. The worker then takes the most urgent queued investigation from
the database, which may not be the one the message names, and deletes the message. So a repeated message
finds nothing left to take and does no harm, and critical alerts still go first. A message that is lost,
or held back by the hourly limit, costs nothing either: the worker still checks the database every minute.
"""

import json
import logging
import re
import threading
import time
from dataclasses import dataclass

import boto3
import psycopg
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from sre_agent import db, store
from sre_agent.settings import Settings

log = logging.getLogger(__name__)

POLL_SECONDS = 2
# How long the worker waits on the queue for a message before checking for decisions again.
WAIT_SECONDS = 5
# SendMessageBatch takes at most 10 messages.
BATCH = 10
# Short timeouts, so a call that hangs fails within seconds instead of botocore's default of 60 s for each
# of several tries. While a send hangs, its batch is marked as sent, so the alert about work not sent
# can't see it (docs/scale.md, step 4, finding 6). A receive waits up to WAIT_SECONDS for a message by
# design, so its reply may take that long before the read timeout counts.
SQS_CONFIG = Config(
    connect_timeout=3,
    read_timeout=WAIT_SECONDS + 5,
    retries={"total_max_attempts": 2, "mode": "standard"},
)

_QUEUE_URL = re.compile(r"https://sqs\.([a-z0-9-]+)\.amazonaws\.com/\d{12}/[\w-]+")


@dataclass(frozen=True)
class Message:
    receipt: str
    # The investigation the message was sent for, for the logs. None if the message can't be read.
    investigation_id: int | None


class NoQueue:
    """Without SQS, there are no messages: the worker checks the database every time it is free."""

    check_every = 0

    def receive(self) -> Message | None:
        return None

    def done(self, message: Message) -> None:
        pass


class SqsQueue:
    """An SQS standard queue. It can deliver a message more than once, which the design above allows."""

    # Seconds between checks of the database for work that has no message.
    check_every = 60

    def __init__(self, url: str, client=None):
        match = _QUEUE_URL.fullmatch(url)
        if not match:
            raise ValueError(f"SRE_QUEUE_URL is not an SQS queue URL: {url!r}")
        self.url = url
        # The queue's own region, so the client can't be pointed at another one by mistake.
        self._sqs = client or boto3.client("sqs", region_name=match[1], config=SQS_CONFIG)

    def send(self, investigation_ids: list[int]) -> list[int]:
        """Announce these investigations, at most BATCH of them. Returns the ones that were sent."""
        response = self._sqs.send_message_batch(
            QueueUrl=self.url,
            Entries=[
                {"Id": str(i), "MessageBody": json.dumps({"investigation_id": i})} for i in investigation_ids
            ],
        )
        for failure in response.get("Failed", []):
            log.warning(
                "investigation=%s not sent: %s", failure["Id"], failure.get("Message", failure["Code"])
            )
        return [int(entry["Id"]) for entry in response.get("Successful", [])]

    def receive(self) -> Message | None:
        """Wait up to WAIT_SECONDS for a message. If SQS can't be reached, wait as long and return None:
        the worker carries on, and finds new work in the database within a minute."""
        try:
            response = self._sqs.receive_message(
                QueueUrl=self.url, MaxNumberOfMessages=1, WaitTimeSeconds=WAIT_SECONDS
            )
        except (BotoCoreError, ClientError) as error:
            log.warning("could not receive from the queue: %s", error)
            time.sleep(WAIT_SECONDS)
            return None
        if not response.get("Messages"):
            return None
        message = response["Messages"][0]
        try:
            investigation_id = int(json.loads(message["Body"])["investigation_id"])
        except (ValueError, KeyError, TypeError):
            investigation_id = None
        return Message(message["ReceiptHandle"], investigation_id)

    def done(self, message: Message) -> None:
        """Delete the message. If that fails, it comes back in 30 seconds and finds nothing to do."""
        try:
            self._sqs.delete_message(QueueUrl=self.url, ReceiptHandle=message.receipt)
        except (BotoCoreError, ClientError) as error:
            log.warning("could not delete a message from the queue: %s", error)


def open_queue(settings: Settings) -> NoQueue | SqsQueue:
    return SqsQueue(settings.queue_url) if settings.queue_url else NoQueue()


def relay_once(connection: psycopg.Connection, queue: SqsQueue) -> int:
    """Send a message for each queued investigation that hasn't had one. Returns how many were sent.

    Each is marked as sent before its message goes out, in a statement of its own, and the mark is taken
    off again if the message doesn't go out, so it's sent on the next try. The order matters: SQS can hand
    a message to a waiting worker before the call that sent it returns, and a worker passes over rows that
    are locked. Had the relay still held the investigation then, the worker would have found nothing to
    take, and the work would have waited for its next check of the database (seen on EKS, step 6). If the
    relay stops between marking and sending, no message is sent, and that check finds the work instead.

    The connection must be in autocommit mode, so that the marks are saved, and unlocked, at once."""
    claimed = store.claim_unsent(connection, BATCH)
    if not claimed:
        return 0
    try:
        sent = queue.send(claimed)
    except Exception:
        store.unclaim(connection, claimed)
        raise
    if turned_down := sorted(set(claimed) - set(sent)):
        store.unclaim(connection, turned_down)
    return len(sent)


def relay(settings: Settings, queue: SqsQueue, stopping: threading.Event) -> None:
    """Keep sending until told to stop. If the database or SQS can't be reached, try again shortly:
    nothing is lost meanwhile, because the investigations wait in the database."""
    while not stopping.is_set():
        try:
            with db.connect(settings) as connection:
                connection.autocommit = True
                while not stopping.is_set():
                    if relay_once(connection, queue) < BATCH:
                        stopping.wait(POLL_SECONDS)
        except (psycopg.OperationalError, BotoCoreError, ClientError) as error:
            log.warning("could not send queued investigations: %s", error)
            stopping.wait(POLL_SECONDS)
