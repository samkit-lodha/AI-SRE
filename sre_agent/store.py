"""Saving incidents, investigations, tool calls and decisions on proposed fixes. The database also
serves as the work queue."""

from dataclasses import dataclass
from datetime import datetime

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sre_agent import fixes, memory
from sre_agent.agent import Investigation, ToolCall
from sre_agent.alerts import FIRST_CLUSTER, Alert

MAX_ATTEMPTS = 2
# An investigation that Bedrock turns away for being over the account's limit is queued again without
# using up an attempt, this many times for one incident. After that it counts as a failure, so work
# can't circle forever if the limit is never lifted.
MAX_THROTTLED = 10
# How long a person has to decide on a proposed fix.
DECISION_MINUTES = 30
# Alerts that one cause sets off arrive within minutes of each other, at the pace of their rules. A new
# kind of alert this long after an incident's latest investigation began is taken as news, and investigated
# again if nothing else is under way for the incident (`follow_up`). Earlier, it is part of the same event.
SAME_EVENT_MINUTES = 10
# Work on an incident that a new alert mustn't duplicate: an investigation waiting or running, a proposal
# waiting for a decision, an approved fix the fixer hasn't applied yet, or an applied fix being verified.
UNDER_WAY = ("queued", "running", "awaiting_approval", "approved", "fix_applied")
# The alerts an investigation is given, at most. A broken service rarely has more than four kinds.
MAX_ALERTS_READ = 10

# Postgres advisory locks, in the two-number form. The first number is this project's own, so they never
# meet the migration lock in db.py, which uses the one-number form, or anyone else's.
#   (INVESTIGATIONS, id): held by the connection of the worker running investigation `id`.
#   (INVESTIGATIONS, 0): held for a moment while a worker takes work, so the hourly limit holds.
# Investigation ids start at 1, so they never take the second.
INVESTIGATIONS = "hashtext('sre_agent.investigations')"


@dataclass(frozen=True)
class Job:
    investigation_id: int
    alert: Alert  # the incident's first alert still firing
    others: tuple[Alert, ...] = ()  # the incident's other alerts firing when the investigation started
    team: str | None = None  # the team that runs the alert's cluster, whose memories may be shown

    @property
    def cluster(self) -> str:
        return self.alert.cluster


def open_incident(connection: Connection, alert: Alert, by_service: bool = True) -> tuple[int, bool]:
    """Add the alert to the open incident for its service in its cluster, or for its kind of alert on its
    service if `by_service` is off, or open one. Returns the incident and whether it is new. A repeated
    alert changes nothing. A critical alert makes its incident critical, so it is investigated before
    warnings. The same service broken in two clusters is two incidents."""
    key, cluster = alert.incident_key(by_service), alert.cluster
    with connection.transaction():
        # A later start means the alert stopped and came back, so the "resolved" message was lost.
        # Without this, the old incident would hide every future alert of the same kind.
        connection.execute(
            "UPDATE alerts SET resolved_at = now()"
            " WHERE cluster = %s AND fingerprint = %s AND resolved_at IS NULL AND started_at < %s",
            (cluster, alert.fingerprint, alert.started_at),
        )
        _close_finished_incidents(connection)
        if repeated := connection.execute(
            "SELECT incident_id FROM alerts WHERE cluster = %s AND fingerprint = %s AND resolved_at IS NULL",
            (cluster, alert.fingerprint),
        ).fetchone():
            return repeated[0], False

        new = connection.execute(
            "INSERT INTO incidents (cluster, key, fingerprint, alert, severity, labels, annotations,"
            " started_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (cluster, key) WHERE resolved_at IS NULL DO NOTHING RETURNING id",
            (
                cluster,
                key,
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
                "SELECT id FROM incidents WHERE cluster = %s AND key = %s AND resolved_at IS NULL",
                (cluster, key),
            ).fetchone()[0]
        )
        connection.execute(
            "INSERT INTO alerts (cluster, incident_id, fingerprint, labels, annotations, started_at)"
            " VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (cluster, fingerprint) WHERE resolved_at IS NULL DO NOTHING",
            (
                cluster,
                incident_id,
                alert.fingerprint,
                Jsonb(alert.labels),
                Jsonb(alert.annotations),
                alert.started_at,
            ),
        )
        if new is None and alert.severity == "critical":
            connection.execute(
                "UPDATE incidents SET severity = 'critical' WHERE id = %s AND severity <> 'critical'",
                (incident_id,),
            )
        return incident_id, new is not None


