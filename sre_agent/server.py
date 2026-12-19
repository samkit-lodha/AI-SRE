"""The service that is always on, `sre-agent`: it receives alerts and queues them, tells the workers
through SQS on AWS, posts proposed fixes and records people's decisions on them, verifies applied fixes,
and does the once-a-minute housekeeping.

Two copies run, so that losing one, or the node it runs on, stops nothing (docs/scale.md, step 8). Both
take alerts and, on AWS, relay new work. The housekeeping, the decisions loop and the verifier each run in
one copy at a time, the one holding that part's lock, and stand by in the other (active.py).

The investigations themselves run in the workers, a deployment of their own (worker.py, docs/scale.md,
step 3). This pod never calls a model, so it holds no Bedrock key, and it can't be slowed down by a
burst of investigations.

It also serves the numbers Prometheus reads, at /metrics (metrics.py).

It works for every cluster listed in the clusters table (docs/scale.md, step 10). Each cluster's
Alertmanager sends its own token, and the token says which cluster the alerts came from."""

import hmac
import logging
import threading
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from sre_agent import active, alerts, clusters, db, decisions, metrics, outbox, store, verify
from sre_agent.settings import Settings

POLL_SECONDS = 2
# How often to ask Alertmanager what is still firing, in case a "resolved" message was lost, to close
# proposals nobody decided on, and to take back work whose worker stopped.
SYNC_SECONDS = 60

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("sre_agent")


class AlertmanagerMessage(BaseModel):
    alerts: list[dict]


def sync_alerts(
    connection: psycopg.Connection, settings: Settings, connections: clusters.Connections
) -> None:
    """Clear the alerts that each cluster's Alertmanager no longer reports. A cluster out of reach keeps
    its alerts as they are."""
    for cluster in clusters.names(connection, settings):
        checked_at = connection.execute("SELECT now()").fetchone()[0]
        try:
            alertmanager = connections.get(cluster).alertmanager
            firing = alerts.firing(alertmanager, settings.namespace, cluster)
        except (httpx.HTTPError, clusters.Unreachable) as error:
            log.warning("could not ask %s's Alertmanager what is firing: %s", cluster, error)
            connections.drop(cluster)
            continue
        fingerprints = {a.fingerprint for a in firing}
        if cleared := store.sync(connection, settings.namespace, fingerprints, checked_at, cluster):
            log.info("%d alert(s) in %s had cleared without a resolved message", cleared, cluster)


def housekeeping(
    connection: psycopg.Connection, settings: Settings, connections: clusters.Connections
) -> None:
    """The once-a-minute chores: clear alerts that stopped, close proposals nobody decided on, take back
    investigations whose worker stopped, and investigate again incidents with news that came while work
    on them was under way."""
    sync_alerts(connection, settings, connections)
    if closed := store.close_undecided(connection):
        log.info("%d proposed fix(es) closed without a decision", closed)
    if recovered := store.recover(connection):
        log.warning("%d investigation(s) whose worker stopped were queued again or given up", recovered)
    if followed := store.follow_up(connection):
        log.info("%d incident(s) investigated again: a new kind of alert came after their work", followed)


