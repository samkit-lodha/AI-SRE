"""Incident memory: similar past incidents, shown to the agent as hints of where to look.

An incident is remembered once its outcome has been judged:
- resolved: the fix was applied, and the verifier saw the symptom go away and stay away;
- unresolved: the fix was applied, and the symptom stayed;
- rejected: a person turned the fix down.
Nothing else is remembered. A diagnosis that nobody acted on would only be the agent's own unchecked guess,
and remembering it would let the agent repeat its mistakes with more confidence each time.

Incidents are compared by their symptom: the alert, the errors in the logs and the state of the pods. The
symptom is turned into an embedding, a list of numbers that is close for texts with a similar meaning, and
Postgres finds the closest ones with pgvector. Recent changes are left out of the symptom on purpose: a
change is a suspect, not a symptom, and an old change would make unrelated incidents look alike.

Hints are never evidence. They carry no tool result ID, so the evidence check can't accept a quote from them.

Each team's memories are its own (docs/scale.md, step 10). A memory belongs to the cluster its incident came
from, and an investigation is shown only memories from clusters run by the same team. So one team's records,
or a memory planted in them, can't steer another team's investigations, and a person can make the agent
forget only memories of the team whose cluster they decide in.
"""

import json
import re
from collections import Counter
from datetime import UTC
from typing import Protocol

from psycopg import Connection
from psycopg.rows import dict_row

from sre_agent.agent import Recollection, ToolCall
from sre_agent.alerts import Alert
from sre_agent.model import Embedding

MAX_HINTS = 3
# Below this, a past incident is too unlike this one to help. Measured on 13 earlier incidents (build log,
# step 8): those with the same fault scored 0.83 to 1.00, those with different faults at most 0.66.
MIN_SIMILARITY = 0.70
MAX_ERRORS = 3  # distinct errors from the logs, most frequent first
MAX_LINE = 200

OUTCOMES = {"resolved": "Resolved", "unresolved": "Not resolved", "rejected": "Rejected"}


class Embedder(Protocol):
    model_id: str

    def embed(self, text: str) -> Embedding: ...


def _data(call: ToolCall) -> dict | None:
    if call.is_error:
        return None
    try:
        data = json.loads(call.result)
    except json.JSONDecodeError:  # cut short by the size limit
        return None
    return data if isinstance(data, dict) else None


def _error_line(entry: str) -> str:
    """What a log entry says went wrong. For a traceback, that is its last line."""
    lines = [line.strip() for line in entry.splitlines() if line.strip()]
    line = lines[-1] if lines else ""
    line = re.sub(r"^\d{4}-\d\d-\d\d[ T][\d:.,]+Z?\s*", "", line)  # when it happened
    line = re.sub(r"\b[0-9a-f]{12,}\b", "<id>", line)  # request and object IDs differ every time
    return line[:MAX_LINE]


def _pod_names(text: str) -> str:
    """Pod names end in random letters, which say nothing about the problem."""
    return re.sub(r"\b([a-z0-9-]+?)-[a-z0-9]{6,10}-[a-z0-9]{5}\b", r"a \1 pod", text)


def symptom(alert: Alert, calls: list[ToolCall]) -> str:
    """The incident in a few lines, written the same way every time so that incidents can be compared.
    Built from the alert and the first tool results, which every investigation has."""
    summary = _pod_names(alert.annotations.get("summary", ""))
    lines = [f"{alert.name} on {alert.service}" + (f": {summary}" if summary else "")]

    errors: Counter[str] = Counter()
    states: Counter[str] = Counter()
    exits: Counter[str] = Counter()
    logs_read = pods_read = False
    for call in calls:
        if (data := _data(call)) is None:
            continue
        if call.tool == "get_logs" and call.arguments.get("level") == "errors":
            logs_read = True
            for group in data.get("groups_most_frequent_first", []):
                if line := _error_line(group.get("latest", "")):
                    # The current and the previous container's logs can show the same error.
                    errors[line] = max(errors[line], group.get("count", 1))
        elif call.tool == "get_pods":
            pods_read = True
            for pod in data.get("pods", []):
                for container in pod.get("containers", []):
                    now = container.get("now") or {}
                    state = now.get("state", "unknown")
                    states[f"{state} ({now['reason']})" if now.get("reason") else state] += 1
                    if last := container.get("last_exit"):
                        exits[f"{last.get('reason')} (exit code {last.get('exit_code')})"] += 1

    if errors:
        lines.append(
            "Errors in the logs: "
            + "; ".join(f"{line} ({count} times)" for line, count in errors.most_common(MAX_ERRORS))
        )
    elif logs_read:
        lines.append("Errors in the logs: none")
    if pods_read:
        lines.append("Containers: " + (", ".join(f"{n} {s}" for s, n in states.most_common()) or "none"))
        if exits:
            lines.append("Last exits: " + ", ".join(f"{n} {e}" for e, n in exits.most_common()))
    return "\n".join(lines)


