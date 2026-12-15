"""Investigate an alert, check the agent's connections, or run one of its tools by hand."""

import argparse
import json
import sys

import httpx
import psycopg

from sre_agent import alerts, db, store
from sre_agent.agent import Agent, ToolCall
from sre_agent.fixes import FixProposer
from sre_agent.model import BedrockModel, ModelError
from sre_agent.settings import Settings
from sre_agent.tools import TOOLS, ToolError, open_sources


def check(settings: Settings) -> bool:
    """Try each dependency once, and report all of them rather than stopping at the first failure."""

    def database() -> str:
        with db.connect(settings) as connection:
            if connection.execute("SELECT to_regclass('incidents')").fetchone()[0] is None:
                raise RuntimeError("connected, but the tables are missing. Run `uv run sre migrate`")
        return "tables are in place"

    def prometheus() -> str:
        response = open_sources(settings).prometheus.get("/-/ready")
        response.raise_for_status()
        return "ready"

    def cluster() -> str:
        pods = open_sources(settings).kube.core.list_namespaced_pod(settings.namespace).items
        return f"{len(pods)} pod(s) visible in {settings.namespace}"

    healthy = True
    for name, probe in (("database", database), ("prometheus", prometheus), ("cluster", cluster)):
        try:
            print(f"ok    {name}: {probe()}")
        except Exception as error:
            healthy = False
            reason = str(error).strip().splitlines() or [type(error).__name__]
            print(f"FAIL  {name}: {reason[0]}")
    if not healthy:
        print("If a connection was refused, start `make connect` in another terminal.")
    return healthy


def show_call(call: ToolCall) -> None:
    arguments = ", ".join(f"{k}={v}" for k, v in call.arguments.items())
    outcome = f"error: {call.result}" if call.is_error else f"{len(call.result)} characters"
    print(f"  {call.id:<4} {call.tool}({arguments})  {outcome}", flush=True)


def show_investigation(connection: psycopg.Connection, investigation_id: int, settings: Settings) -> None:
    row = store.load(connection, investigation_id)
    if row is None:
        sys.exit(f"There is no investigation {investigation_id}")
    print(f"\nInvestigation {row['id']}: {row['alert']}, {row['status'].upper()}")
    grouped = f", {row['alerts']} alerts grouped in this incident" if row["alerts"] > 1 else ""
    print(f"Severity: {row['severity']}{grouped}")
    if row["error"]:
        print(row["error"])
    if not (diagnosis := row["diagnosis"]):
        return
    print(f"{diagnosis['root_cause']}\nConfidence: {diagnosis['confidence']}")
    if diagnosis["evidence"]:
        print("\nEvidence, each quote checked against the tool result:")
    for item in diagnosis["evidence"]:
        print(f"  {item['id']}  {item['quote']}\n      {item['shows']}")
    if diagnosis["problems"]:
        print(f"\n{len(diagnosis['problems'])} problem(s) found by the checks:")
    for problem in diagnosis["problems"]:
        print(f"  - {problem[:300]}")
    if fix := row["proposal"]:
        print(f"\nProposed fix: {fix.get('change', json.dumps(fix))}")
        if "reason" in fix:
            print(f"  Why: {fix['reason']}\n  Expected: {fix['expected']}")
        if row["decision"] is None:
            print(f"Waiting for a decision until {row['expires_at'].astimezone():%H:%M}")
        else:
            who = f" by {row['decided_by']}" if row["decided_by"] else ""
            why = f": {row['reason']}" if row["reason"] else ""
            print(f"{row['decision'].capitalize()}{who} at {row['decided_at'].astimezone():%H:%M}{why}")
    cost = (
        row["input_tokens"] * settings.input_price + row["output_tokens"] * settings.output_price
    ) / 1_000_000
    seconds = (row["finished_at"] - row["started_at"]).total_seconds()
    since_alert = (row["finished_at"] - row["alert_started"]).total_seconds()
    print(
        f"\n{seconds:.0f} s, {row['calls']} tool calls, "
        f"{row['input_tokens']} input and {row['output_tokens']} output tokens, ${cost:.4f}. "
        f"Finished {since_alert:.0f} s after the alert started."
    )


def show_recent(connection: psycopg.Connection) -> None:
    rows = store.recent(connection)
    if not rows:
        print("No investigations yet.")
    for row in rows:
        cause = row["diagnosis"]["root_cause"] if row["diagnosis"] else row["error"] or ""
        when = f"{row['created_at'].astimezone():%d %b %H:%M}"
        print(f"{row['id']:>4}  {when}  {row['status']:<17} {row['alert']:<19} {cause[:90]}")


