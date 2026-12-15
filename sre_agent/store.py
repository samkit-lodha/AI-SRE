"""Saving incidents, investigations and tool calls. The database also serves as the work queue."""

from dataclasses import dataclass
from datetime import datetime

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sre_agent.agent import Investigation, ToolCall
from sre_agent.alerts import Alert

MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class Job:
    investigation_id: int
    alert: Alert


def open_incident(connection: Connection, alert: Alert) -> tuple[int, bool]:
    """Add the alert to the open incident for its problem, or open one. Returns the incident and
    whether it is new. A repeated alert changes nothing."""
    with connection.transaction():
        # A later start means the alert stopped and came back, so the "resolved" message was lost.
        # Without this, the old incident would hide every future alert of the same kind.
        connection.execute(
            "UPDATE alerts SET resolved_at = now()"
            " WHERE fingerprint = %s AND resolved_at IS NULL AND started_at < %s",
            (alert.fingerprint, alert.started_at),
        )
        _close_finished_incidents(connection)
        if repeated := connection.execute(
            "SELECT incident_id FROM alerts WHERE fingerprint = %s AND resolved_at IS NULL",
            (alert.fingerprint,),
        ).fetchone():
            return repeated[0], False

        new = connection.execute(
            "INSERT INTO incidents (key, fingerprint, alert, severity, labels, annotations, started_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (key) WHERE resolved_at IS NULL DO NOTHING RETURNING id",
            (
                alert.problem,
                alert.fingerprint,
                alert.name,
                alert.severity,
                Jsonb(alert.labels),
                Jsonb(alert.annotations),
                alert.started_at,
            ),
        ).fetchone()
        incident_id = (
            new[0]
            if new
            else connection.execute(
                "SELECT id FROM incidents WHERE key = %s AND resolved_at IS NULL", (alert.problem,)
            ).fetchone()[0]
        )
        connection.execute(
            "INSERT INTO alerts (incident_id, fingerprint, labels, annotations, started_at)"
            " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (fingerprint) WHERE resolved_at IS NULL DO NOTHING",
            (incident_id, alert.fingerprint, Jsonb(alert.labels), Jsonb(alert.annotations), alert.started_at),
        )
        return incident_id, new is not None


def _close_finished_incidents(connection: Connection) -> None:
    """An incident is over when every alert in it has cleared."""
    connection.execute(
        "UPDATE incidents i SET resolved_at = now() WHERE resolved_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM alerts a WHERE a.incident_id = i.id AND a.resolved_at IS NULL)"
    )


def resolve_alert(connection: Connection, fingerprint: str) -> None:
    with connection.transaction():
        connection.execute(
            "UPDATE alerts SET resolved_at = now() WHERE fingerprint = %s AND resolved_at IS NULL",
            (fingerprint,),
        )
        _close_finished_incidents(connection)


def sync(connection: Connection, namespace: str, firing: set[str], checked_at: datetime) -> int:
    """Clear the namespace's open alerts that Alertmanager no longer reports, given the fingerprints it
    reported at checked_at. This catches "resolved" messages that were lost. Returns how many cleared."""
    with connection.transaction():
        cleared = connection.execute(
            "UPDATE alerts SET resolved_at = now()"
            " WHERE resolved_at IS NULL AND labels ->> 'namespace' = %s AND NOT (fingerprint = ANY(%s))"
            # An alert received after the check may simply be newer than Alertmanager's answer.
            " AND received_at < %s",
            (namespace, list(firing), checked_at),
        ).rowcount
        _close_finished_incidents(connection)
    return cleared


def receive(connection: Connection, alert: Alert) -> bool:
    """Add the alert to an incident, and queue an investigation if the incident is new.
    Returns False if the alert was repeated or joined an incident already open."""
    with connection.transaction():
        incident_id, is_new = open_incident(connection, alert)
        if is_new:
            _queue(connection, incident_id)
        return is_new


def _queue(connection: Connection, incident_id: int) -> None:
    connection.execute(
        "INSERT INTO investigations (incident_id, model, triggered_by) VALUES (%s, '', 'alert')",
        (incident_id,),
    )


