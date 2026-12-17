"""The service that runs in the cluster: receives alerts, investigates them one at a time with any similar
past incidents as hints, posts proposed fixes and records people's decisions on them, carries on paused
investigations once a person has decided, and verifies applied fixes."""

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
from sre_agent.model import BedrockModel, TitanEmbedder
from sre_agent.settings import Settings
from sre_agent.tools import open_sources

POLL_SECONDS = 2
# How often to ask Alertmanager what is still firing, in case a "resolved" message was lost.
SYNC_SECONDS = 60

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
) -> bool:
    """Investigate the next queued alert, critical ones first. Returns False if there is nothing to do.
    A message from the queue is deleted as soon as the work is taken: from then on, the database
    records it, and an investigation that outlasts the message's 30 seconds can't bring it back."""
    job = store.take_job(connection, agent.model.model_id, settings.max_investigations_per_hour)
    if message is not None:
        queue.done(message)
    if job is None:
        return False
    log.info("investigation=%d started alert=%s", job.investigation_id, job.alert.name)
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
    except Exception as error:
        log.exception("investigation=%d failed", job.investigation_id)
        store.fail(connection, job.investigation_id, f"{type(error).__name__}: {error}")
        return True
    log.info(
        "investigation=%d outcome=%s seconds=%.0f%s",
        job.investigation_id,
        result.diagnosis.outcome,
        result.seconds,
        " waiting for a decision on the proposed fix" if result.waiting else "",
    )
    return True


def carry_on_once(connection: psycopg.Connection, agent: Agent) -> bool:
    """Resume the next paused investigation whose proposal has been decided on, from its saved state.
    Returns False if there is nothing to do."""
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


def work(settings: Settings, stopping: threading.Event, queue: outbox.NoQueue | outbox.SqsQueue) -> None:
    """Keep investigating until told to stop, reconnecting if the database goes away. A decision on
    a proposed fix is carried out before any new investigation starts.

    With SQS, the worker waits on the queue for word of new work, and checks the database itself only
    once a minute, for work whose message was lost or held back. Without it, the worker checks the
    database every time it is free."""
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
                if unfinished := store.recover(connection):
                    log.warning("%d unfinished investigation(s) from an earlier run", unfinished)
                synced = checked = 0.0
                while not stopping.is_set():
                    if time.monotonic() - synced >= SYNC_SECONDS:
                        sync_alerts(connection, settings)
                        if closed := store.close_undecided(connection):
                            log.info("%d proposed fix(es) closed without a decision", closed)
                        synced = time.monotonic()
                    if carry_on_once(connection, agent):
                        continue
                    message = queue.receive()
                    if message is None and time.monotonic() - checked < queue.check_every:
                        continue  # The queue was waited on, and had nothing.
                    checked = time.monotonic()
                    if not work_once(connection, agent, settings, queue, message) and message is None:
                        stopping.wait(POLL_SECONDS)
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
