"""Verification: after the fixer applies a fix, watch the symptom until it is gone, for up to 5 minutes.

Every 15 seconds the agent checks three things. All of them only read:
1. The condition of every kind of alert in the incident, as Prometheus evaluates it, no longer holds for
   the service. That includes alerts that joined the incident after the investigation.
2. The rollout has finished: every pod the deployment wants is ready, on its latest version.
3. The service is serving requests. Without requests, "no errors" would prove nothing.

The fix is resolved once all three have held at every check for a full minute. If that hasn't happened
5 minutes after the watch began, a person takes over, with a command that undoes the fix if they decide
to. No second fix is tried. Either way, the incident is remembered with its outcome, for later ones.

Each fix is checked in the cluster it was applied in, with the agent's read-only account there
(docs/scale.md, step 10).
"""

import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC

import httpx
import psycopg
from kubernetes.client import ApiException
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sre_agent import active, clusters, db, memory
from sre_agent.alerts import service_from
from sre_agent.settings import Settings
from sre_agent.tools import Sources, ToolError
from sre_agent.tools.metrics import build_query
from sre_agent.tools.workloads import read_deployment

WATCH_MINUTES = 5
CHECK_SECONDS = 15
CLEAR_SECONDS = 60  # how long the symptom must stay gone
POLL_SECONDS = 2
INCOMPLETE = "the check couldn't be completed"

log = logging.getLogger("sre_agent.verify")


@dataclass(frozen=True)
class Check:
    clear: bool
    seen: list[str]  # what was wrong, or if nothing was, what was measured


def _query(sources: Sources, path: str, params: dict):
    response = sources.prometheus.get(path, params=params)
    response.raise_for_status()
    return response.json()["data"]


def alert_conditions(sources: Sources, alert_name: str) -> list[str]:
    """The query behind each alert rule with this name, as Prometheus runs it."""
    groups = _query(sources, "/api/v1/rules", {"type": "alert"})["groups"]
    return [rule["query"] for group in groups for rule in group["rules"] if rule["name"] == alert_name]


def _about(labels: dict, service: str) -> bool:
    try:
        return service_from(labels) == service
    except KeyError:
        return False


def look(sources: Sources, alert_names: str | Sequence[str], service: str) -> Check:
    """One check of the conditions of the incident's alerts, the rollout and the traffic."""
    names = [alert_names] if isinstance(alert_names, str) else list(alert_names)
    wrong, fine = [], []
    try:
        for alert_name in names:
            conditions = alert_conditions(sources, alert_name)
            if not conditions:
                wrong.append(
                    f"Prometheus has no alert rule named {alert_name}, so the symptom can't be measured"
                )
            values = [
                float(result["value"][1])
                for query in conditions
                for result in _query(sources, "/api/v1/query", {"query": query})["result"]
                if result["metric"].get("namespace") == sources.namespace
                and _about(result["metric"], service)
            ]
            if values:
                wrong.append(f"{alert_name}'s condition still holds, at {max(values):.3g}")
            elif conditions:
                fine.append(f"{alert_name}'s condition no longer holds")

        deployment = read_deployment(sources, service)
        wanted, status = deployment.spec.replicas, deployment.status
        ready, latest, total = status.ready_replicas or 0, status.updated_replicas or 0, status.replicas or 0
        if (status.observed_generation or 0) < deployment.metadata.generation or not (
            ready == latest == total == wanted
        ):
            wrong.append(
                f"the rollout isn't finished: {ready} of {wanted} pods ready, {latest} on the latest version,"
                f" {total} in all"
            )
        else:
            fine.append(f"all {wanted} pods ready on the latest version")

        result = _query(
            sources, "/api/v1/query", {"query": build_query("request_rate", sources.namespace, service)}
        )
        rate = float(result["result"][0]["value"][1]) if result["result"] else 0.0
        if rate > 0:
            fine.append(f"serving {rate:.1f} requests per second")
        else:
            wrong.append("no requests were measured in the last minute")
    except (httpx.HTTPError, ApiException, ToolError, KeyError, ValueError) as error:
        reason = f"{error.status} {error.reason}" if isinstance(error, ApiException) else str(error)
        wrong.append(f"{INCOMPLETE}: {type(error).__name__}: {reason[:200]}")
    return Check(not wrong, wrong or fine)


def start(connection: Connection) -> int:
    """Start watching each fix the fixer has just applied. Fixes applied before the watch window, such
    as while the agent was down for longer, are left as they are."""
    return connection.execute(
        "INSERT INTO verifications (investigation_id, deadline)"
        " SELECT investigation_id, now() + make_interval(mins => %s) FROM fixes f"
        " WHERE status = 'applied' AND finished_at > now() - make_interval(mins => %s)"
        "   AND NOT EXISTS (SELECT 1 FROM verifications v WHERE v.investigation_id = f.investigation_id)"
        " ON CONFLICT DO NOTHING",
        (WATCH_MINUTES, WATCH_MINUTES),
    ).rowcount


