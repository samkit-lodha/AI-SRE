"""The worker: investigates queued alerts, critical ones first, with any similar past incidents as hints,
and carries on paused investigations once a person has decided. It runs in a deployment of its own,
`sre-worker`, as one pod or several (docs/scale.md, step 3). It is the only program that calls the models,
so only its pods hold the Bedrock key, and it may only read the app it investigates.

Many workers can run at once, each with its own database connection (docs/scale.md, step 2): each takes
work, and each decision, under a lock, so no two take the same; each holds a lock for the investigation it
runs, which is how the agent's housekeeping tells its work from abandoned work; and told to stop, each
finishes the investigation it has before it goes.

With many clusters (docs/scale.md, step 10), a worker investigates each alert in the cluster it came from,
with the worker's read-only account there, and is shown only memories of the team that runs it.

Run with `uvicorn --factory sre_agent.worker:create_app`. Its only page is /healthz, for Kubernetes."""

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, HTTPException

from sre_agent import clusters, db, outbox, store
from sre_agent.agent import Agent
from sre_agent.fixes import FixProposer
from sre_agent.memory import Memory
from sre_agent.model import BedrockModel, ModelBusy, TitanEmbedder
from sre_agent.settings import Settings

POLL_SECONDS = 2
# After Bedrock turns work away for being over the account's limit, the worker waits this long before
# taking more, so that some of the limit's minute passes.
BUSY_SECONDS = 20
# Told to stop, the worker may take this much longer than the longest investigation to finish it: time for
# the proposal call and for saving. Kubernetes waits 240 s before it kills the pod (worker.yaml).
STOP_MARGIN_SECONDS = 45

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("sre_agent")


class Agents:
    """An agent for each cluster and team, made when first needed: it reads that cluster, with the worker's
    account there, and recalls that team's memories. They share one model, one database connection and
    one store of paused investigations."""

    def __init__(self, make: Callable[[str, str], Agent], home: str):
        self.make, self.home = make, home
        self.made: dict[tuple[str, str], Agent] = {}

    def __call__(self, cluster: str, team: str) -> Agent:
        if (cluster, team) not in self.made:
            self.made[(cluster, team)] = self.make(cluster, team)
        return self.made[(cluster, team)]

    def any(self) -> Agent:
        """One to carry on a paused investigation with: carrying on reads nothing from any cluster."""
        return next(iter(self.made.values()), None) or self(self.home, self.home)


def work_once(
    connection: psycopg.Connection,
    agent: Agent | Agents,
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
    model_id = (agent.any() if isinstance(agent, Agents) else agent).model.model_id
    job = store.take_job(connection, model_id, settings.max_investigations_per_hour, settings.worker_name)
    if message is not None:
        queue.done(message)
    if job is None:
        return False
    log.info(
        "investigation=%d started cluster=%s alert=%s%s",
        job.investigation_id,
        job.cluster,
        job.alert.name,
        f" with {len(job.others)} more" if job.others else "",
    )
    try:
        if isinstance(agent, Agents):
            try:
                agent = agent(job.cluster, job.team or job.cluster)
            except clusters.Unreachable as error:
                log.warning("investigation=%d can't be run: %s", job.investigation_id, error)
                store.fail(connection, job.investigation_id, f"{type(error).__name__}: {error}")
                return True
        busy = _investigate(connection, agent, job)
    finally:
        # If the connection broke, Postgres let go of the lock with it, and the agent's housekeeping
        # takes the investigation back.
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
                others=job.others,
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


def carry_on_once(connection: psycopg.Connection, agent: Agent | Agents) -> bool:
    """Resume the next paused investigation whose proposal has been decided on, from its saved state.
    Returns False if there is nothing to do.

    The decision stays locked until it is marked as carried out, in one transaction: another worker
    skips it meanwhile, and if this one stops midway, the lock goes and the next worker carries it out."""
    with connection.transaction():
        decided = store.next_decision(connection)
        if decided is None:
            return False
        if isinstance(agent, Agents):
            agent = agent.any()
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


def serve(
    connection: psycopg.Connection,
    agent: Agent | Agents,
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
    checked = 0.0
    while not stopping.is_set():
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
    connections = clusters.Connections(settings)
    while not stopping.is_set():
        try:
            with db.connect(settings) as connection, db.checkpoints(settings) as saved:
                connection.autocommit = True

                def make(cluster: str, team: str) -> Agent:
                    sources = connections.get(cluster).sources(settings.namespace)
                    return Agent(
                        model,
                        sources,
                        settings.max_tool_calls,
                        settings.max_seconds,
                        propose=FixProposer(
                            model, sources, lambda service: store.applied_fixes(connection, cluster, service)
                        ),
                        checkpointer=saved,
                        recall=Memory(embedder, connection, team),
                    )

                serve(connection, Agents(make, settings.cluster), settings, queue, stopping)
        except psycopg.OperationalError:
            log.exception("database connection lost")
            stopping.wait(POLL_SECONDS)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Run with `uvicorn --factory sre_agent.worker:create_app`."""
    settings = settings or Settings()
    stopping = threading.Event()
    queue = outbox.open_queue(settings)
    worker = threading.Thread(target=work, args=(settings, stopping, queue), daemon=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.migrate_on_start:
            db.migrate(settings)  # under a lock, so the agent's pod may migrate at the same moment
        if isinstance(queue, outbox.SqsQueue):
            log.info("new work arrives through SQS: %s", queue.url)
        else:
            log.info("new work is found by checking the database every %d seconds", POLL_SECONDS)
        worker.start()
        yield
        stopping.set()
        # Kubernetes allows the pod 240 s to stop. The worker finishes the investigation it has, so that
        # scaling down or a new release doesn't throw work away.
        if worker.is_alive():
            log.info("stopping: the worker finishes its investigation first")
            await asyncio.to_thread(worker.join, settings.max_seconds + STOP_MARGIN_SECONDS)
        log.info("stopped")

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz() -> dict:
        if not worker.is_alive():
            raise HTTPException(503, "stopped: worker")
        return {"status": "ok"}

    return app
