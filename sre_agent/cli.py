"""Investigate an alert, decide on proposed fixes, see what the agent remembers, check its connections,
run one of its tools by hand, or export investigations' whole records.

Decisions go through the cluster, with your own kubectl sign-in for SRE_KUBE_CONTEXT, so Kubernetes
vouches for who made them (sre_agent/decisions.py). A decision counts only in the cluster the fix is for,
so sign in to that cluster to make it. Everything else reads the database."""

import argparse
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psycopg
from kubernetes.client import ApiException, CustomObjectsApi

from sre_agent import alerts, clusters, db, decisions, export, memory, store
from sre_agent.agent import Agent, ToolCall
from sre_agent.fixes import FixProposer
from sre_agent.kube import as_person, whoami
from sre_agent.model import BedrockModel, ModelError, TitanEmbedder
from sre_agent.settings import Settings
from sre_agent.tools import TOOLS, ToolError, open_sources

# Where `sre export` writes, for the replay site (docs/release.md).
REPLAY = Path("replay/incidents")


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
    print(f"\nInvestigation {row['id']}: {row['alert']} in cluster {row['cluster']}, {row['status'].upper()}")
    grouped = (
        f", {row['alerts']} alerts grouped in this incident: {', '.join(row['alert_names'])}"
        if row["alerts"] > 1
        else ""
    )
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
    cost = settings.dollars(row["model"], row["input_tokens"], row["output_tokens"], row["embedding_tokens"])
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
            f" on {row['service']} in {row['cluster']}, investigation {row['investigation_id']},"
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


def export_records(
    connection: psycopg.Connection, investigations: list[int], folder: Path, settings: Settings
) -> None:
    """Write each investigation's whole record to <folder>/<investigation>.json, then the replay site's copy
    of every record in the folder (sre_agent.export). Nothing is written if one of them doesn't exist."""
    records = []
    for investigation_id in investigations:
        record = export.investigation(connection, investigation_id, settings)
        if record is None:
            sys.exit(f"There is no investigation {investigation_id}")
        records.append(record)
    for record in records:
        path = export.write(record, folder)
        print(f"{path}: {record['incident']['alert']} on {record['service']}, {record['status']}")
    path = export.bundle(folder)
    count = len(export.bundled(path))
    print(f"{path}: the replay site's copy of the {count} record{'s' * (count != 1)} in {folder}")


def show_clusters(connection: psycopg.Connection) -> None:
    listed = clusters.registered(connection)
    if not listed:
        print("No cluster is listed yet. The agent lists its own when it starts.")
    for cluster in listed:
        print(
            f"{cluster.name:<16} team {cluster.team:<12}"
            f" at most {cluster.max_per_hour} investigations an hour"
        )


def add_cluster(connection: psycopg.Connection, name: str, team: str, max_per_hour: int) -> None:
    """List a cluster with the token its Alertmanager sends, read from standard input so that it never
    shows in a command line. Only its SHA-256 is kept."""
    token = sys.stdin.readline().strip()
    try:
        clusters.add(connection, name, team, max_per_hour, token)
    except ValueError as error:
        sys.exit(f"Not listed: {error}")
    print(f"Cluster {name} is listed, for team {team}, with at most {max_per_hour} investigations an hour.")


def show_recent(connection: psycopg.Connection) -> None:
    rows = store.recent(connection)
    if not rows:
        print("No investigations yet.")
    for row in rows:
        cause = row["diagnosis"]["root_cause"] if row["diagnosis"] else row["error"] or ""
        when = f"{row['created_at'].astimezone():%d %b %H:%M}"
        print(
            f"{row['id']:>4}  {when}  {row['cluster']:<9} {row['status']:<17} {row['alert']:<19} {cause[:80]}"
        )


@contextmanager
def database(settings: Settings) -> Iterator[psycopg.Connection]:
    try:
        with db.connect(settings) as connection:
            connection.autocommit = True
            yield connection
    except psycopg.OperationalError as error:
        sys.exit(f"Could not reach the database. Is `make connect` running?\n{error}")


@dataclass(frozen=True)
class Person:
    """Whoever runs the command, signed in to the cluster as themselves."""

    name: str  # as Kubernetes knows them
    custom: CustomObjectsApi


def signed_in(settings: Settings) -> Person:
    try:
        kube = as_person(settings)
        return Person(whoami(kube), kube.custom)
    except Exception as error:
        sys.exit(f"Could not sign in to the cluster {settings.kube_context!r}: {error}")


NOT_DONE = {
    "approve": "Not approved.",
    "reject": "Not rejected.",
    "pause": "Not paused.",
    "unpause": "Not unpaused.",
    "forget": "Nothing was forgotten.",
}