def due(connection: Connection) -> dict | None:
    """The watched fix that was checked longest ago, if its next check is due."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT w.investigation_id, i.cluster, f.service, f.action, f.before,"
            " f.finished_at AS applied_at,"
            # Every kind of alert the incident has had, including any that came after the investigation.
            " ARRAY(SELECT DISTINCT a.labels ->> 'alertname' FROM alerts a WHERE a.incident_id = i.id"
            "   ORDER BY 1) AS alerts"
            " FROM verifications w JOIN fixes f USING (investigation_id)"
            " JOIN investigations v ON v.id = w.investigation_id JOIN incidents i ON i.id = v.incident_id"
            " WHERE w.status = 'watching'"
            "   AND (w.checked_at IS NULL OR w.checked_at <= now() - make_interval(secs => %s))"
            " ORDER BY w.checked_at NULLS FIRST LIMIT 1",
            (CHECK_SECONDS,),
        ).fetchone()


def undo_command(fix: dict, namespace: str) -> str | None:
    """A command that puts the service back as it was before the fix."""
    service, before = fix["service"], fix["before"] or {}
    target = f"deployment/{service} -n {namespace}"
    if fix["action"] == "rollback" and before.get("revision"):
        # The release rolled back from keeps its revision number, so it can be returned to.
        return f"kubectl rollout undo {target} --to-revision={before['revision']}"
    if fix["action"] == "set_memory_limit" and before.get("memory_limit"):
        return f"kubectl set resources {target} -c {service} --limits=memory={before['memory_limit']}"
    if fix["action"] == "scale" and before.get("replicas"):
        return f"kubectl scale {target} --replicas={before['replicas']}"
    return None


def _duration(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def record(connection: Connection, fix: dict, check: Check, namespace: str) -> str | None:
    """Save one check, and decide once the symptom has stayed gone or the time is up. Returns
    'resolved' or 'unresolved' once decided, else None."""
    with connection.transaction():
        row = connection.execute(
            "UPDATE verifications SET checked_at = now(),"
            "   clear_since = CASE WHEN %(clear)s THEN coalesce(clear_since, now()) END,"
            "   checks = checks || jsonb_build_array(jsonb_build_object("
            "     'at', now(), 'clear', %(clear)s, 'seen', %(seen)s::jsonb))"
            " WHERE investigation_id = %(id)s"
            " RETURNING now() - clear_since >= make_interval(secs => %(stay)s), now() >= deadline,"
            "   clear_since, clear_since - %(applied)s",
            {
                "clear": check.clear,
                "seen": Jsonb(check.seen),
                "id": fix["investigation_id"],
                "stay": CLEAR_SECONDS,
                "applied": fix["applied_at"],
            },
        ).fetchone()
        stayed_clear, time_up, clear_since, after_fix = row
        # The verdict is for the person reading the record. The lesson is what incident memory keeps.
        if stayed_clear:
            status, undo = "resolved", None
            verdict = (
                f"Resolved: the symptom has been gone since {clear_since.astimezone(UTC):%H:%M:%S} UTC,"
                f" {_duration(after_fix.total_seconds())} after the fix, and stayed gone at every check"
                f" for a minute: {'; '.join(check.seen)}."
            )
            lesson = (
                f"Resolved: the symptom was gone {_duration(after_fix.total_seconds())} after the fix,"
                " and stayed gone."
            )
        elif time_up:
            status, undo = "unresolved", undo_command(fix, namespace)
            if check.clear:
                since = clear_since.astimezone(UTC)
                now = f"the symptom has been gone only since {since:%H:%M:%S} UTC, too briefly"
                lesson = "the symptom came and went, and hadn't stayed gone for a minute"
            else:
                now = "; ".join(check.seen)
                lesson = "the symptom was still there"
            verdict = (
                f"Not resolved {WATCH_MINUTES} minutes after the fix: {now}. A person should take over."
                " No second fix will be tried."
            )
            lesson = f"Not resolved: {WATCH_MINUTES} minutes after the fix, {lesson}."
        else:
            return None
        connection.execute(
            "UPDATE verifications SET status = %s, verdict = %s, undo = %s, finished_at = now()"
            " WHERE investigation_id = %s",
            (status, verdict, undo, fix["investigation_id"]),
        )
        connection.execute(
            "UPDATE investigations SET status = %s WHERE id = %s", (status, fix["investigation_id"])
        )
        memory.remember(connection, fix["investigation_id"], status, lesson)
    return status


def verify_once(connection: Connection, connections: clusters.Connections, namespace: str) -> bool:
    """Start watching newly applied fixes, then make the next check that is due, in the fix's cluster.
    Returns False if no check was due."""
    start(connection)
    fix = due(connection)
    if fix is None:
        return False
    try:
        sources = connections.get(fix["cluster"]).sources(namespace)
    except clusters.Unreachable as error:
        check = Check(False, [f"{INCOMPLETE}: {error}"])
    else:
        check = look(sources, fix["alerts"], fix["service"])
    if any(seen.startswith(INCOMPLETE) for seen in check.seen):
        connections.drop(fix["cluster"])  # connect afresh next time, in case its token was replaced
    if status := record(connection, fix, check, namespace):
        level = logging.INFO if status == "resolved" else logging.WARNING
        log.log(level, "investigation=%d %s after the fix", fix["investigation_id"], status)
    return True


def watch(
    settings: Settings, stopping: threading.Event, connections: clusters.Connections | None = None
) -> None:
    """Once this copy is the active one for the verifier, keep verifying until told to stop, reconnecting
    if the database goes away."""
    connections = connections or clusters.Connections(settings)
    while not stopping.is_set():
        try:
            with db.connect(settings, "verifier") as connection:
                connection.autocommit = True
                if not active.take_turn(connection, "verifier", stopping):
                    break
                while not stopping.is_set():
                    if not verify_once(connection, connections, settings.namespace):
                        stopping.wait(POLL_SECONDS)
        except psycopg.OperationalError:
            log.exception("database connection lost")
            stopping.wait(POLL_SECONDS)