def _close_finished_incidents(connection: Connection) -> None:
    """An incident is over when every alert in it has cleared."""
    connection.execute(
        "UPDATE incidents i SET resolved_at = now() WHERE resolved_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM alerts a WHERE a.incident_id = i.id AND a.resolved_at IS NULL)"
    )


def resolve_alert(connection: Connection, fingerprint: str, cluster: str = FIRST_CLUSTER) -> None:
    with connection.transaction():
        connection.execute(
            "UPDATE alerts SET resolved_at = now()"
            " WHERE cluster = %s AND fingerprint = %s AND resolved_at IS NULL",
            (cluster, fingerprint),
        )
        _close_finished_incidents(connection)


def sync(
    connection: Connection,
    namespace: str,
    firing: set[str],
    checked_at: datetime,
    cluster: str = FIRST_CLUSTER,
) -> int:
    """Clear the namespace's open alerts in the cluster that its Alertmanager no longer reports, given the
    fingerprints it reported at checked_at. This catches "resolved" messages that were lost. Returns how
    many cleared."""
    with connection.transaction():
        cleared = connection.execute(
            "UPDATE alerts SET resolved_at = now()"
            " WHERE resolved_at IS NULL AND cluster = %s AND labels ->> 'namespace' = %s"
            " AND NOT (fingerprint = ANY(%s))"
            # An alert received after the check may simply be newer than Alertmanager's answer.
            " AND received_at < %s",
            (cluster, namespace, list(firing), checked_at),
        ).rowcount
        _close_finished_incidents(connection)
    return cleared


def receive(connection: Connection, alert: Alert, by_service: bool = True) -> bool:
    """Add the alert to an incident, and queue an investigation if the incident is new, or if the alert is
    news to an incident whose work is over (`follow_up`). Returns True if an investigation was queued:
    False if the alert was repeated, or joined an incident whose investigation already covers it."""
    with connection.transaction():
        incident_id, is_new = open_incident(connection, alert, by_service)
        if is_new:
            _queue(connection, incident_id)
            return True
        return bool(follow_up(connection, incident_id))


def follow_up(connection: Connection, incident_id: int | None = None) -> int:
    """Investigate an open incident again when a kind of alert it hadn't had before arrived at least
    SAME_EVENT_MINUTES after its latest investigation began, and nothing is under way for it. The new
    investigation reads every alert still firing. Checks one incident, or with no `incident_id`, every open
    one: the agent's housekeeping does that each minute, for news that came while work was under way.
    Returns how many were queued.

    The incidents are locked first, so two alerts arriving at once, or the housekeeping and an alert,
    can't both queue one. The lock allows alerts to be added to the incident meanwhile. The housekeeping
    skips an incident that an alert has locked, as that alert's own check covers it; so it never waits
    for the webhook, and the two can't deadlock."""
    every = incident_id is None
    with connection.transaction():
        candidates = [
            i
            for (i,) in connection.execute(
                "SELECT id FROM incidents WHERE resolved_at IS NULL"
                " AND (%(id)s::bigint IS NULL OR id = %(id)s) ORDER BY id FOR NO KEY UPDATE"
                + (" SKIP LOCKED" if every else ""),
                {"id": incident_id},
            )
        ]
        if not candidates:
            return 0
        return connection.execute(
            "INSERT INTO investigations (incident_id, model, triggered_by)"
            " SELECT i.id, '', 'alert' FROM incidents i"
            " JOIN LATERAL (SELECT coalesce(started_at, created_at) AS began FROM investigations"
            "   WHERE incident_id = i.id ORDER BY id DESC LIMIT 1) latest ON true"
            " WHERE i.id = ANY(%(ids)s)"
            "   AND NOT EXISTS (SELECT 1 FROM investigations v"
            "     WHERE v.incident_id = i.id AND v.status = ANY(%(under_way)s))"
            "   AND EXISTS (SELECT 1 FROM alerts a WHERE a.incident_id = i.id AND a.resolved_at IS NULL"
            "     AND a.received_at >= latest.began + make_interval(mins => %(minutes)s)"
            "     AND NOT EXISTS (SELECT 1 FROM alerts b WHERE b.incident_id = i.id AND b.id < a.id"
            "       AND b.labels ->> 'alertname' = a.labels ->> 'alertname'))",
            {"ids": candidates, "under_way": list(UNDER_WAY), "minutes": SAME_EVENT_MINUTES},
        ).rowcount