def take_job(connection: Connection, model: str, max_per_hour: int) -> Job | None:
    """Claim the next queued investigation, critical alerts first, unless the hourly limit on model
    spending is reached. Work whose alerts have already cleared is skipped, not investigated."""
    connection.execute(
        "UPDATE investigations SET status = 'skipped', finished_at = now(),"
        " error = 'The alert cleared before the investigation started'"
        " WHERE status = 'queued'"
        " AND incident_id IN (SELECT id FROM incidents WHERE resolved_at IS NOT NULL)"
    )
    row = connection.execute(
        "UPDATE investigations SET status = 'running', started_at = now(), model = %s"
        " WHERE id = (SELECT v.id FROM investigations v JOIN incidents i ON i.id = v.incident_id"
        "             WHERE v.status = 'queued'"
        "             ORDER BY i.severity = 'critical' DESC, v.id LIMIT 1 FOR UPDATE OF v SKIP LOCKED)"
        " AND (SELECT count(*) FROM investigations"
        "      WHERE triggered_by = 'alert' AND started_at > now() - interval '1 hour') < %s"
        " RETURNING id, incident_id",
        (model, max_per_hour),
    ).fetchone()
    if row is None:
        return None
    alert = connection.execute(
        "SELECT fingerprint, labels, annotations, started_at FROM incidents WHERE id = %s", (row[1],)
    ).fetchone()
    return Job(row[0], Alert(*alert))


def start_manual(connection: Connection, incident_id: int, model: str) -> int:
    return connection.execute(
        "INSERT INTO investigations (incident_id, model, status, started_at)"
        " VALUES (%s, %s, 'running', now()) RETURNING id",
        (incident_id, model),
    ).fetchone()[0]


def save_call(connection: Connection, investigation_id: int, call: ToolCall) -> None:
    connection.execute(
        "INSERT INTO tool_calls (investigation_id, position, tool, arguments, result, is_error, duration_ms)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (
            investigation_id,
            int(call.id[1:]),
            call.tool,
            Jsonb(call.arguments),
            call.result,
            call.is_error,
            call.duration_ms,
        ),
    )


def finish(connection: Connection, investigation_id: int, investigation: Investigation) -> None:
    connection.execute(
        "UPDATE investigations SET status = %s, diagnosis = %s, input_tokens = %s, output_tokens = %s,"
        " finished_at = now() WHERE id = %s",
        (
            investigation.diagnosis.outcome,
            Jsonb(investigation.diagnosis.model_dump() | {"problems": investigation.problems}),
            investigation.input_tokens,
            investigation.output_tokens,
            investigation_id,
        ),
    )


def fail(connection: Connection, investigation_id: int, error: str) -> None:
    """Record a failure. One started by an alert is queued again until it runs out of attempts."""
    with connection.transaction():
        incident_id, triggered_by = connection.execute(
            "UPDATE investigations SET status = 'failed', error = %s, finished_at = now() WHERE id = %s"
            " RETURNING incident_id, triggered_by",
            (error[:1000], investigation_id),
        ).fetchone()
        if triggered_by == "alert":
            attempts = connection.execute(
                "SELECT count(*) FROM investigations WHERE incident_id = %s AND triggered_by = 'alert'",
                (incident_id,),
            ).fetchone()[0]
            if attempts < MAX_ATTEMPTS:
                _queue(connection, incident_id)


def recover(connection: Connection) -> int:
    """Fail investigations that a stopped worker left unfinished. Only safe with a single worker."""
    rows = connection.execute(
        "SELECT id FROM investigations WHERE status = 'running' AND triggered_by = 'alert'"
    ).fetchall()
    for (investigation_id,) in rows:
        fail(connection, investigation_id, "The worker stopped before finishing")
    return len(rows)


_SUMMARY = (
    "SELECT v.*, i.alert, i.labels, i.severity, i.started_at AS alert_started, i.resolved_at,"
    " (SELECT count(*) FROM tool_calls t WHERE t.investigation_id = v.id) AS calls,"
    " (SELECT count(*) FROM alerts a WHERE a.incident_id = i.id) AS alerts"
    " FROM investigations v JOIN incidents i ON i.id = v.incident_id"
)


def recent(connection: Connection, limit: int = 15) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"{_SUMMARY} ORDER BY v.id DESC LIMIT %s", (limit,)).fetchall()


def load(connection: Connection, investigation_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"{_SUMMARY} WHERE v.id = %s", (investigation_id,)).fetchone()


def load_calls(connection: Connection, investigation_id: int) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT * FROM tool_calls WHERE investigation_id = %s ORDER BY position", (investigation_id,)
        ).fetchall()
