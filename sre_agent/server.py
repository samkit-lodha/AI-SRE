"""The service that runs in the cluster: receives alerts, and investigates them one at a time."""

import logging
import threading
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from sre_agent import alerts, db, store
from sre_agent.agent import investigate
from sre_agent.model import BedrockModel
from sre_agent.settings import Settings
from sre_agent.tools import open_sources

POLL_SECONDS = 2

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("sre_agent")


class AlertmanagerMessage(BaseModel):
    alerts: list[dict]


def work_once(connection: psycopg.Connection, model, sources, settings: Settings) -> bool:
    """Investigate the next queued alert. Returns False if there is nothing to do."""
    job = store.take_job(connection, model.model_id, settings.max_investigations_per_hour)
    if job is None:
        return False
    log.info("investigation=%d started alert=%s", job.investigation_id, job.alert.name)
    try:
        result = investigate(
            job.alert,
            model,
            sources,
            settings.max_tool_calls,
            settings.max_seconds,
            lambda call: store.save_call(connection, job.investigation_id, call),
        )
        store.finish(connection, job.investigation_id, result)
    except psycopg.OperationalError:
        raise  # The database is gone, so there is nowhere to record the failure.
    except Exception as error:
        log.exception("investigation=%d failed", job.investigation_id)
        store.fail(connection, job.investigation_id, f"{type(error).__name__}: {error}")
        return True
    log.info(
        "investigation=%d outcome=%s seconds=%.0f",
        job.investigation_id,
        result.diagnosis.outcome,
        result.seconds,
    )
    return True


def work(settings: Settings, stopping: threading.Event) -> None:
    """Keep investigating until told to stop, reconnecting if the database goes away."""
    model = BedrockModel(settings.model_id)
    sources = open_sources(settings)
    while not stopping.is_set():
        try:
            with db.connect(settings) as connection:
                connection.autocommit = True
                if unfinished := store.recover(connection):
                    log.warning("%d unfinished investigation(s) from an earlier run", unfinished)
                while not stopping.is_set():
                    if not work_once(connection, model, sources, settings):
                        stopping.wait(POLL_SECONDS)
        except psycopg.OperationalError:
            log.exception("database connection lost")
            stopping.wait(POLL_SECONDS)


def create_app(settings: Settings) -> FastAPI:
    stopping = threading.Event()
    worker = threading.Thread(target=work, args=(settings, stopping), daemon=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with db.connect(settings) as connection:
            db.migrate(connection)
        worker.start()
        yield
        stopping.set()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz() -> dict:
        if not worker.is_alive():
            raise HTTPException(503, "the worker has stopped")
        return {"status": "ok"}

    @app.post("/alerts")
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
                    store.resolve_incident(connection, alert.fingerprint)
                elif store.receive(connection, alert):
                    opened += 1
                    log.info("incident opened alert=%s service=%s", alert.name, alert.service)
        return {"opened": opened}

    return app


app = create_app(Settings())
