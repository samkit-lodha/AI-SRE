"""Saving incidents, investigations, tool calls and decisions on proposed fixes. The database also
serves as the work queue."""

from dataclasses import dataclass
from datetime import datetime

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sre_agent.agent import Investigation, ToolCall
from sre_agent.alerts import Alert

MAX_ATTEMPTS = 2
# How long a person has to decide on a proposed fix.
DECISION_MINUTES = 30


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


def thread(investigation_id: int) -> str:
    """The name LangGraph saves the investigation's state under while it waits for a decision."""
    return f"investigation-{investigation_id}"


def finish(connection: Connection, investigation_id: int, investigation: Investigation) -> None:
    """Save what the investigation found. If it proposed a fix, it now waits for a person's decision."""
    with connection.transaction():
        connection.execute(
            "UPDATE investigations SET status = %s, diagnosis = %s, input_tokens = %s, output_tokens = %s,"
            " finished_at = now() WHERE id = %s",
            (
                "awaiting_approval" if investigation.waiting else investigation.diagnosis.outcome,
                Jsonb(investigation.diagnosis.model_dump() | {"problems": investigation.problems}),
                investigation.input_tokens,
                investigation.output_tokens,
                investigation_id,
            ),
        )
        if investigation.waiting:
            connection.execute(
                "INSERT INTO approvals (investigation_id, proposal, expires_at)"
                " VALUES (%s, %s, now() + make_interval(mins => %s))",
                (investigation_id, Jsonb(investigation.proposal), DECISION_MINUTES),
            )


def decide(connection: Connection, investigation_id: int, approved: bool, by: str, reason: str = "") -> bool:
    """Record a person's decision on a proposed fix. Returns False if there is nothing to decide:
    no proposal, a decision already made, or too late."""
    decision = "approved" if approved else "rejected"
    with connection.transaction():
        # The row lock makes this and close_undecided wait for each other, so only one of them wins.
        decided = connection.execute(
            "UPDATE approvals SET decision = %s, decided_by = %s, decided_at = now(), reason = %s"
            " WHERE investigation_id = %s AND decision IS NULL AND expires_at > now()",
            (decision, by, reason or None, investigation_id),
        ).rowcount
        if decided:
            connection.execute(
                "UPDATE investigations SET status = %s WHERE id = %s", (decision, investigation_id)
            )
    return bool(decided)


def close_undecided(connection: Connection) -> int:
    """Close proposals nobody decided on in time, and those whose alerts cleared before anyone did.
    Returns how many were closed."""
    return connection.execute(
        "WITH closed AS ("
        "  UPDATE approvals a SET decided_at = now(),"
        "    decision = CASE WHEN a.expires_at <= now() THEN 'expired' ELSE 'cancelled' END,"
        "    reason = CASE WHEN a.expires_at <= now() THEN 'Nobody decided in time'"
        "                  ELSE 'The alert cleared before anyone decided' END"
        "  FROM investigations v JOIN incidents i ON i.id = v.incident_id"
        "  WHERE v.id = a.investigation_id AND a.decision IS NULL"
        "    AND (a.expires_at <= now() OR i.resolved_at IS NOT NULL)"
        "  RETURNING a.investigation_id, a.decision)"
        " UPDATE investigations v SET status = closed.decision"
        " FROM closed WHERE v.id = closed.investigation_id"
    ).rowcount


@dataclass(frozen=True)
class Decision:
    investigation_id: int
    decision: str  # approved, rejected, expired or cancelled
    by: str | None
    reason: str | None

    def as_resume_value(self) -> dict:
        return {"decision": self.decision, "by": self.by, "reason": self.reason}


def next_decision(connection: Connection) -> Decision | None:
    """The oldest decision that its investigation hasn't carried on with yet."""
    row = connection.execute(
        "SELECT investigation_id, decision, decided_by, reason FROM approvals"
        " WHERE decision IS NOT NULL AND resumed_at IS NULL ORDER BY decided_at, investigation_id LIMIT 1"
    ).fetchone()
    return Decision(*row) if row else None


def carried_on(connection: Connection, investigation_id: int, error: str | None = None) -> None:
    """Mark a decision as carried out, or record why the investigation couldn't carry on with it."""
    with connection.transaction():
        connection.execute(
            "UPDATE approvals SET resumed_at = now() WHERE investigation_id = %s", (investigation_id,)
        )
        if error:
            connection.execute(
                "UPDATE investigations SET status = 'failed', error = %s WHERE id = %s",
                (error[:1000], investigation_id),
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
    " (SELECT count(*) FROM alerts a WHERE a.incident_id = i.id) AS alerts,"
    " p.proposal, p.expires_at, p.decision, p.decided_by, p.decided_at, p.reason"
    " FROM investigations v JOIN incidents i ON i.id = v.incident_id"
    " LEFT JOIN approvals p ON p.investigation_id = v.id"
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
