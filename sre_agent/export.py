"""One investigation's whole record, for an audit or a replay: the alerts, what the agent read, which past
incidents it was shown, what it concluded and how code checked it, the fix it proposed, what a person decided,
what the fixer did, every check the verifier made, and what was remembered. `sre export` writes it as
JSON, then bundles the folder's records for the replay site.

It is read from the database only: nothing is run again and no model is called. People's names are replaced by
"a person" and the AWS account's number by <account> (sre_agent.privacy), so the file can be shared.
"""

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from psycopg import Connection
from psycopg.rows import dict_row

from sre_agent import memory, privacy
from sre_agent.agent import FIRST_CALLS, first_calls
from sre_agent.alerts import Alert, service_from
from sre_agent.settings import Settings

FORMAT = 1


def _rows(connection: Connection, sql: str, *args) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(sql, args).fetchall()


def _row(connection: Connection, sql: str, *args) -> dict | None:
    rows = _rows(connection, sql, *args)
    return rows[0] if rows else None


def _times(value):
    """Every time as ISO 8601, which every browser reads; everything else as it is."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _times(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_times(item) for item in value]
    return value


def _code_calls(alerts: list[Alert], calls: list[dict]) -> int:
    """How many calls code made before the model chose any: the first ones, if they are exactly the calls
    agent.first_calls makes for these alerts, in any order, or exactly FIRST_CALLS, which code made before
    each kind of alert had first calls of its own. Otherwise none, as for the first investigations, made
    before code made any: every call is then shown as the model's."""
    if not alerts:
        return 0

    def key(pair: tuple[str, dict]) -> str:
        return json.dumps(pair, sort_keys=True)

    service = {"service": alerts[0].service}
    for first in (first_calls(alerts[0], alerts[1:]), FIRST_CALLS):
        made = Counter(key((call["tool"], call["arguments"])) for call in calls[: len(first)])
        if made == Counter(key((name, service | extra)) for name, extra in first):
            return len(first)
    return 0


def _decision(approval: dict | None, decision: dict | None) -> dict | None:
    if approval is None or approval["decision"] is None:
        return None
    name = approval["decided_by"]
    message = (decision or {}).get("message")
    if message and name:
        message = message.replace(f" by {name}.", f" by {privacy.who(name)}.")
    return {
        "action": approval["decision"],
        "by": privacy.who(name),
        "by_what": privacy.what(name),
        "at": approval["decided_at"],
        "reason": approval["reason"],
        "made_in_cluster_at": (decision or {}).get("made_at"),
        "answer": message,
        "resumed_at": approval["resumed_at"],
    }