def explain(error: ApiException) -> str:
    try:
        message = json.loads(error.body)["message"]
    except (TypeError, ValueError, KeyError):
        message = f"{error.status} {error.reason}"
    if error.status == 403:
        message += (
            ". Deciding on fixes needs the sre-approver role in the sre namespace (docs/local-setup.md)."
        )
    return message


def decide(person: Person, action: str, **fields) -> str:
    """Make a decision in the cluster and wait for the agent to carry it out. Returns the agent's
    answer, or exits with the reason it was refused."""
    try:
        name = decisions.make(person.custom, action, person.name, **fields)
    except ApiException as error:
        sys.exit(f"{NOT_DONE[action]} Kubernetes refused it: {explain(error)}")
    answer = decisions.wait_for_answer(person.custom, name)
    if answer is None:
        sys.exit(
            f"Your decision is in the cluster as {name}, but the agent hasn't answered in 30 s. Is it"
            f" running? It carries the decision out when it can: `kubectl -n sre get decision {name}`."
        )
    outcome, message = answer
    if outcome != "recorded":
        sys.exit(f"{NOT_DONE[action]} {message}")
    return message


def waiting_fixes(person: Person, not_done: str = "") -> list[dict]:
    """The fixes waiting for a decision, as the agent posted them in the cluster."""
    try:
        return decisions.proposals(person.custom)
    except ApiException as error:
        sys.exit(f"{not_done}Could not read the proposed fixes in the cluster: {explain(error)}".strip())


