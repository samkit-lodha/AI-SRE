"""Saving incidents, investigations and tool calls."""

from psycopg import Connection
from psycopg.types.json import Jsonb

from sre_agent.agent import Investigation, ToolCall
from sre_agent.alerts import Alert


def open_incident(connection: Connection, alert: Alert) -> int:
    """Return the alert's open incident, creating it if there isn't one."""
    values = (
        alert.fingerprint,
        alert.name,
        Jsonb(alert.labels),
        Jsonb(alert.annotations),
        alert.started_at,
    )
    row = connection.execute(
        "INSERT INTO incidents (fingerprint, alert, labels, annotations, started_at)"
        " VALUES (%s, %s, %s, %s, %s)"
        # The update changes nothing. It makes RETURNING work for an existing row too.
        " ON CONFLICT (fingerprint) WHERE resolved_at IS NULL"
        " DO UPDATE SET fingerprint = excluded.fingerprint RETURNING id",
        values,
    ).fetchone()
    return row[0]


def start_investigation(connection: Connection, incident_id: int, model: str) -> int:
    return connection.execute(
        "INSERT INTO investigations (incident_id, model) VALUES (%s, %s) RETURNING id", (incident_id, model)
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


def fail(connection: Connection, investigation_id: int) -> None:
    connection.execute(
        "UPDATE investigations SET status = 'failed', finished_at = now() WHERE id = %s", (investigation_id,)
    )