def investigation(connection: Connection, investigation_id: int, settings: Settings) -> dict | None:
    """The whole record of one investigation, or None if there is no such investigation."""
    work = _row(
        connection,
        "SELECT v.*, i.key, i.alert, i.severity, i.cluster, i.started_at AS incident_started,"
        " i.received_at AS incident_received, i.resolved_at AS incident_resolved,"
        " i.fingerprint AS incident_fingerprint, i.labels AS incident_labels,"
        " i.annotations AS incident_annotations"
        " FROM investigations v JOIN incidents i ON i.id = v.incident_id WHERE v.id = %s",
        investigation_id,
    )
    if work is None:
        return None
    alert_rows = _rows(
        connection, "SELECT * FROM alerts WHERE incident_id = %s ORDER BY id", work["incident_id"]
    )
    # Which alerts an investigation read is recorded since 18 December (migration 013). Before then it was
    # given the alert that opened the incident, as the incident itself kept it.
    read = work["alerts_read"]
    alerts = (
        [
            Alert(row["fingerprint"], row["labels"], row["annotations"], row["started_at"], row["cluster"])
            for row in alert_rows
            if row["id"] in read
        ]
        if read is not None
        else [
            Alert(
                work["incident_fingerprint"],
                work["incident_labels"],
                work["incident_annotations"],
                work["incident_started"],
                work["cluster"],
            )
        ]
    )
    calls = _rows(
        connection, "SELECT * FROM tool_calls WHERE investigation_id = %s ORDER BY position", investigation_id
    )
    by_code = _code_calls(alerts, calls)
    # The incident's key also names the kind of alert when incidents are kept per kind (store.open_incident).
    first = alert_rows[0]["labels"] if alert_rows else {}
    recalled = work["recalled"] or []
    shown = {
        row["id"]: row
        for row in _rows(
            connection, "SELECT * FROM memories WHERE id = ANY(%s)", [item["memory"] for item in recalled]
        )
    }
    approval = _row(connection, "SELECT * FROM approvals WHERE investigation_id = %s", investigation_id)
    decision = _row(
        connection,
        "SELECT * FROM decisions WHERE investigation_id = %s AND outcome = 'recorded'"
        " AND action IN ('approve', 'reject') ORDER BY made_at LIMIT 1",
        investigation_id,
    )
    fix = _row(connection, "SELECT * FROM fixes WHERE investigation_id = %s", investigation_id)
    verification = _row(
        connection, "SELECT * FROM verifications WHERE investigation_id = %s", investigation_id
    )
    remembered = _row(
        connection,
        "SELECT id, symptom, root_cause, fix, outcome, detail, remembered_at FROM memories"
        " WHERE investigation_id = %s",
        investigation_id,
    )
    record = {
        "format": FORMAT,
        "investigation": work["id"],
        "cluster": work["cluster"],
        "namespace": first.get("namespace"),
        "service": service_from(first) if first else work["key"],
        "status": work["status"],
        "incident": {
            "alert": work["alert"],
            "severity": work["severity"],
            "started_at": work["incident_started"],
            "received_at": work["incident_received"],
            "resolved_at": work["incident_resolved"],
            "alerts": [
                {
                    "name": row["labels"].get("alertname"),
                    "labels": row["labels"],
                    "summary": row["annotations"].get("summary", ""),
                    "started_at": row["started_at"],
                    "received_at": row["received_at"],
                    "resolved_at": row["resolved_at"],
                    "read_by_this_investigation": row["id"] in read if read is not None else None,
                }
                for row in alert_rows
            ],
        },
        "work": {
            "triggered_by": work["triggered_by"],
            "queued_at": work["created_at"],
            "started_at": work["started_at"],
            "finished_at": work["finished_at"],
            "worker": work["worker"],
            "model": work["model"],
            "model_requests": work["model_requests"],
            "input_tokens": work["input_tokens"],
            "output_tokens": work["output_tokens"],
            "embedding_tokens": work["embedding_tokens"],
            "cost_dollars": round(
                settings.dollars(
                    work["model"], work["input_tokens"], work["output_tokens"], work["embedding_tokens"]
                ),
                6,
            ),
            "error": work["error"],
        },
        "symptom": work["symptom"],
        "recalled": [
            {
                "memory": item["memory"],
                "similarity": item["similarity"],
                "investigation": shown[item["memory"]]["investigation_id"],
                # As the agent was shown it: written by code from what was remembered.
                "hint": memory.hint(shown[item["memory"]] | {"similarity": item["similarity"]}),
            }
            for item in recalled
            if item["memory"] in shown
        ],
        "calls": [
            {
                "id": f"E{call['position']}",
                "chosen_by": "code" if number < by_code else "model",
                "tool": call["tool"],
                "arguments": call["arguments"],
                "result": call["result"],
                "is_error": call["is_error"],
                "duration_ms": call["duration_ms"],
                "at": call["created_at"],
            }
            for number, call in enumerate(calls)
        ],
        "diagnosis": work["diagnosis"],
        "proposal": approval
        and {
            **approval["proposal"],
            "proposed_at": approval["requested_at"],
            "expires_at": approval["expires_at"],
        },
        "decision": _decision(approval, decision),
        "fix": fix
        and {key: fix[key] for key in ("status", "reason", "action", "patch", "before", "after", "fixer")}
        | {"started_at": fix["started_at"], "finished_at": fix["finished_at"]},
        "verification": verification
        and {
            key: verification[key]
            for key in (
                "status",
                "started_at",
                "deadline",
                "clear_since",
                "checks",
                "verdict",
                "undo",
                "finished_at",
            )
        },
        "remembered": remembered,
    }
    return json.loads(privacy.without_account(json.dumps(_times(record))))


BUNDLE = "index.js"
# The first line of the bundle, before the records.
_BUNDLE_START = (
    "// Written by `sre export` from the JSON files beside it, for the replay site (docs/release.md).\n"
    "// Don't edit it: export again instead.\n"
    "window.REPLAY_INCIDENTS = "
)


def bundle(folder: Path) -> Path:
    """Write <folder>/index.js: every record in the folder, oldest investigation first, as a script the
    replay site loads. A page opened from files may run the scripts beside it but not read other files,
    so the records go in a script. The JSON is valid JavaScript, and nothing in it is run as code."""
    records = sorted(
        (json.loads(path.read_text()) for path in folder.glob("*.json")),
        key=lambda record: record["investigation"],
    )
    text = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
    path = folder / BUNDLE
    path.write_text(_BUNDLE_START + privacy.without_account(text) + ";\n", encoding="utf-8")
    return path


def bundled(path: Path) -> list[dict]:
    """The records in a bundle that `bundle` wrote."""
    text = path.read_text()
    if not text.startswith(_BUNDLE_START) or not text.endswith(";\n"):
        raise ValueError(f"{path} wasn't written by `sre export`")
    return json.loads(text[len(_BUNDLE_START) : -2])


def write(record: dict, folder: Path) -> Path:
    """Save the record as <folder>/<investigation>.json, the same bytes each time for the same record."""
    folder.mkdir(parents=True, exist_ok=True)
    return privacy.save(folder / f"{record['investigation']}.json", record, indent=1)
