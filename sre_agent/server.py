"""The service that runs in the cluster: receives alerts, investigates them one at a time with any similar
past incidents as hints, posts proposed fixes and records people's decisions on them, carries on paused
investigations once a person has decided, and verifies applied fixes.

The worker is safe to run as many copies, each with its own database connection (docs/scale.md, step 2):
each takes work, and each decision, under a lock, so no two take the same; each holds a lock for the
investigation it runs, which is how the others tell its work from abandoned work; and told to stop, each
finishes the investigation it has before it goes."""

import asyncio
import hmac
import logging
import threading
import time
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from sre_agent import alerts, db, decisions, outbox, store, verify
from sre_agent.agent import Agent
from sre_agent.fixes import FixProposer
from sre_agent.memory import Memory
from sre_agent.model import BedrockModel, ModelBusy, TitanEmbedder
from sre_agent.settings import Settings
from sre_agent.tools import open_sources

POLL_SECONDS = 2
# How often to ask Alertmanager what is still firing, in case a "resolved" message was lost, to close
# proposals nobody decided on, and to take back work whose worker stopped.
SYNC_SECONDS = 60
# After Bedrock turns work away for being over the account's limit, the worker waits this long before
# taking more, so that some of the limit's minute passes.
BUSY_SECONDS = 20
# Told to stop, the worker may take this much longer than the longest investigation to finish it: time for
# the proposal call and for saving. Kubernetes waits 240 s before it kills the pod (agent.yaml).
STOP_MARGIN_SECONDS = 45

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("sre_agent")


class AlertmanagerMessage(BaseModel):
    alerts: list[dict]


def work_once(
    connection: psycopg.Connection,
    agent: Agent,
    settings: Settings,
    queue: outbox.NoQueue | outbox.SqsQueue | None = None,
    message: outbox.Message | None = None,
    stopping: threading.Event | None = None,
) -> bool:
    """Investigate the next queued alert, critical ones first. Returns False if there is nothing to do.
    A message from the queue is deleted as soon as the work is taken: from then on, the database
    records it, and an investigation that outlasts the message's 30 seconds can't bring it back.

    If Bedrock turns the work away for being over the account's limit, it goes back in the queue
    without using up an attempt, and the worker waits BUSY_SECONDS before it takes more."""
    job = store.take_job(
        connection, agent.model.model_id, settings.max_investigations_per_hour, settings.worker_name
    )
    if message is not None:
        queue.done(message)
    if job is None:
        return False
    log.info("investigation=%d started alert=%s", job.investigation_id, job.alert.name)
    try:
        busy = _investigate(connection, agent, job)
    finally:
        # If the connection broke, Postgres let go of the lock with it, and `recover` on another
        # connection takes the investigation back.
        if not connection.broken:
            store.release(connection, job.investigation_id)
    if busy and stopping is not None:
        stopping.wait(BUSY_SECONDS)
    return True


def _investigate(connection: psycopg.Connection, agent: Agent, job: store.Job) -> bool:
    """Run the investigation and record what came of it. Returns True if Bedrock turned it away."""
    model = agent.model
    requests, throttled = model.requests, model.throttled
    try:
        try:
            result = agent.investigate(
                job.alert,
                store.thread(job.investigation_id),
                lambda call: store.save_call(connection, job.investigation_id, call),
            )
        finally:
            store.record_requests(
                connection, job.investigation_id, model.requests - requests, model.throttled - throttled
            )
        store.finish(connection, job.investigation_id, result)
    except psycopg.OperationalError:
        raise  # The database is gone, so there is nowhere to record the failure.
    except ModelBusy as error:
        log.warning("investigation=%d turned away by Bedrock, queued again: %s", job.investigation_id, error)
        store.fail(connection, job.investigation_id, f"{type(error).__name__}: {error}", throttled=True)
        return True
    except Exception as error:
        log.exception("investigation=%d failed", job.investigation_id)
        store.fail(connection, job.investigation_id, f"{type(error).__name__}: {error}")
        return False
    log.info(
        "investigation=%d outcome=%s seconds=%.0f%s",
        job.investigation_id,
        result.diagnosis.outcome,
        result.seconds,
        " waiting for a decision on the proposed fix" if result.waiting else "",
    )
    return False


def carry_on_once(connection: psycopg.Connection, agent: Agent) -> bool:
    """Resume the next paused investigation whose proposal has been decided on, from its saved state.
    Returns False if there is nothing to do.

    The decision stays locked until it is marked as carried out, in one transaction: another worker
    skips it meanwhile, and if this one stops midway, the lock goes and the next worker carries it out."""
    with connection.transaction():
        decided = store.next_decision(connection)
        if decided is None:
            return False
        try:
            agent.resume(store.thread(decided.investigation_id), decided.as_resume_value())
        except psycopg.OperationalError:
            raise
        except Exception as error:
            log.exception("investigation=%d could not carry on", decided.investigation_id)
            store.carried_on(connection, decided.investigation_id, f"{type(error).__name__}: {error}")
            return True
        store.carried_on(connection, decided.investigation_id)
    log.info("investigation=%d carried on decision=%s", decided.investigation_id, decided.decision)
    return True


def sync_alerts(connection: psycopg.Connection, settings: Settings) -> None:
    """Clear the alerts that Alertmanager no longer reports."""
    checked_at = connection.execute("SELECT now()").fetchone()[0]
    try:
        firing = alerts.firing(settings.alertmanager_url, settings.namespace)
    except httpx.HTTPError as error:
        log.warning("could not ask Alertmanager what is firing: %s", error)
        return
    if cleared := store.sync(connection, settings.namespace, {a.fingerprint for a in firing}, checked_at):
        log.info("%d alert(s) had cleared without a resolved message", cleared)


