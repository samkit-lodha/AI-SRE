"""Saving incidents, investigations and tool calls. The database also serves as the work queue."""

from dataclasses import dataclass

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
    """Return the alert's open incident, and whether it is new."""
    with connection.transaction():
        # A later start means the alert stopped and came back, so the "resolved" message was lost.
        # Without this, the old incident would hide every future alert of the same kind.
        connection.execute(
            "UPDATE incidents SET resolved_at = now()"
            " WHERE fingerprint = %s AND resolved_at IS NULL AND started_at < %s",
            (alert.fingerprint, alert.started_at),
        )
        new = connection.execute(
            "INSERT INTO incidents (fingerprint, alert, labels, annotations, started_at)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (fingerprint) WHERE resolved_at IS NULL DO NOTHING RETURNING id",
            (alert.fingerprint, alert.name, Jsonb(alert.labels), Jsonb(alert.annotations), alert.started_at),
        ).fetchone()
        if new:
            return new[0], True
        existing = connection.execute(
            "SELECT id FROM incidents WHERE fingerprint = %s AND resolved_at IS NULL", (alert.fingerprint,)
        ).fetchone()
        return existing[0], False


def resolve_incident(connection: Connection, fingerprint: str) -> None:
    connection.execute(
        "UPDATE incidents SET resolved_at = now() WHERE fingerprint = %s AND resolved_at IS NULL",
        (fingerprint,),
    )


def receive(connection: Connection, alert: Alert) -> bool:
    """Open an incident and queue its investigation together. Returns False for a repeated alert."""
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
    """Claim the oldest queued investigation, unless the hourly limit on model spending is reached."""
    row = connection.execute(
        "UPDATE investigations SET status = 'running', started_at = now(), model = %s"
        " WHERE id = (SELECT id FROM investigations WHERE status = 'queued'"
        "             ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)"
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
    "SELECT v.*, i.alert, i.labels, i.started_at AS alert_started, i.resolved_at,"
    " (SELECT count(*) FROM tool_calls t WHERE t.investigation_id = v.id) AS calls"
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