def keep_house(settings: Settings, stopping: threading.Event) -> None:
    """Once this copy is the active one for the housekeeping, do it at once, then every minute until told
    to stop, reconnecting if the database goes away. Its connection never runs an investigation, so it
    holds no investigation's lock, and `store.recover` can tell every worker's live work from abandoned
    work."""
    connections = clusters.Connections(settings)
    while not stopping.is_set():
        try:
            with db.connect(settings, "housekeeping") as connection:
                connection.autocommit = True
                if not active.take_turn(connection, "housekeeping", stopping):
                    break
                # In case the database was out of reach when this copy started.
                clusters.register_home(connection, settings)
                while not stopping.is_set():
                    housekeeping(connection, settings, connections)
                    stopping.wait(SYNC_SECONDS)
        except psycopg.OperationalError:
            log.exception("database connection lost")
            stopping.wait(POLL_SECONDS)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Run with `uvicorn --factory sre_agent.server:create_app`."""
    settings = settings or Settings()
    if settings.webhook_token is None or not settings.webhook_token.get_secret_value():
        raise RuntimeError("Set SRE_WEBHOOK_TOKEN, so that only Alertmanager can open incidents")

    stopping = threading.Event()
    queue = outbox.open_queue(settings)
    # Each runs on its own, so that none can hold up another: a slow check on a fix doesn't delay new
    # work reaching the queue, nor people's decisions being recorded.
    threads = {
        "verifier": threading.Thread(target=verify.watch, args=(settings, stopping), daemon=True),
        # People decide through the cluster (decision 32). This records their decisions and posts the
        # fixes waiting for one.
        "decisions": threading.Thread(target=decisions.watch, args=(settings, stopping), daemon=True),
        "housekeeping": threading.Thread(target=keep_house, args=(settings, stopping), daemon=True),
    }
    if isinstance(queue, outbox.SqsQueue):
        threads["relay"] = threading.Thread(
            target=outbox.relay, args=(settings, queue, stopping), daemon=True
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.migrate_on_start:
            db.migrate(settings)
        # This cluster lists itself, with its team and its Alertmanager's token. If the database is out of
        # reach now, the housekeeping does it once it's back; meanwhile this cluster is still worked for.
        try:
            with db.connect(settings) as connection:
                clusters.register_home(connection, settings)
        except psycopg.OperationalError as error:
            log.warning("could not list this cluster yet, as the database is out of reach: %s", error)
        log.info(
            "working for cluster %s, run by team %s, and any other cluster listed",
            settings.cluster,
            settings.team,
        )
        if isinstance(queue, outbox.SqsQueue):
            log.info("new work is announced to the workers through SQS: %s", queue.url)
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

    @app.get("/metrics", response_class=PlainTextResponse)
    def numbers() -> PlainTextResponse:
        """For Prometheus. Without the database there are no numbers, and Prometheus records the page as
        down, which is itself an alert (deploy/local/agent/agent-alerts.yaml)."""
        try:
            with db.connect(settings) as connection:
                text = metrics.render(connection, settings)
        except psycopg.OperationalError as error:
            log.warning("no metrics: the database can't be reached: %s", error)
            raise HTTPException(503, "the database can't be reached") from error
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4; charset=utf-8")

    home = f"Bearer {settings.webhook_token.get_secret_value()}".encode()

    def from_alertmanager(authorization: Annotated[str, Header()] = "") -> str:
        """The cluster whose Alertmanager sent this token: this one's, as SRE_WEBHOOK_TOKEN gives it, or
        another listed in the clusters table. Only their tokens' SHA-256 is kept, so finding one by that
        takes no secret to compare."""
        if hmac.compare_digest(authorization.encode(), home):
            return settings.cluster
        scheme, _, token = authorization.partition(" ")
        if scheme != "Bearer" or not token:
            raise HTTPException(401, "missing or wrong token")
        with db.connect(settings) as connection:
            cluster = clusters.by_token(connection, token)
        if cluster is None:
            raise HTTPException(401, "missing or wrong token")
        return cluster

    @app.post("/alerts")
    def receive(message: AlertmanagerMessage, cluster: Annotated[str, Depends(from_alertmanager)]) -> dict:
        """Alertmanager's webhook. If this fails, Alertmanager sends the same alerts again."""
        opened = 0
        with db.connect(settings) as connection:
            for payload in message.alerts:
                try:
                    alert = alerts.parse(payload, cluster)
                    alert.name, alert.service  # noqa: B018 - raises KeyError if a needed label is missing
                except (KeyError, ValueError, TypeError) as error:
                    log.warning("ignored an alert that can't be read: %r", error)
                    continue
                if alert.labels.get("namespace") != settings.namespace:
                    continue
                if payload.get("status") == "resolved":
                    store.resolve_alert(connection, alert.fingerprint, cluster)
                elif store.receive(connection, alert, settings.group_by_service):
                    opened += 1
                    log.info(
                        "investigation queued cluster=%s incident=%s alert=%s severity=%s",
                        cluster,
                        alert.incident_key(settings.group_by_service),
                        alert.name,
                        alert.severity,
                    )
        return {"opened": opened}

    return app