def _queue(connection: Connection, incident_id: int) -> None:
    connection.execute(
        "INSERT INTO investigations (incident_id, model, triggered_by) VALUES (%s, '', 'alert')",
        (incident_id,),
    )


# The next piece of work (docs/scale.md, step 10). Critical incidents first. Among equally urgent ones,
# the team with the fewest investigations running goes next, so one team's storm can't hold up another
# team's alert; then the oldest. Nothing is taken once the overall cap is reached, nor for a cluster that
# has reached its own cap. A cluster not listed has only the overall cap, and counts as a team of its own.
NEXT_JOB = """
WITH running AS (
    SELECT coalesce(c.team, i.cluster) AS team, count(*) AS investigations
    FROM investigations v JOIN incidents i ON i.id = v.incident_id LEFT JOIN clusters c ON c.name = i.cluster
    WHERE v.status = 'running' GROUP BY 1
), started AS (
    SELECT i.cluster, count(*) AS investigations
    FROM investigations v JOIN incidents i ON i.id = v.incident_id
    WHERE v.triggered_by = 'alert' AND v.started_at > now() - interval '1 hour' GROUP BY 1
)
SELECT v.id, v.incident_id, i.cluster, coalesce(c.team, i.cluster)
FROM investigations v JOIN incidents i ON i.id = v.incident_id
LEFT JOIN clusters c ON c.name = i.cluster
LEFT JOIN running r ON r.team = coalesce(c.team, i.cluster)
LEFT JOIN started s ON s.cluster = i.cluster
WHERE v.status = 'queued'
  AND (SELECT count(*) FROM investigations
       WHERE triggered_by = 'alert' AND started_at > now() - interval '1 hour') < %(overall)s
  AND (c.max_per_hour IS NULL OR coalesce(s.investigations, 0) < c.max_per_hour)
ORDER BY i.severity = 'critical' DESC, coalesce(r.investigations, 0), v.id
LIMIT 1 FOR UPDATE OF v SKIP LOCKED
"""


def take_job(connection: Connection, model: str, max_per_hour: int, worker: str | None = None) -> Job | None:
    """Claim the next queued investigation (NEXT_JOB): critical incidents first, then by turns between
    teams, unless the hourly limit on model spending is reached, overall or for the alert's cluster. Work
    whose alerts have already cleared is skipped, not investigated. The job carries every alert of the
    incident firing now, up to MAX_ALERTS_READ, and the investigation records which they were.

    Many workers may call this at once. They take turns under a short lock, so two of them can't both
    take the last place under the hourly limit. The connection then holds the investigation's own lock
    until `release`, or until the connection ends: that is how `recover` tells work still running from
    work whose worker is gone. Call `release` once the investigation is finished or failed."""
    connection.execute(
        "UPDATE investigations SET status = 'skipped', finished_at = now(),"
        " error = 'The alert cleared before the investigation started'"
        " WHERE status = 'queued'"
        " AND incident_id IN (SELECT id FROM incidents WHERE resolved_at IS NOT NULL)"
    )
    locked = None
    try:
        with connection.transaction():
            connection.execute(f"SELECT pg_advisory_xact_lock({INVESTIGATIONS}, 0)")
            # A statement of its own, so the counts see every claim committed while this one waited.
            row = connection.execute(NEXT_JOB, {"overall": max_per_hour}).fetchone()
            if row is None:
                return None
            investigation_id, incident_id, cluster, team = row
            # Taken before the investigation shows as running, so `recover` can never find it running
            # and unlocked.
            connection.execute(f"SELECT pg_advisory_lock({INVESTIGATIONS}, %s)", (investigation_id,))
            locked = investigation_id
            # Every alert of the incident firing now, oldest first. Alerts that join later are checked by
            # the verifier, and may bring a new investigation once this one's work is over (`follow_up`).
            firing = connection.execute(
                "SELECT id, fingerprint, labels, annotations, started_at FROM alerts"
                " WHERE incident_id = %s AND resolved_at IS NULL ORDER BY id LIMIT %s",
                (incident_id, MAX_ALERTS_READ),
            ).fetchall()
            connection.execute(
                "UPDATE investigations SET status = 'running', started_at = now(), model = %s, worker = %s,"
                " alerts_read = %s WHERE id = %s",
                (model, worker, [row[0] for row in firing], investigation_id),
            )
            alerts = [Alert(*row[1:], cluster=cluster) for row in firing] or [
                # The last alert cleared just now. The incident's first alert still says what it was about.
                Alert(
                    *connection.execute(
                        "SELECT fingerprint, labels, annotations, started_at FROM incidents WHERE id = %s",
                        (incident_id,),
                    ).fetchone(),
                    cluster=cluster,
                )
            ]
    except Exception:
        # A lock taken in a transaction outlasts it, even if it rolls back.
        if locked is not None and not connection.broken:
            release(connection, locked)
        raise
    return Job(investigation_id, alerts[0], tuple(alerts[1:]), team)