def run_investigation(settings: Settings, name: str | None) -> None:
    """Investigate an alert that is firing now, and save every step."""
    try:
        firing = alerts.firing(settings.alertmanager_url, settings.namespace)
    except httpx.HTTPError as error:
        sys.exit(f"Could not reach Alertmanager. Is `make connect` running?\n{error}")
    matching = [alert for alert in firing if name in (None, alert.name)]
    if not matching:
        sys.exit(f"{name} is not firing." if name else "No alerts are firing.")
    alert = matching[0]

    with db.connect(settings) as connection, db.checkpoints(settings) as saved:
        connection.autocommit = True  # so that each step is kept even if a later one fails
        model = BedrockModel(settings.model_id)
        sources = open_sources(settings)
        agent = Agent(
            model,
            sources,
            settings.max_tool_calls,
            settings.max_seconds,
            propose=FixProposer(model, sources),
            checkpointer=saved,
        )
        incident, _ = store.open_incident(connection, alert)
        investigation = store.start_manual(connection, incident, model.model_id)
        print(f"Incident {incident}, investigation {investigation}: {alert.name} on {alert.service}")

        def on_call(call: ToolCall) -> None:
            store.save_call(connection, investigation, call)
            show_call(call)

        try:
            # A paused investigation is carried on by the agent in the cluster, once decided.
            result = agent.investigate(alert, store.thread(investigation), on_call)
        except BaseException as error:
            store.fail(connection, investigation, f"{type(error).__name__}: {error}")
            raise
        store.finish(connection, investigation, result)
        show_investigation(connection, investigation, settings)


def main() -> None:
    parser = argparse.ArgumentParser(prog="sre", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("investigate", help="find the cause of an alert that is firing now")
    start.add_argument("alert", nargs="?", help="alert name (default: the first one firing)")
    show = commands.add_parser("show", help="show one investigation, or list the latest ones")
    show.add_argument("investigation", nargs="?", type=int)
    show.add_argument("--steps", action="store_true", help="include every tool result")
    commands.add_parser("check", help="check the database, Prometheus and cluster connections")
    commands.add_parser("migrate", help="create or update the database tables")
    commands.add_parser("tools", help="list the investigation tools")
    run = commands.add_parser("tool", help="run one tool, for example: sre tool get_logs service=shop")
    run.add_argument("name", choices=TOOLS)
    run.add_argument("arguments", nargs="*", metavar="name=value")
    args = parser.parse_args()
    settings = Settings()

    if args.command == "investigate":
        try:
            run_investigation(settings, args.alert)
        except ModelError as error:
            sys.exit(f"The model could not be called: {error}")
        except psycopg.OperationalError as error:
            sys.exit(f"Could not reach the database. Is `make connect` running?\n{error}")
    elif args.command == "show":
        try:
            with db.connect(settings) as connection:
                if args.investigation is None:
                    show_recent(connection)
                else:
                    show_investigation(connection, args.investigation, settings)
                    for call in store.load_calls(connection, args.investigation) if args.steps else []:
                        print(f"\nE{call['position']} {call['tool']} {call['arguments']}\n{call['result']}")
        except psycopg.OperationalError as error:
            sys.exit(f"Could not reach the database. Is `make connect` running?\n{error}")
    elif args.command == "check":
        sys.exit(0 if check(settings) else 1)
    elif args.command == "migrate":
        try:
            applied = db.migrate(settings)
        except psycopg.OperationalError as error:
            sys.exit(f"Could not reach the database. Is `make connect` running?\n{error}")
        print("Applied " + ", ".join(applied) if applied else "Already up to date.")
    elif args.command == "tools":
        for tool in TOOLS.values():
            print(f"{tool.name}({', '.join(tool.arguments.model_fields)})\n  {tool.description}")
    elif args.command == "tool":
        if bad := [a for a in args.arguments if "=" not in a]:
            parser.error(f"expected name=value, got: {bad[0]}")
        try:
            result = TOOLS[args.name].run(
                open_sources(settings), dict(a.split("=", 1) for a in args.arguments)
            )
        except ToolError as error:
            sys.exit(f"Tool error: {error}")
        try:
            print(json.dumps(json.loads(result), indent=2, ensure_ascii=False))
        except json.JSONDecodeError:  # cut short by the size limit
            print(result)


if __name__ == "__main__":
    main()