def show_proposal(spec: dict) -> None:
    """A proposed fix, as the agent posted it in the cluster. The first line is written by code."""
    left = datetime.fromisoformat(spec["expiresAt"]) - datetime.now(UTC)
    # This computer's clock may differ a little from the database's, which set the deadline.
    minutes = min(store.DECISION_MINUTES, max(0, left.total_seconds() // 60))
    where = f" in cluster {spec['cluster']}" if spec.get("cluster") else ""
    print(
        f"Investigation {spec['investigation']}: {spec['alert']} on {spec['service']}{where},"
        f" {minutes:.0f} min left to decide"
    )
    print(f"  Fix:      {spec['change']}")
    print(f"  Cause:    {spec.get('cause', '')}")
    print(f"  Why:      {spec.get('why', '')}")
    print(f"  Expected: {spec.get('expected', '')}")


def show_pending(person: Person, settings: Settings) -> None:
    waiting = waiting_fixes(person)
    if waiting and (pause := waiting[0].get("paused")):
        print(f"PAUSED. {pause}\nNothing can be approved or applied until someone runs `sre unpause`.\n")
    if not waiting:
        print("No fixes are waiting for a decision.")
    for spec in waiting:
        show_proposal(spec)
        print(f'  sre approve {spec["investigation"]}   or   sre reject {spec["investigation"]} "why not"\n')
    try:
        with db.connect(settings) as connection:
            show_handed_over(connection)
    except psycopg.OperationalError:
        print("Fixes that still need a person after being applied are listed when the database is reachable.")


def show_handed_over(connection: psycopg.Connection) -> None:
    """Fixes that were applied but didn't resolve their alert, so a person has to take over."""
    for item in store.handed_over(connection):
        print(
            f"\nNEEDS A PERSON. Investigation {item['id']}, in cluster {item['cluster']}:"
            f" {item['alert']} still fires after a fix."
        )
        print(f"  Fix applied: {item['change']}\n  {item['verdict']}")
        if item["undo"]:
            print(f"  If you decide to undo it, in cluster {item['cluster']}: {item['undo']}")


def elsewhere(settings: Settings, investigation_id: int) -> str:
    """Where to decide on an investigation's fix, if the database knows it is another cluster's."""
    try:
        with db.connect(settings) as connection:
            cluster = store.cluster_of(connection, investigation_id)
    except psycopg.OperationalError:
        return ""
    if cluster is None:
        return ""
    return (
        f" Its alert came from cluster {cluster}: if your kubectl sign-in is for another cluster, decide"
        f" there instead, for example with SRE_KUBE_CONTEXT set to {cluster}'s context."
    )


def approve(
    person: Person, investigation_id: int, without_asking: bool, settings: Settings | None = None
) -> None:
    spec = next(
        (p for p in waiting_fixes(person, "Not approved. ") if p["investigation"] == investigation_id), None
    )
    if spec is None:
        sys.exit(
            f"Not approved. Investigation {investigation_id} has no fix waiting for a decision in this"
            f" cluster. It may have been decided already, or its time ran out: see"
            f" `sre show {investigation_id}`.{elsewhere(settings, investigation_id) if settings else ''}"
        )
    if pause := spec.get("paused"):
        sys.exit(f"Not approved. {pause} Nothing can be approved until someone runs `sre unpause`.")
    show_proposal(spec)
    if not without_asking:
        if not sys.stdin.isatty():
            sys.exit("Not approved. Run it in a terminal to be asked, or add --yes.")
        if input("\nApprove this change? Type yes to approve: ").strip().lower() != "yes":
            sys.exit("Not approved. Nothing was changed.")
    # The approval covers exactly the fix that was shown.
    fingerprint = decisions.fingerprint(json.loads(spec["proposal"]))
    print(decide(person, "approve", investigation=investigation_id, proposal=fingerprint))


def reject(person: Person, investigation_id: int, reason: str) -> None:
    print(decide(person, "reject", investigation=investigation_id, reason=reason))


def forget(person: Person, memory_id: int | None, without_asking: bool) -> None:
    if memory_id is None and not without_asking:
        if not sys.stdin.isatty():
            sys.exit("Nothing was forgotten. Run it in a terminal to be asked, or add --yes.")
        if input("Forget every past incident? Type yes to forget them all: ").strip().lower() != "yes":
            sys.exit("Nothing was forgotten.")
    print(decide(person, "forget", memory=memory_id))


def run_investigation(settings: Settings, name: str | None) -> None:
    """Investigate an alert that is firing now, and save every step."""
    try:
        firing = alerts.firing(settings.alertmanager_url, settings.namespace, settings.cluster)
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
            propose=FixProposer(
                model, sources, lambda service: store.applied_fixes(connection, settings.cluster, service)
            ),
            checkpointer=saved,
            recall=memory.Memory(
                TitanEmbedder(settings.embedding_model_id),
                connection,
                clusters.team_of(connection, settings.cluster) or settings.team,
            ),
        )
        others = [
            other
            for other in firing
            if settings.group_by_service and other is not alert and other.service == alert.service
        ]
        incident, _ = store.open_incident(connection, alert, settings.group_by_service)
        for other in others:
            store.open_incident(connection, other, settings.group_by_service)
        investigation = store.start_manual(connection, incident, model.model_id)
        also = f", with {len(others)} more alert(s) about it" if others else ""
        print(f"Incident {incident}, investigation {investigation}: {alert.name} on {alert.service}{also}")

        def on_call(call: ToolCall) -> None:
            store.save_call(connection, investigation, call)
            show_call(call)

        try:
            # A paused investigation is carried on by the agent in the cluster, once decided.
            result = agent.investigate(alert, store.thread(investigation), on_call, others=others)
        except BaseException as error:
            store.record_requests(connection, investigation, model.requests, model.throttled)
            store.fail(connection, investigation, f"{type(error).__name__}: {error}")
            raise
        store.record_requests(connection, investigation, model.requests, model.throttled)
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
    commands.add_parser("clusters", help="list the clusters the agent works for, with their teams and caps")
    add = commands.add_parser(
        "add-cluster",
        help="list another cluster, or change one: its Alertmanager's token is read from standard input",
    )
    add.add_argument("name")
    add.add_argument("--team", required=True, help="the team that runs it, whose memories it shares")
    add.add_argument("--max-per-hour", type=int, required=True, help="investigations an hour, at most")
    out = commands.add_parser(
        "export", help="write investigations' whole records as JSON, for an audit or the replay site"
    )
    out.add_argument("investigation", type=int, nargs="+")
    out.add_argument("--to", type=Path, default=REPLAY, help=f"the folder to write to (default: {REPLAY})")
    args = parser.parse_args()
    settings = Settings()

    if args.command in ("pending", "approve", "reject", "pause", "unpause", "forget"):
        person = signed_in(settings)
        if args.command == "pending":
            show_pending(person, settings)
        elif args.command == "approve":
            approve(person, args.investigation, args.yes, settings)
        elif args.command == "reject":
            reject(person, args.investigation, args.reason)
        elif args.command == "pause":
            print(decide(person, "pause", reason=args.reason))
        elif args.command == "unpause":
            print(decide(person, "unpause"))
        else:
            forget(person, args.memory, args.yes)
        return

    if args.command in ("changes", "memory", "clusters", "add-cluster", "export"):
        with database(settings) as connection:
            if args.command == "export":
                export_records(connection, args.investigation, args.to, settings)
            elif args.command == "changes":
                show_changes(connection)
            elif args.command == "memory":
                show_memories(connection)
            elif args.command == "clusters":
                show_clusters(connection)
            else:
                add_cluster(connection, args.name, args.team, args.max_per_hour)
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
