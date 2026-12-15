"""Investigate an alert, decide on proposed fixes, see what the agent remembers, check its connections,
or run one of its tools by hand."""

import argparse
import getpass
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

import httpx
import psycopg

from sre_agent import alerts, db, memory, store
from sre_agent.agent import Agent, ToolCall
from sre_agent.fixes import FixProposer
from sre_agent.model import BedrockModel, ModelError, TitanEmbedder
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
    show_recalled(connection, row)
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
        show_fix_outcome(row)
    cost = (
        row["input_tokens"] * settings.input_price
        + row["output_tokens"] * settings.output_price
        + row["embedding_tokens"] * settings.embedding_price
    ) / 1_000_000
    seconds = (row["finished_at"] - row["started_at"]).total_seconds()
    since_alert = (row["finished_at"] - row["alert_started"]).total_seconds()
    embedded = f", {row['embedding_tokens']} embedded" if row["embedding_tokens"] else ""
    print(
        f"\n{seconds:.0f} s, {row['calls']} tool calls, "
        f"{row['input_tokens']} input and {row['output_tokens']} output tokens{embedded}, ${cost:.4f}. "
        f"Finished {since_alert:.0f} s after the alert started."
    )


def show_recalled(connection: psycopg.Connection, row: dict) -> None:
    """The similar past incidents the investigation was shown as hints."""
    if not row["symptom"]:
        return
    if not row["recalled"]:
        print("\nNo similar past incident was found in memory.")
        return
    found = memory.load(connection, [item["memory"] for item in row["recalled"]])
    print("\nSimilar past incidents shown as hints, not evidence:")
    for number, item in enumerate(row["recalled"], 1):
        past = found.get(item["memory"], {})
        print(
            f"  M{number}  memory {item['memory']}, similarity {item['similarity']:.2f}:"
            f" investigation {past.get('investigation_id')}, {past.get('alert')},"
            f" {memory.OUTCOMES.get(past.get('outcome'), '?').lower()}"
        )


def show_memories(connection: psycopg.Connection) -> None:
    rows = memory.memories(connection)
    if not rows:
        print("Nothing is remembered yet. An incident is remembered once its fix is verified or rejected.")
    for row in rows:
        forgotten = (
            f"  FORGOTTEN by {row['forgotten_by']} at {row['forgotten_at'].astimezone():%d %b %H:%M}"
            if row["forgotten_at"]
            else ""
        )
        print(
            f"{row['id']:>4}  {row['happened_at'].astimezone():%d %b %H:%M}  {row['alert']}"
            f" on {row['service']}, investigation {row['investigation_id']},"
            f" shown {row['shown']} time(s){forgotten}"
        )
        print(f"      Cause: {row['root_cause'][:200]}\n      Fix:   {row['fix']}\n      {row['detail']}")


def show_fix_outcome(row: dict) -> None:
    """What the fixer did with an approved fix."""
    status = row["fix_status"]
    if status == "applied":
        after = row["fix_after"]
        now = f" It is now at revision {after['revision']}, with {after['replicas']} pods." if after else ""
        print(f"Applied at {row['fixed_at'].astimezone():%H:%M} by {row['fixer']}.{now}")
    elif status == "refused":
        print(f"Refused by the fixer, so nothing was changed: {row['fix_reason']}")
    elif status == "failed":
        print(f"Applying it failed: {row['fix_reason']}")
    elif status == "applying":
        print("The fixer is applying it now.")
    elif row["decision"] == "approved":
        print("Waiting for the fixer.")
    if row["verification"] == "watching":
        print(f"Watching the symptom until {row['watch_until'].astimezone():%H:%M:%S} at the latest.")
    elif row["verification"]:
        print(f"\n{row['verdict']}")
    if row["undo"]:
        print(f"If a person decides to undo the fix: {row['undo']}")


def show_checks(row: dict) -> None:
    """Every check made after the fix."""
    if row["checks"]:
        print("\nChecks after the fix:")
    for check in row["checks"] or []:
        at = datetime.fromisoformat(check["at"]).astimezone()
        print(f"  {at:%H:%M:%S}  {'clear' if check['clear'] else 'not yet'}: {'; '.join(check['seen'])}")


def show_changes(connection: psycopg.Connection) -> None:
    rows = store.changes(connection)
    if not rows:
        print("The fixer hasn't handled any approved fix yet.")
    for row in rows:
        print(
            f"{row['investigation_id']:>4}  {row['started_at'].astimezone():%d %b %H:%M}  "
            f"{row['status'].upper():<8}  {row['change'] or row['action']}"
        )
        print(
            f"      Approved by {row['decided_by']} at {row['decided_at'].astimezone():%H:%M},"
            f" handled by {row['fixer']}"
        )
        if row["reason"]:
            print(f"      {row['reason']}")
        if row["verification"] == "watching":
            print("      Watching the symptom now.")
        elif row["verification"]:
            print(f"      {row['verdict']}")


def show_recent(connection: psycopg.Connection) -> None:
    rows = store.recent(connection)
    if not rows:
        print("No investigations yet.")
    for row in rows:
        cause = row["diagnosis"]["root_cause"] if row["diagnosis"] else row["error"] or ""
        when = f"{row['created_at'].astimezone():%d %b %H:%M}"
        print(f"{row['id']:>4}  {when}  {row['status']:<17} {row['alert']:<19} {cause[:90]}")


@contextmanager
def database(settings: Settings) -> Iterator[psycopg.Connection]:
    try:
        with db.connect(settings) as connection:
            connection.autocommit = True
            yield connection
    except psycopg.OperationalError as error:
        sys.exit(f"Could not reach the database. Is `make connect` running?\n{error}")


def person() -> str:
    """Who is running the command. It is recorded with every decision and pause."""
    return getpass.getuser()