def housekeeping(connection: psycopg.Connection, settings: Settings) -> None:
    """The once-a-minute chores: clear alerts that stopped, close proposals nobody decided on, and take
    back investigations whose worker stopped. Every worker does them; each is safe to do at once."""
    sync_alerts(connection, settings)
    if closed := store.close_undecided(connection):
        log.info("%d proposed fix(es) closed without a decision", closed)
    if recovered := store.recover(connection):
        log.warning("%d investigation(s) whose worker stopped were queued again or given up", recovered)


def serve(
    connection: psycopg.Connection,
    agent: Agent,
    settings: Settings,
    queue: outbox.NoQueue | outbox.SqsQueue,
    stopping: threading.Event,
) -> None:
    """Work on one database connection until told to stop. A decision on a proposed fix is carried out
    before any new investigation starts. Told to stop, the worker finishes what it is doing, then takes
    nothing new.

    With SQS, the worker waits on the queue for word of new work, and checks the database itself only
    once a minute, for work whose message was lost or held back. Without it, the worker checks the
    database every time it is free."""
    synced = checked = 0.0
    while not stopping.is_set():
        if time.monotonic() - synced >= SYNC_SECONDS:
            housekeeping(connection, settings)
            synced = time.monotonic()
        if carry_on_once(connection, agent):
            continue
        message = queue.receive()
        if stopping.is_set():
            break  # A message left alone comes back to the queue, for another worker.
        if message is None and time.monotonic() - checked < queue.check_every:
            continue  # The queue was waited on, and had nothing.
        checked = time.monotonic()
        if not work_once(connection, agent, settings, queue, message, stopping) and message is None:
            stopping.wait(POLL_SECONDS)


def work(settings: Settings, stopping: threading.Event, queue: outbox.NoQueue | outbox.SqsQueue) -> None:
    """Keep investigating until told to stop, reconnecting if the database goes away."""
    model = BedrockModel(settings.model_id)
    embedder = TitanEmbedder(settings.embedding_model_id)
    sources = open_sources(settings)
    while not stopping.is_set():
        try:
            with db.connect(settings) as connection, db.checkpoints(settings) as saved:
                connection.autocommit = True
                agent = Agent(
                    model,
                    sources,
                    settings.max_tool_calls,
                    settings.max_seconds,
                    propose=FixProposer(model, sources),
                    checkpointer=saved,
                    recall=Memory(embedder, connection),
                )
                serve(connection, agent, settings, queue, stopping)
        except psycopg.OperationalError:
            log.exception("database connection lost")
            stopping.wait(POLL_SECONDS)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Run with `uvicorn --factory sre_agent.server:create_app`."""
    settings = settings or Settings()
    if settings.webhook_token is None or not settings.webhook_token.get_secret_value():
        raise RuntimeError("Set SRE_WEBHOOK_TOKEN, so that only Alertmanager can open incidents")
    expected = f"Bearer {settings.webhook_token.get_secret_value()}".encode()

    def from_alertmanager(authorization: Annotated[str, Header()] = "") -> None:
        if not hmac.compare_digest(authorization.encode(), expected):
            raise HTTPException(401, "missing or wrong token")

    stopping = threading.Event()
    queue = outbox.open_queue(settings)
    # Verifying runs on its own, so a long investigation can't delay the checks on a fix. So does the
    # relay, so new work reaches the queue while the worker is busy.
    threads = {
        "worker": threading.Thread(target=work, args=(settings, stopping, queue), daemon=True),
        "verifier": threading.Thread(target=verify.watch, args=(settings, stopping), daemon=True),
        # People decide through the cluster (decision 32). This records their decisions and posts the
        # fixes waiting for one.
        "decisions": threading.Thread(target=decisions.watch, args=(settings, stopping), daemon=True),
    }
    if isinstance(queue, outbox.SqsQueue):
        threads["relay"] = threading.Thread(
            target=outbox.relay, args=(settings, queue, stopping), daemon=True
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.migrate_on_start:
            db.migrate(settings)
        if isinstance(queue, outbox.SqsQueue):
            log.info("new work arrives through SQS: %s", queue.url)
        else:
            log.info("new work is found by checking the database every %d seconds", POLL_SECONDS)
        for thread in threads.values():
            thread.start()
        yield
        stopping.set()
        # Kubernetes allows the pod 240 s to stop. The worker finishes the investigation it has, so that
        # scaling down or a new release doesn't throw work away.
        worker = threads["worker"]
        if worker.is_alive():
            log.info("stopping: the worker finishes its investigation first")
            await asyncio.to_thread(worker.join, settings.max_seconds + STOP_MARGIN_SECONDS)
        log.info("stopped")

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz() -> dict:
        if stopped := [name for name, thread in threads.items() if not thread.is_alive()]:
            raise HTTPException(503, f"stopped: {', '.join(stopped)}")
        return {"status": "ok"}

    @app.post("/alerts", dependencies=[Depends(from_alertmanager)])
    def receive(message: AlertmanagerMessage) -> dict:
        """Alertmanager's webhook. If this fails, Alertmanager sends the same alerts again."""
        opened = 0
        with db.connect(settings) as connection:
            for payload in message.alerts:
                try:
                    alert = alerts.parse(payload)
                    alert.name, alert.service  # noqa: B018 - raises KeyError if a needed label is missing
                except (KeyError, ValueError, TypeError) as error:
                    log.warning("ignored an alert that can't be read: %r", error)
                    continue
                if alert.labels.get("namespace") != settings.namespace:
                    continue
                if payload.get("status") == "resolved":
                    store.resolve_alert(connection, alert.fingerprint)
                elif store.receive(connection, alert):
                    opened += 1
                    log.info("incident opened problem=%s severity=%s", alert.problem, alert.severity)
        return {"opened": opened}

    return app