def vector(values: list[float]) -> str:
    """An embedding as pgvector reads it."""
    return "[" + ",".join(repr(float(value)) for value in values) + "]"


# The clusters a team runs. A cluster not listed counts as a team of its own, named after it.
TEAMS_CLUSTERS = (
    "(SELECT name FROM clusters WHERE team = %(team)s"
    " UNION SELECT %(team)s WHERE NOT EXISTS (SELECT 1 FROM clusters WHERE name = %(team)s))"
)


def recall(connection: Connection, embedding: list[float], team: str, limit: int = MAX_HINTS) -> list[dict]:
    """The team's remembered incidents most like this one, most similar first. Similarity is the cosine of
    the angle between two embeddings: 1 for the same meaning, around 0 for unrelated texts."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT *, 1 - (embedding <=> %(v)s::vector) AS similarity FROM memories"
            f" WHERE forgotten_at IS NULL AND cluster IN {TEAMS_CLUSTERS}"
            " AND 1 - (embedding <=> %(v)s::vector) >= %(least)s"
            " ORDER BY embedding <=> %(v)s::vector, id DESC LIMIT %(limit)s",
            {"v": vector(embedding), "team": team, "least": MIN_SIMILARITY, "limit": limit},
        ).fetchall()


def hint(memory: dict) -> str:
    """A remembered incident, as the agent is shown it. Written by code from what was saved."""
    return (
        f"similarity {memory['similarity']:.2f}, an incident on"
        f" {memory['happened_at'].astimezone(UTC):%d %b %Y %H:%M} UTC:\n"
        f"Symptom then:\n{memory['symptom']}\n"
        f"Cause found then: {memory['root_cause']}\n"
        f"Fix: {memory['fix']}\n"
        f"Outcome: {memory['detail']}"
    )


class Memory:
    """Finds the team's past incidents most like the one being investigated."""

    def __init__(self, embedder: Embedder, connection: Connection, team: str):
        self.embedder = embedder
        self.connection = connection
        self.team = team

    def __call__(self, alert: Alert, calls: list[ToolCall]) -> Recollection:
        text = symptom(alert, calls)
        embedding = self.embedder.embed(text)
        hints = [
            {"memory": m["id"], "similarity": round(m["similarity"], 3), "text": hint(m)}
            for m in recall(self.connection, embedding.vector, self.team)
        ]
        return Recollection(text, embedding.vector, embedding.tokens, hints)


def remember(connection: Connection, investigation_id: int, outcome: str, detail: str) -> bool:
    """Remember an incident now that its outcome is known. Returns False if it can't be, because its
    investigation has no symptom saved, for example when the embedding model couldn't be reached."""
    return bool(
        connection.execute(
            "INSERT INTO memories (investigation_id, cluster, alert, service, symptom, root_cause, fix,"
            " outcome, detail, embedding, happened_at)"
            " SELECT v.id, i.cluster, i.alert, p.proposal ->> 'service', v.symptom,"
            "   v.diagnosis ->> 'root_cause', p.proposal ->> 'change', %s, %s, v.embedding, i.started_at"
            " FROM investigations v JOIN incidents i ON i.id = v.incident_id"
            " JOIN approvals p ON p.investigation_id = v.id"
            " WHERE v.id = %s AND v.embedding IS NOT NULL"
            " ON CONFLICT (investigation_id) DO NOTHING",
            (outcome, detail, investigation_id),
        ).rowcount
    )


def forget(connection: Connection, by: str, memory_id: int | None, team: str) -> int:
    """Stop showing one of the team's memories, or all of them if none is named. They are kept for the
    record. Returns how many were forgotten."""
    return connection.execute(
        "UPDATE memories SET forgotten_by = %(by)s, forgotten_at = now()"
        f" WHERE forgotten_at IS NULL AND cluster IN {TEAMS_CLUSTERS}"
        " AND (%(id)s::bigint IS NULL OR id = %(id)s)",
        {"by": by, "id": memory_id, "team": team},
    ).rowcount


def memories(connection: Connection, limit: int = 20) -> list[dict]:
    """Remembered incidents, newest first, with how often each has been shown since."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT m.id, m.investigation_id, m.cluster, m.alert, m.service, m.root_cause, m.fix, m.outcome,"
            " m.detail,"
            " m.happened_at, m.remembered_at, m.forgotten_by, m.forgotten_at,"
            " (SELECT count(*) FROM investigations v"
            "  WHERE v.recalled @> jsonb_build_array(jsonb_build_object('memory', m.id))) AS shown"
            " FROM memories m ORDER BY m.id DESC LIMIT %s",
            (limit,),
        ).fetchall()


def load(connection: Connection, memory_ids: list[int]) -> dict[int, dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            "SELECT id, investigation_id, alert, outcome, root_cause, forgotten_at FROM memories"
            " WHERE id = ANY(%s)",
            (memory_ids,),
        ).fetchall()
    return {row["id"]: row for row in rows}