def release(connection: Connection, investigation_id: int) -> None:
    """Let go of the investigation's lock, once it is finished or failed."""
    connection.execute(f"SELECT pg_advisory_unlock({INVESTIGATIONS}, %s)", (investigation_id,))


def claim_unsent(connection: Connection, limit: int) -> list[int]:
    """Mark up to `limit` queued investigations that have had no message as sent, oldest first, and
    return them. One statement, so two relays running at once never claim the same one, and on an
    autocommit connection the rows are unlocked again before any message about them goes out."""
    rows = connection.execute(
        "UPDATE investigations SET sent_at = now() WHERE id IN"
        " (SELECT id FROM investigations WHERE status = 'queued' AND sent_at IS NULL"
        "  ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED)"
        " RETURNING id",
        (limit,),
    ).fetchall()
    return sorted(investigation_id for (investigation_id,) in rows)


def unclaim(connection: Connection, investigation_ids: list[int]) -> None:
    """Take the mark off investigations whose message didn't go out, so they are sent on the next try."""
    connection.execute("UPDATE investigations SET sent_at = NULL WHERE id = ANY(%s)", (investigation_ids,))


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
    recollection = investigation.recollection
    with connection.transaction():
        connection.execute(
            "UPDATE investigations SET status = %s, diagnosis = %s, input_tokens = %s, output_tokens = %s,"
            " symptom = %s, embedding = %s::vector, embedding_tokens = %s, recalled = %s,"
            " finished_at = now() WHERE id = %s",
            (
                "awaiting_approval" if investigation.waiting else investigation.diagnosis.outcome,
                Jsonb(investigation.diagnosis.model_dump() | {"problems": investigation.problems}),
                investigation.input_tokens,
                investigation.output_tokens,
                recollection and recollection.symptom,
                recollection and memory.vector(recollection.embedding),
                recollection.tokens if recollection else 0,
                Jsonb(
                    [{"memory": h["memory"], "similarity": h["similarity"]} for h in recollection.hints]
                    if recollection
                    else []
                ),
                investigation_id,
            ),
        )
        if investigation.waiting:
            connection.execute(
                "INSERT INTO approvals (investigation_id, proposal, expires_at)"
                " VALUES (%s, %s, now() + make_interval(mins => %s))",
                (investigation_id, Jsonb(investigation.proposal), DECISION_MINUTES),
            )


class NotDecided(Exception):
    """Why a decision on a proposed fix could not be recorded."""


def refusal(connection: Connection, investigation_id: int, approved: bool, lock: bool = False) -> str | None:
    """Why a decision can't be recorded now, or None if it can: there is no proposal, it has already
    been decided, the time ran out, or, for an approval, fixes are paused. A rejection is allowed
    even during a pause, because it changes nothing."""
    row = connection.execute(
        "SELECT a.decision, a.decided_by, a.expires_at <= now(), i.cluster FROM approvals a"
        " JOIN investigations v ON v.id = a.investigation_id JOIN incidents i ON i.id = v.incident_id"
        " WHERE a.investigation_id = %s" + (" FOR UPDATE OF a" if lock else ""),
        (investigation_id,),
    ).fetchone()
    if row is None:
        return f"Investigation {investigation_id} has no proposed fix."
    decided, decided_by, late, cluster = row
    if decided:
        return f"Investigation {investigation_id} was already {decided}" + (
            f" by {decided_by}." if decided_by else "."
        )
    if late:
        return f"The {DECISION_MINUTES} minutes to decide on investigation {investigation_id} ran out."
    if approved and (pause := current_pause(connection, cluster)):
        return (
            f"Fixes are paused by {pause.by} since {pause.at.astimezone():%H:%M}: {pause.reason}."
            " Nothing can be approved until someone runs `sre unpause`."
        )
    return None


