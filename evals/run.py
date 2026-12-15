"""Break the sample app, let the agent in the cluster investigate, and grade its answers."""

import argparse
import json
import statistics
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from psycopg import Connection
from psycopg.rows import dict_row

from evals.cases import CASES, Case, grade, grade_fix
from faults.catalog import FAULTS
from faults.cli import firing_alerts, inject, kubectl, reset, wait_until
from sre_agent import db
from sre_agent.settings import Settings

RESULTS = Path(__file__).parent / "results"
# Longer than the 30 minutes the agent usually looks back, so earlier tests don't show up in its data.
QUIET = timedelta(minutes=35)
# Before a failure: long enough that undoing the previous test doesn't look like a cause.
SETTLE = timedelta(minutes=10)


def last_change() -> datetime:
    times = [
        kubectl(
            *("get", "deployment", name, "-n", namespace, "-o"),
            'jsonpath={.status.conditions[?(@.type=="Progressing")].lastUpdateTime}',
        )
        for name, namespace in (("shop", "shop"), ("loadgen", "traffic"))
    ]
    return max(datetime.fromisoformat(at) for at in times)


def false_alarm(settings: Settings, alert: str, started: datetime, ends: datetime) -> None:
    """Tell Alertmanager about a problem that doesn't exist, so it reaches the agent like any alert.
    Sending it again with an end time in the past clears it."""
    body = [
        {
            "labels": {"alertname": alert, "namespace": "shop", "service": "shop", "severity": "critical"},
            "annotations": {"summary": "shop is failing 12% of requests"},
            "startsAt": started.isoformat(),
            "endsAt": ends.isoformat(),
        }
    ]
    httpx.post(f"{settings.alertmanager_url}/api/v2/alerts", json=body, timeout=10).raise_for_status()


def finished_since(connection: Connection, newest_id: int) -> list[dict] | None:
    """Investigations added after newest_id, or None while any of them is still going."""
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            "SELECT v.*, i.alert, i.started_at AS alert_started, p.proposal,"
            " (SELECT count(*) FROM tool_calls t WHERE t.investigation_id = v.id) AS calls"
            " FROM investigations v JOIN incidents i ON i.id = v.incident_id"
            " LEFT JOIN approvals p ON p.investigation_id = v.id WHERE v.id > %s ORDER BY v.id",
            (newest_id,),
        ).fetchall()
    return rows if rows and all(row["status"] not in ("queued", "running") for row in rows) else None


def run_case(case: Case, connection: Connection, settings: Settings) -> list[dict]:
    reset()
    if wait_until(lambda: not firing_alerts(), 600) is None:
        sys.exit(f"Alerts are still firing, so {case.name} can't start from a healthy app")
    if (wait := last_change() + (SETTLE if case.fault else QUIET) - datetime.now(UTC)) > timedelta(0):
        print(f"{case.name}: waiting {wait.total_seconds() / 60:.0f} min for a quiet history", flush=True)
        time.sleep(wait.total_seconds())

    newest_id = connection.execute("SELECT coalesce(max(id), 0) FROM investigations").fetchone()[0]
    started = datetime.now(UTC)
    if case.fault:
        inject(FAULTS[case.fault])
    else:
        false_alarm(settings, case.alert, started, started + timedelta(minutes=15))

    rows: list[dict] = []

    def expected_alert_is_answered() -> bool:
        nonlocal rows
        rows = finished_since(connection, newest_id) or []
        return any(row["alert"] == case.alert for row in rows)

    answered = wait_until(expected_alert_is_answered, 600)
    if not case.fault:
        false_alarm(settings, case.alert, started, datetime.now(UTC))
    reset()
    if answered is None:
        return [{"case": case.name, "outcome": "no answer", "checks": {}, "right": False, "root_cause": ""}]

    results = []
    for row in rows:
        if row["alert"] != case.alert:
            continue  # a knock-on alert, which isn't what this case tests
        diagnosis = row["diagnosis"] or {}
        root_cause = diagnosis.get("root_cause", row["error"] or "")
        quotes = [item["quote"] for item in diagnosis.get("evidence", [])]
        # A diagnosis with a proposed fix has the status awaiting_approval, so grade the diagnosis itself.
        outcome = diagnosis.get("outcome", row["status"])
        checks = grade(case, outcome, root_cause, quotes)
        results.append(
            {
                "case": case.name,
                "investigation": row["id"],
                "outcome": outcome,
                "status": row["status"],
                "checks": checks,
                "right": all(checks.values()),
                # The stricter grading used before 2026-12-15, which ignores the quotes.
                "right_by_summary_alone": all(grade(case, outcome, root_cause).values()),
                "root_cause": root_cause,
                "quotes": quotes,
                "proposal": row["proposal"],
                "right_fix": grade_fix(case, row["proposal"]),
                "problems": diagnosis.get("problems", []),
                "seconds_investigating": round((row["finished_at"] - row["started_at"]).total_seconds(), 1),
                "seconds_after_alert": round((row["finished_at"] - row["alert_started"]).total_seconds(), 1),
                "seconds_after_fault": round((row["finished_at"] - started).total_seconds(), 1),
                "tool_calls": row["calls"],
                "cost": round(
                    (
                        row["input_tokens"] * settings.input_price
                        + row["output_tokens"] * settings.output_price
                    )
                    / 1_000_000,
                    4,
                ),
            }
        )
    return results


def show(result: dict) -> None:
    missed = [name for name, met in result["checks"].items() if not met]
    verdict = "RIGHT" if result["right"] else f"WRONG ({', '.join(missed) or result['outcome']})"
    print(f"{result['case']:<14} {verdict}\n    {result['root_cause']}", flush=True)
    if "right_fix" in result:
        fix = result["proposal"]["change"] if result["proposal"] else "no fix proposed"
        print(f"    Fix {'RIGHT' if result['right_fix'] else 'WRONG'}: {fix}", flush=True)
    for problem in result.get("problems", []):
        print(f"    - {problem[:200]}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(prog="evals", description=__doc__)
    parser.add_argument("cases", nargs="*", metavar="case", help=f"default: all of {', '.join(CASES)}")
    parser.add_argument("--runs", type=int, help="runs per case, instead of each case's own number")
    args = parser.parse_args()
    if unknown := set(args.cases) - set(CASES):
        parser.error(f"unknown case: {', '.join(sorted(unknown))}")

    settings = Settings()
    results: list[dict] = []
    path = RESULTS / f"{datetime.now(UTC):%Y-%m-%d-%H%M}.json"
    with db.connect(settings) as connection:
        connection.autocommit = True
        for case in (CASES[name] for name in args.cases or CASES):
            for _ in range(args.runs or case.runs):
                for result in run_case(case, connection, settings):
                    results.append(result)
                    show(result)
                # Saved after every run, so a crash doesn't lose the earlier ones.
                path.write_text(json.dumps({"model": settings.model_id, "results": results}, indent=2) + "\n")

    print(
        f"\n{sum(r['right'] for r in results)} of {len(results)} right"
        f" ({sum(r.get('right_by_summary_alone', r['right']) for r in results)} by the summary alone),"
        f" {sum(r.get('right_fix', False) for r in results)} with the right fix. Saved to {path.name}"
    )
    answered = [r for r in results if "cost" in r]
    if answered:
        print(
            f"Median {statistics.median(r['seconds_after_alert'] for r in answered):.0f} s after the alert, "
            f"{statistics.median(r['tool_calls'] for r in answered):.0f} tool calls. "
            f"Total cost ${sum(r['cost'] for r in answered):.2f}"
        )


if __name__ == "__main__":
    main()