def show_pause(connection: psycopg.Connection) -> None:
    if pause := store.current_pause(connection):
        print(
            f"FIXES ARE PAUSED by {pause.by} since {pause.at.astimezone():%d %b %H:%M}: {pause.reason}\n"
            "Nothing can be approved or applied until someone runs `sre unpause`.\n"
        )


def show_proposal(item: dict) -> None:
    """A proposed fix, as a person needs it to decide. The first line is written by code."""
    fix = item["proposal"]
    minutes = max(0, item["time_left"].total_seconds() // 60)  # by the database's clock, which set it
    print(
        f"Investigation {item['id']}: {item['alert']} on {fix['service']}, {minutes:.0f} min left to decide"
    )
    print(f"  Fix:      {fix['change']}")
    print(f"  Cause:    {item['root_cause']}")
    print(f"  Why:      {fix['reason']}")
    print(f"  Expected: {fix['expected']}")


def show_pending(connection: psycopg.Connection) -> None:
    show_pause(connection)
    waiting = store.pending(connection)
    if not waiting:
        print("No fixes are waiting for a decision.")
    for item in waiting:
        show_proposal(item)
        print(f'  sre approve {item["id"]}   or   sre reject {item["id"]} "why not"\n')
    for item in store.handed_over(connection):
        print(f"\nNEEDS A PERSON. Investigation {item['id']}: {item['alert']} still fires after a fix.")
        print(f"  Fix applied: {item['change']}\n  {item['verdict']}")
        if item["undo"]:
            print(f"  If you decide to undo it: {item['undo']}")


def approve(connection: psycopg.Connection, investigation_id: int, without_asking: bool) -> None:
    if problem := store.refusal(connection, investigation_id, approved=True):
        sys.exit(f"Not approved. {problem}")
    row = store.load(connection, investigation_id)
    show_proposal(row | {"root_cause": row["diagnosis"]["root_cause"]})
    if not without_asking:
        if not sys.stdin.isatty():
            sys.exit("Not approved. Run it in a terminal to be asked, or add --yes.")
        if input("\nApprove this change? Type yes to approve: ").strip().lower() != "yes":
            sys.exit("Not approved. Nothing was changed.")
    try:
        store.decide(connection, investigation_id, approved=True, by=person())
    except store.NotDecided as error:
        sys.exit(f"Not approved. {error}")
    print(
        f"Approved by {person()}. The fixer checks it again and applies it within a few seconds."
        f" See the result with `sre show {investigation_id}`."
    )


def reject(connection: psycopg.Connection, investigation_id: int, reason: str) -> None:
    try:
        store.decide(connection, investigation_id, approved=False, by=person(), reason=reason)
    except store.NotDecided as error:
        sys.exit(f"Not rejected. {error}")
    print(f"Rejected by {person()}. Nothing will be changed, and the incident stays with a person.")


def forget(connection: psycopg.Connection, memory_id: int | None, without_asking: bool) -> None:
    if memory_id is None and not without_asking:
        if not sys.stdin.isatty():
            sys.exit("Nothing was forgotten. Run it in a terminal to be asked, or add --yes.")
        if input("Forget every past incident? Type yes to forget them all: ").strip().lower() != "yes":
            sys.exit("Nothing was forgotten.")
    forgotten = memory.forget(connection, person(), memory_id)
    if memory_id is not None and not forgotten:
        sys.exit(f"There is no memory {memory_id}, or it was already forgotten.")
    print(
        f"Forgot {forgotten} past incident(s). They are kept for the record, but no investigation will"
        " be shown them."
    )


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
            recall=memory.Memory(TitanEmbedder(settings.embedding_model_id), connection),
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
    commands.add_parser("pending", help="list the proposed fixes waiting for a decision")
    yes = commands.add_parser("approve", help="approve a proposed fix, after seeing it once more")
    yes.add_argument("investigation", type=int)
    yes.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    no = commands.add_parser("reject", help="reject a proposed fix; nothing will be changed")
    no.add_argument("investigation", type=int)
    no.add_argument("reason", help="why, for the record")
    stop = commands.add_parser("pause", help="stop all fixes until `sre unpause`: none approved or applied")
    stop.add_argument("reason", help="why, for the record")
    commands.add_parser("unpause", help="allow fixes again")
    commands.add_parser("changes", help="list what the fixer did with each approved fix, newest first")
    commands.add_parser("memory", help="list the past incidents the agent remembers, newest first")
    drop = commands.add_parser("forget", help="stop showing a remembered incident to the agent")
    which = drop.add_mutually_exclusive_group(required=True)
    which.add_argument("memory", nargs="?", type=int, help="the memory's number, from `sre memory`")
    which.add_argument("--all", action="store_true", help="forget every past incident")
    drop.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    args = parser.parse_args()
    settings = Settings()

    if args.command in ("pending", "approve", "reject", "pause", "unpause", "changes", "memory", "forget"):
        with database(settings) as connection:
            if args.command == "pending":
                show_pending(connection)
            elif args.command == "changes":
                show_changes(connection)
            elif args.command == "memory":
                show_memories(connection)
            elif args.command == "forget":
                forget(connection, args.memory, args.yes)
            elif args.command == "approve":
                approve(connection, args.investigation, args.yes)
            elif args.command == "reject":
                reject(connection, args.investigation, args.reason)
            elif args.command == "pause":
                if store.pause(connection, person(), args.reason):
                    print("All fixes are paused. None can be approved or applied until `sre unpause`.")
                else:
                    show_pause(connection)
            elif store.unpause(connection, person()):
                print("Fixes are allowed again. Each one still needs a person's approval.")
            else:
                print("Fixes weren't paused.")
        return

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
                    if args.steps:
                        show_checks(store.load(connection, args.investigation))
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