def decide(connection: Connection, investigation_id: int, approved: bool, by: str, reason: str = "") -> None:
    """Record a person's decision on a proposed fix, with their name and the time. Raises NotDecided
    with the reason if it can't be recorded."""
    decision = "approved" if approved else "rejected"
    with connection.transaction():
        # The row lock makes this and close_undecided wait for each other, so only one of them wins.
        if problem := refusal(connection, investigation_id, approved, lock=True):
            raise NotDecided(problem)
        connection.execute(
            "UPDATE approvals SET decision = %s, decided_by = %s, decided_at = now(), reason = %s"
            " WHERE investigation_id = %s",
            (decision, by, reason or None, investigation_id),
        )
        connection.execute(
            "UPDATE investigations SET status = %s WHERE id = %s", (decision, investigation_id)
        )
        if not approved:
            # The person's name stays in the approval. The memory is shown to the model, so it says only why.
            memory.remember(
                connection,
                investigation_id,
                "rejected",
                f"Rejected by a person: {reason}" if reason else "Rejected by a person, who gave no reason.",
            )


def pending(connection: Connection, cluster: str | None = None) -> list[dict]:
    """Proposed fixes still waiting for a decision, oldest first: in one cluster, or in all of them."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT v.id, i.alert, i.cluster, i.labels, v.diagnosis ->> 'root_cause' AS root_cause,"
            " p.proposal, p.requested_at, p.expires_at, p.expires_at - now() AS time_left"
            " FROM approvals p JOIN investigations v ON v.id = p.investigation_id"
            " JOIN incidents i ON i.id = v.incident_id"
            " WHERE p.decision IS NULL AND p.expires_at > now()"
            " AND (%(cluster)s::text IS NULL OR i.cluster = %(cluster)s) ORDER BY p.requested_at, v.id",
            {"cluster": cluster},
        ).fetchall()


def to_post(connection: Connection, cluster: str) -> list[dict]:
    """The cluster's fixes to post as Proposal objects: those waiting for a decision, and those approved
    whose result the cluster's fixer hasn't recorded yet, however long ago. The fixer refuses a fix whose
    time ran out, so each one ends with a result."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT v.id, i.alert, i.cluster, i.labels, v.diagnosis ->> 'root_cause' AS root_cause,"
            " p.proposal, p.requested_at, p.expires_at, p.decision, p.decided_by, p.decided_at"
            " FROM approvals p JOIN investigations v ON v.id = p.investigation_id"
            " JOIN incidents i ON i.id = v.incident_id"
            " WHERE i.cluster = %s AND ((p.decision IS NULL AND p.expires_at > now())"
            "   OR (p.decision = 'approved'"
            "       AND NOT EXISTS (SELECT 1 FROM fixes f WHERE f.investigation_id = p.investigation_id)))"
            " ORDER BY p.requested_at, v.id",
            (cluster,),
        ).fetchall()


def cluster_of(connection: Connection, investigation_id: int) -> str | None:
    """The cluster an investigation's alert came from, or None if there is no such investigation."""
    row = connection.execute(
        "SELECT i.cluster FROM investigations v JOIN incidents i ON i.id = v.incident_id WHERE v.id = %s",
        (investigation_id,),
    ).fetchone()
    return row[0] if row else None


@dataclass(frozen=True)
class Pause:
    by: str
    at: datetime
    reason: str


def current_pause(connection: Connection, cluster: str = FIRST_CLUSTER) -> Pause | None:
    """The pause on the cluster's fixes, if there is one. Each cluster is paused on its own."""
    row = connection.execute(
        "SELECT paused_by, paused_at, reason FROM pauses WHERE cluster = %s AND unpaused_at IS NULL",
        (cluster,),
    ).fetchone()
    return Pause(*row) if row else None


def pause(connection: Connection, by: str, reason: str, cluster: str = FIRST_CLUSTER) -> bool:
    """Stop all of the cluster's fixes. Returns False if they were already paused."""
    return bool(
        connection.execute(
            "INSERT INTO pauses (cluster, paused_by, reason) VALUES (%s, %s, %s)"
            " ON CONFLICT (cluster) WHERE unpaused_at IS NULL DO NOTHING",
            (cluster, by, reason),
        ).rowcount
    )


def unpause(connection: Connection, by: str, cluster: str = FIRST_CLUSTER) -> bool:
    """Allow the cluster's fixes again. Returns False if they weren't paused."""
    return bool(
        connection.execute(
            "UPDATE pauses SET unpaused_by = %s, unpaused_at = now()"
            " WHERE cluster = %s AND unpaused_at IS NULL",
            (by, cluster),
        ).rowcount
    )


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
    """The oldest decision that its investigation hasn't carried on with yet, and that no other worker
    is carrying out. Call it in a transaction, and mark the decision `carried_on` in the same one: the
    row stays locked until then, so each decision is carried out once."""
    row = connection.execute(
        "SELECT investigation_id, decision, decided_by, reason FROM approvals"
        " WHERE decision IS NOT NULL AND resumed_at IS NULL ORDER BY decided_at, investigation_id LIMIT 1"
        " FOR UPDATE SKIP LOCKED"
    ).fetchone()
    return Decision(*row) if row else None


def carried_on(connection: Connection, investigation_id: int, error: str | None = None) -> None:
    """Mark a decision as carried out, or record why the investigation couldn't carry on with it."""
    with connection.transaction():
        connection.execute(
            "UPDATE approvals SET resumed_at = now() WHERE investigation_id = %s", (investigation_id,)
        )
        if error:
            # What the fixer did with an approved fix matters more, so its status is kept.
            connection.execute(
                "UPDATE investigations SET error = %s,"
                " status = CASE WHEN status IN ('fix_applied', 'fix_refused', 'fix_failed') THEN status"
                " ELSE 'failed' END WHERE id = %s",
                (error[:1000], investigation_id),
            )


def record_requests(connection: Connection, investigation_id: int, requests: int, throttled: int) -> None:
    """How many requests the investigation sent to the language model, and how many were turned away
    for being over the account's limit."""
    connection.execute(
        "UPDATE investigations SET model_requests = %s, throttled_requests = %s WHERE id = %s",
        (requests, throttled, investigation_id),
    )


def fail(connection: Connection, investigation_id: int, error: str, throttled: bool = False) -> bool:
    """Record that a running investigation failed. One started by an alert is queued again until it runs
    out of attempts. One that failed only because Bedrock was over the account's limit (`throttled`) is
    queued again without using up an attempt, up to MAX_THROTTLED times for the incident.

    Returns False, and changes nothing, if the investigation wasn't running: another worker's `recover`
    got there first, or the investigation finished after all."""
    with connection.transaction():
        row = connection.execute(
            "SELECT incident_id, triggered_by FROM investigations WHERE id = %s AND status = 'running'"
            " FOR UPDATE",
            (investigation_id,),
        ).fetchone()
        if row is None:
            return False
        incident_id, triggered_by = row
        throttles, attempts = connection.execute(
            "SELECT count(*) FILTER (WHERE status = 'throttled'),"
            " count(*) FILTER (WHERE status <> 'throttled')"
            " FROM investigations WHERE incident_id = %s AND triggered_by = 'alert'",
            (incident_id,),
        ).fetchone()
        status = "throttled" if throttled and throttles < MAX_THROTTLED else "failed"
        connection.execute(
            "UPDATE investigations SET status = %s, error = %s, finished_at = now() WHERE id = %s",
            (status, error[:1000], investigation_id),
        )
        # `attempts` counts this one, which was still running.
        if triggered_by == "alert" and (status == "throttled" or attempts < MAX_ATTEMPTS):
            _queue(connection, incident_id)
    return True


def recover(connection: Connection) -> int:
    """Fail investigations whose worker stopped before finishing them, and queue them again if they have
    attempts left. Returns how many.

    Safe while any number of workers run. The agent's housekeeping runs it every minute. A worker's
    connection holds the lock of the investigation it runs, and Postgres lets go of it when the connection
    ends, however the worker stopped. So an investigation whose lock can be taken has no worker. Call this
    on a connection that runs no investigation, as the housekeeping's own does: a connection can always
    take a lock it already holds."""
    recovered = 0
    rows = connection.execute(
        "SELECT id FROM investigations WHERE status = 'running' AND triggered_by = 'alert' ORDER BY id"
    ).fetchall()
    for (investigation_id,) in rows:
        if not connection.execute(
            f"SELECT pg_try_advisory_lock({INVESTIGATIONS}, %s)", (investigation_id,)
        ).fetchone()[0]:
            continue  # its worker is still at it
        try:
            recovered += fail(connection, investigation_id, "The worker stopped before finishing")
        finally:
            release(connection, investigation_id)
    return recovered


_SUMMARY = (
    "SELECT v.*, i.alert, i.cluster, i.labels, i.severity, i.started_at AS alert_started, i.resolved_at,"
    " (SELECT count(*) FROM tool_calls t WHERE t.investigation_id = v.id) AS calls,"
    " (SELECT count(*) FROM alerts a WHERE a.incident_id = i.id) AS alerts,"
    " ARRAY(SELECT DISTINCT a.labels ->> 'alertname' FROM alerts a WHERE a.incident_id = i.id)"
    " AS alert_names,"
    " p.proposal, p.expires_at, p.expires_at - now() AS time_left,"
    " p.decision, p.decided_by, p.decided_at, p.reason,"
    " f.status AS fix_status, f.reason AS fix_reason, f.fixer, f.finished_at AS fixed_at,"
    " f.after AS fix_after,"
    " w.status AS verification, w.verdict, w.undo, w.deadline AS watch_until, w.checks"
    " FROM investigations v JOIN incidents i ON i.id = v.incident_id"
    " LEFT JOIN approvals p ON p.investigation_id = v.id"
    " LEFT JOIN fixes f ON f.investigation_id = v.id"
    " LEFT JOIN verifications w ON w.investigation_id = v.id"
)


def recent(connection: Connection, limit: int = 15) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"{_SUMMARY} ORDER BY v.id DESC LIMIT %s", (limit,)).fetchall()


def load(connection: Connection, investigation_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"{_SUMMARY} WHERE v.id = %s", (investigation_id,)).fetchone()


def handed_over(connection: Connection) -> list[dict]:
    """Applied fixes that didn't resolve the problem, while its alert still fires, in every cluster. A person
    must take over, in the fix's own cluster."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT w.investigation_id AS id, i.cluster, i.alert, p.proposal ->> 'change' AS change,"
            " w.verdict, w.undo"
            " FROM verifications w JOIN approvals p USING (investigation_id)"
            " JOIN investigations v ON v.id = w.investigation_id JOIN incidents i ON i.id = v.incident_id"
            " WHERE w.status = 'unresolved' AND i.resolved_at IS NULL ORDER BY w.finished_at"
        ).fetchall()


def applied_fixes(connection: Connection, cluster: str, service: str) -> list[fixes.Applied]:
    """Every fix the fixer applied to a service in a cluster, with what the service was before it: for the
    check that a rollback doesn't undo one (fixes.moved_away)."""
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            "SELECT f.investigation_id, f.action, f.before, f.finished_at FROM fixes f"
            " JOIN investigations v ON v.id = f.investigation_id JOIN incidents i ON i.id = v.incident_id"
            " WHERE i.cluster = %s AND f.service = %s AND f.status = 'applied' AND f.before IS NOT NULL"
            " ORDER BY f.finished_at",
            (cluster, service),
        ).fetchall()
    return [
        fixes.Applied(row["investigation_id"], row["action"], row["before"], row["finished_at"])
        for row in rows
    ]


def changes(connection: Connection, limit: int = 15) -> list[dict]:
    """The fixer's audit record, newest first: every approved fix, and what became of it."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT f.*, p.proposal ->> 'change' AS change, p.decided_by, p.decided_at,"
            " w.status AS verification, w.verdict"
            " FROM fixes f JOIN approvals p USING (investigation_id)"
            " LEFT JOIN verifications w USING (investigation_id)"
            " ORDER BY f.started_at DESC LIMIT %s",
            (limit,),
        ).fetchall()


def load_calls(connection: Connection, investigation_id: int) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT * FROM tool_calls WHERE investigation_id = %s ORDER BY position", (investigation_id,)
        ).fetchall()
