"""Real faults at once (docs/scale.md, step 6): three copies of the sample app broken at the same moment,
each in its own way, and each followed through the agent as the test suite follows one fault on shop.

    uv run loadtest faults                  shop-01 gets a bad release, shop-02 too little memory,
                                            shop-03 a bad setting
    uv run loadtest faults --first-copy 8   the same on shop-08, shop-09 and shop-10
    uv run loadtest faults --stop-agent     and stop the active copy of the agent as the first proposal
                                            waits for its decision, then decide at once (step 8). On
                                            EKS, its node is emptied of the agent's pods (step 11)

For each copy: its alert fires, the agent investigates and proposes a fix, the tester decides on it as a
careful person would (approving only a fix the test suite grades right), the fixer applies it, and the
verifier checks that the symptom has gone and stays gone. All three run side by side, with KEDA setting
how many workers there are. Afterwards the copies are put back, and every change Kubernetes recorded to
any deployment in `shop` must be the test's own or an approved fix.

It can run alongside a burst of false alarms on other copies, such as `uv run loadtest burst --copies 7`
next to `--first-copy 8`. Only alerts about its own copies count as knock-ons.

Locally this needs `make connect`. It calls the model for real: a cent or two.
"""

import argparse
import json
import statistics
import sys
import threading
from datetime import datetime

from psycopg.rows import dict_row

from evals.cases import CASES
from evals.run import (
    FIXES,
    QUIET,
    Changes,
    about,
    act,
    audit,
    carry_out,
    changed_at,
    cost,
    graded,
    investigations_since,
    poll,
    save,
    unanswered,
)
from faults.catalog import on
from faults.cli import ALERTMANAGER, CONTEXT, inject, kubectl, wait_until
from loadtest import copies
from loadtest.run import (
    RESULTS,
    TAKE_OVER_WITHIN,
    Takeover,
    check_copies,
    grouped_by_service,
    now,
    scaling,
    seconds,
    stop_active_copy,
    wait_for_nodes,
    worker_count,
    workers,
)
from sre_agent import db, store
from sre_agent.settings import Settings

# One of each fault the fixer can mend, each on its own copy (section 7), from the first copy on.
IN_ORDER = ("bad-deploy", "oom", "bad-config")


def plan_for(first: int) -> dict[str, str]:
    """Which copy gets which fault."""
    if not 1 <= first <= copies.COPIES - len(IN_ORDER) + 1:
        raise ValueError(
            f"The faults need {len(IN_ORDER)} copies from shop-{first:02d}, within shop-01 to shop-10"
        )
    return {copies.name(first + n): fault for n, fault in enumerate(IN_ORDER)}


PLAN = plan_for(1)
# The longest wait is for the memory fault. The new pod, limited to 96Mi, fills its cache at the copy's
# 2 requests a second and is killed after about 5 minutes; then the alert, the investigation, the proposal.
ANSWER_WITHIN = 15 * 60
# Knock-on alerts, such as a crash loop after repeated kills, are investigated too, never decided on.
KNOCK_ON_WITHIN = 5 * 60
CLEAR_WITHIN = 10 * 60
# Places needed under the hourly cap: the three faults, a knock-on or two each, and a retry.
PLACES = 10
# A try turned away by Bedrock is queued again as a new try, so it isn't an answer.
NOT_YET = ("queued", "running", "throttled")
# Step 8: a decision made while the other copy of the agent takes over is carried out within this.
CARRIED_OUT_WITHIN = 60


def say(copy: str, text: str) -> None:
    print(f"{now():%H:%M:%S}  {copy}  {text}", flush=True)


def firing_about(services) -> list[str]:
    """The alerts about these services firing now, as `alert on service`. An alert about a pod names
    the service by its container, as the agent reads it (sre_agent/alerts.py)."""
    found = []
    for alert in json.loads(kubectl("get", "--raw", ALERTMANAGER)):
        labels = alert["labels"]
        service = labels.get("container") if "pod" in labels else labels.get("service")
        if labels.get("namespace") == "shop" and service in services:
            found.append(f"{labels['alertname']} on {service}")
    return sorted(found)


def open_about(connection, services, cluster: str) -> list[str]:
    """The keys of the open incidents about these services in `shop`, grouped by service or not. The
    agent closes an incident within a minute of its last alert clearing."""
    keys = [
        k
        for (k,) in connection.execute(
            "SELECT key FROM incidents WHERE resolved_at IS NULL AND cluster = %s", (cluster,)
        )
    ]
    return sorted(k for k in keys if k.split("/")[-2] == "shop" and k.rsplit("/", 1)[-1] in services)


def check_ready(connection, settings: Settings, plan: dict[str, str]) -> None:
    """Refuse to start a test that couldn't be measured cleanly, and wait until each copy's last change
    is older than the 30 minutes the agent looks back, so an earlier fault and its fix aren't in view."""
    if missing := sorted(set(plan) - set(copies.existing())):
        sys.exit(f"Missing copies: {', '.join(missing)}. Run `uv run loadtest setup` first.")
    if pause := store.current_pause(connection, settings.cluster):
        sys.exit(f"Fixes in {settings.cluster} are paused by {pause.by}: {pause.reason}. Run `sre unpause`.")
    if firing := firing_about(plan):
        sys.exit(f"Alerts about the copies are firing: {', '.join(firing)}. Wait until they clear.")
    if still_open := open_about(connection, plan, settings.cluster):
        # Grouped by service, a fault's alert would join such an incident instead of opening its own.
        sys.exit(f"Incidents about the copies are still open: {', '.join(still_open)}. Wait a minute.")
    if busy := connection.execute(
        "SELECT count(*) FROM investigations WHERE status IN ('queued', 'running')"
    ).fetchone()[0]:
        sys.exit(f"The agent has {busy} investigation(s) queued or running. Wait until it has none.")
    started = connection.execute(
        "SELECT count(*) FROM investigations"
        " WHERE triggered_by = 'alert' AND started_at > now() - interval '1 hour'"
    ).fetchone()[0]
    if (room := settings.max_investigations_per_hour - started) < PLACES:
        sys.exit(f"Only {room} place(s) left under the hourly cap, for about {PLACES}. Try again later.")
    scaled = scaling()
    if scaled and (running := worker_count(workers())) != scaled["fewest"]:
        sys.exit(f"KEDA has {running} worker(s) running, not {scaled['fewest']}: wait until it's back down.")
    last = max(
        changed_at(
            json.loads(
                kubectl("get", "deployment", copy, "-n", "shop", "-o", "json", "--show-managed-fields")
            )
        )
        for copy in plan
    )
    if (wait := last + QUIET - now()).total_seconds() > 0:
        print(
            f"Waiting {wait.total_seconds() / 60:.0f} min, so the copies' last change doesn't look like"
            " a cause"
        )
        threading.Event().wait(wait.total_seconds())


def own(rows: list[dict], copy: str, alert: str) -> dict | None:
    """The investigation of the copy's incident that holds `alert`, once it has answered: its latest
    try, so that a try queued again after a crash or after Bedrock turned it away is followed to its
    retry. A follow-up investigation of the incident can't have started yet: it waits for at least 10
    minutes after this one began."""
    tries = [r for r in rows if about(r, alert, copy)]
    return tries[-1] if tries and tries[-1]["status"] not in NOT_YET else None


def knock_ons(rows: list[dict], followed: list[dict]) -> list[dict]:
    """Investigations about the copies other than the ones followed and their earlier tries: of another
    incident, or a later investigation of the same incident, such as a follow-up of a new kind of alert."""
    last_try = {r["incident_id"]: r["investigation"] for r in followed if r.get("investigation")}
    return [r for r in rows if r["id"] > last_try.get(r["incident_id"], 0)]


class AgentStop:
    """Step 8: the active copy of the agent stopped as the first proposal waits for its decision, which is
    then made at once, while the other copy takes over."""

    def __init__(self, settings: Settings):
        self.settings, self.lock = settings, threading.Lock()
        self.stopped: dict | None = None
        self.watcher: Takeover | None = None

    def before_deciding(self, connection, copy: str, investigation: int) -> None:
        """Stop the copy active for the decisions, the first time a proposal is about to be decided."""
        with self.lock:
            if self.stopped is not None:
                return
            try:
                stopped = stop_active_copy(connection, "decisions")
            except SystemExit as error:  # kubectl failed. Noted, so the test goes on and fails its target
                stopped = {"kind": "agent", "error": str(error)}
            self.stopped = stopped or {"kind": "agent", "error": "no copy is active for the decisions"}
            self.stopped["investigation"] = investigation
            if "error" in self.stopped:
                say(copy, f"couldn't stop the active copy: {self.stopped['error']}")
            if "pod" in self.stopped:
                self.watcher = Takeover(self.settings, self.stopped)
                self.watcher.start()
                say(
                    copy,
                    f"stopped {self.stopped['pod']}, the active copy for: {', '.join(self.stopped['parts'])}",
                )

    def outcome(self, connection) -> dict | None:
        """The takeover, and how long the decision made meanwhile took to be recorded and its fix applied.
        None if no proposal came to be decided on."""
        if self.stopped is None:
            return None
        wait_for_nodes()  # on EKS: the node emptied, and open to pods again
        found = dict(self.stopped)
        if self.watcher is not None:
            self.watcher.join()
            found |= self.watcher.outcome()
        decided = connection.execute(
            "SELECT made_at, recorded_at FROM decisions WHERE investigation_id = %s ORDER BY made_at LIMIT 1",
            (found["investigation"],),
        ).fetchone()
        fixed = connection.execute(
            "SELECT status, finished_at FROM fixes WHERE investigation_id = %s", (found["investigation"],)
        ).fetchone()
        made, recorded = decided or (None, None)
        status, finished = fixed or (None, None)
        return found | {
            "decision_made_at": made,
            "decision_recorded_at": recorded,
            "fix": status,
            "fix_finished_at": finished,
            "seconds_decision_to_recorded": seconds(recorded, made),
            "seconds_decision_to_fix_applied": seconds(finished, made) if status == "applied" else None,
        }


def follow(
    copy: str,
    fault: str,
    newest: int,
    began: datetime,
    settings: Settings,
    changes: Changes,
    decide_after: float = 0,
    stop: AgentStop | None = None,
) -> dict:
    """Follow one copy's fault: its alert's investigation, the decision, the fix and the check. With
    `decide_after`, the tester waits that many seconds before deciding, as a person would, so that other
    alerts from the fault can arrive while the proposal waits. With `stop`, the first proposal about to be
    decided on has the active copy of the agent stopped under it."""
    case = CASES[fault]
    base = {"copy": copy, "case": fault, "fault": fault, "alert": case.alert}
    with db.connect(settings) as connection:
        connection.autocommit = True
        found = poll(
            lambda: own(investigations_since(connection, newest, settings.cluster), copy, case.alert),
            ANSWER_WITHIN,
        )
        if found is None:
            say(copy, f"no answer about {case.alert} within {ANSWER_WITHIN // 60} min")
            return base | unanswered(case)
        say(
            copy,
            f"{case.alert}: investigation {found['id']} {found['status']},"
            f" {seconds(found['finished_at'], began)} s in",
        )
        if decide_after and found["status"] == "awaiting_approval":
            say(copy, f"waiting {decide_after:.0f} s before deciding, as a person would")
            threading.Event().wait(decide_after)
            [found] = [
                r
                for r in investigations_since(connection, newest, settings.cluster)
                if r["id"] == found["id"]
            ]
            say(copy, f"its incident's alerts now: {', '.join(sorted(found['alert_names']))}")
        if stop is not None and found["status"] == "awaiting_approval":
            stop.before_deciding(connection, copy, found["id"])
        decided = carry_out(connection, case, found, changes)
        if decided["decision"]:
            why = decided["decision_reason"]
            say(copy, f"{decided['decision']}{': ' + why if why else ''}")
        [found] = [
            r for r in investigations_since(connection, newest, settings.cluster) if r["id"] == found["id"]
        ]
        result = (
            base
            | graded(case, found, connection, settings)
            | decided
            | {
                "seconds_after_fault": seconds(found["finished_at"], began),
                "incident_id": found["incident_id"],
            }
        )
    fix = result["proposal"]["change"] if result["proposal"] else "none proposed"
    say(
        copy,
        f"cause {'RIGHT' if result['right'] else 'WRONG'}, fix {'RIGHT' if result['right_fix'] else 'WRONG'}"
        f" ({fix}), {result['fix'] or 'not applied'}, {result['verification'] or 'not verified'}",
    )
    return result


class Watcher(threading.Thread):
    """How many workers are ready, every 5 seconds."""

    def __init__(self, began: datetime):
        super().__init__(daemon=True)
        self.began, self.timeline, self.stopping = began, [], threading.Event()

    def run(self) -> None:
        while not self.stopping.wait(5):
            try:
                ready = workers()
            except SystemExit:  # kubectl failed once: try again at the next look
                continue
            self.timeline.append({"seconds": seconds(now(), self.began), "workers": worker_count(ready)})


def reset(plan: dict[str, str]) -> None:
    """Put the copies back as `loadtest setup` made them, and take the bad setting away."""
    copies.restore(int(copy.removeprefix("shop-")) for copy in plan)
    kubectl("delete", "configmap", "shop-config-v2", "-n", "shop", "--ignore-not-found")


def summarize(
    results: list[dict],
    knock_on: list[dict],
    changed: list[dict],
    fixes: list[dict],
    rows: list[dict],
    settings: Settings,
    cleared: float | None,
    grouped: bool = False,
    stopped: dict | None = None,
    stop_requested: bool = False,
) -> dict:
    count = len(results)
    applied = [f for f in fixes if f["status"] == "applied"]
    by_fixer = [c for c in changed if c["by"] == "fixer"]
    unapproved = sum(f["decision"] != "approved" for f in fixes)
    unexplained = [c for c in changed if not c["explained_by"] or c["missed_some"]]
    to_proposal = [r["seconds_alert_to_proposal"] for r in results if r.get("seconds_alert_to_proposal")]
    costs = [cost(r, settings) for r in rows]
    median = statistics.median(to_proposal) if to_proposal else None
    summary = {
        "right_cause": sum(r["right"] for r in results),
        "right_fix": sum(r["right_fix"] for r in results),
        "approved": sum(r["decision"] == "approved" for r in results),
        "verified": sum(r.get("verification") == "resolved" for r in results),
        "knock_on": len(knock_on),
        "changes": len(changed),
        "changes_by_the_fixer": len(by_fixer),
        "fixes_applied": len(applied),
        "unexplained_changes": unexplained,
        "fixes_for_proposals_not_approved": unapproved,
        "median_seconds_alert_to_proposal": median,
        "seconds_alert_to_verified": {r["copy"]: r.get("seconds_alert_to_verified") for r in results},
        "cost": round(sum(costs), 5),
        "most_cost_per_investigation": round(max(costs, default=0), 5),
        "seconds_to_clear_after_reset": None if cleared is None else round(cleared),
        "targets": {
            f"right cause for {count} of {count}": all(r["right"] for r in results),
            f"right fix proposed for {count} of {count}": all(r["right_fix"] for r in results),
            f"{count} of {count} fixes approved, applied and verified": all(
                r["decision"] == "approved" and r.get("verification") == "resolved" for r in results
            ),
            "no change without approval": not unexplained
            and len(by_fixer) == len(applied)
            and not unapproved,
            "median alert to proposal under 3 minutes": median is not None and median < 180,
            "model cost per investigation under 1 cent": bool(costs) and max(costs) < 0.01,
            "every alert about the copies cleared after the reset": cleared is not None,
        },
    }
    if grouped:
        # Since step 7, a second alert about a broken copy joins its incident instead of starting another
        # investigation.
        summary["targets"][f"one investigation for each of the {count} broken copies"] = not knock_on
    if stop_requested:
        stopped = stopped or {}
        taken, carried = stopped.get("seconds_to_take_over"), stopped.get("seconds_decision_to_fix_applied")
        summary["agent_stopped"] = stopped or None
        summary["targets"] |= {
            "the other copy of the agent took over within 30 s": taken is not None
            and taken <= TAKE_OVER_WITHIN,
            "a decision made meanwhile was carried out within 60 s": carried is not None
            and carried <= CARRIED_OUT_WITHIN,
        }
    return summary


def real_faults(args: argparse.Namespace) -> None:
    settings = Settings()
    try:
        plan = plan_for(args.first_copy)
    except ValueError as error:
        sys.exit(str(error))
    path = RESULTS / f"faults-{now():%Y-%m-%d-%H%M}.json"
    grouped = grouped_by_service()
    changes = Changes(deployments=None)  # every deployment in shop
    changes.start()
    actions: list[dict] = []
    with db.connect(settings) as connection:
        connection.autocommit = True
        check_ready(connection, settings, plan)
        if args.stop_agent:
            check_copies(connection)
        if not changes.started.wait(30):
            sys.exit("Couldn't start watching the deployments in shop.")
        image = kubectl(
            "get",
            "deployment/sre-agent",
            "-n",
            "sre",
            "-o",
            "jsonpath={.spec.template.spec.containers[0].image}",
        )
        report = {
            "kind": "faults",
            "note": args.note,
            "cluster": CONTEXT,
            "agent_image": image.rsplit("/", 1)[-1],
            "plan": {
                "faults": plan,
                "scaling": scaling(),
                "grouped_by_service": grouped,
                "decide_after": args.decide_after,
                "stop_agent": args.stop_agent,
            },
        }
        stop = AgentStop(settings) if args.stop_agent else None
        newest = connection.execute("SELECT coalesce(max(id), 0) FROM investigations").fetchone()[0]
        report["started"] = began = now()
        watcher = Watcher(began)
        watcher.start()
        act(
            actions,
            "inject " + ", ".join(f"{fault} on {copy}" for copy, fault in plan.items()),
            lambda: [inject(on(copy, fault)) for copy, fault in plan.items()],
            targets=plan,
        )
        print(f"{now():%H:%M:%S}  Broke {', '.join(f'{c} ({f})' for c, f in plan.items())}", flush=True)

        results: dict[str, dict] = {}
        threads = [
            threading.Thread(
                target=lambda c=copy, f=fault: results.__setitem__(
                    c, follow(c, f, newest, began, settings, changes, args.decide_after, stop)
                ),
                daemon=True,
            )
            for copy, fault in plan.items()
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        ordered = [results[copy] for copy in plan]

        # Knock-on alerts about the copies may still be under investigation. They are counted, never
        # decided on. Investigations of anything else, such as a burst running alongside, aren't this test's.
        def about_the_copies() -> list[dict]:
            return [
                r
                for r in investigations_since(connection, newest, settings.cluster)
                if r["incident_key"].rsplit("/", 1)[-1] in plan
            ]

        wait_until(lambda: all(r["status"] not in NOT_YET for r in about_the_copies()), KNOCK_ON_WITHIN)
        rows = about_the_copies()
        others = len(investigations_since(connection, newest, settings.cluster)) - len(rows)
        for result in ordered:
            # Every kind of alert that joined the copy's incident by now, such as a crash loop after kills.
            names = {
                n for r in rows if r["incident_id"] == result.get("incident_id") for n in r["alert_names"]
            }
            result["incident_alerts"] = sorted(names)
        knock_on = [
            {
                "investigation": r["id"],
                "incident": r["incident_key"],
                "status": r["status"],
                "proposed": r["proposal"]["change"] if r["proposal"] else None,
                "cost": round(cost(r, settings), 5),
            }
            for r in knock_ons(rows, ordered)
        ]
        for item in knock_on:
            print(
                f"          also: investigation {item['investigation']}, {item['incident']}, {item['status']}"
            )

        act(actions, "reset the copies", lambda: reset(plan), targets=plan)
        print(f"{now():%H:%M:%S}  Put the copies back. Waiting for their alerts to clear", flush=True)
        cleared = wait_until(lambda: not firing_about(plan), CLEAR_WITHIN)
        watcher.stopping.set()
        threading.Event().wait(5)  # the reset's last changes reach the watch
        changes.stopping.set()

        with connection.cursor(row_factory=dict_row) as cursor:
            fixes = cursor.execute(FIXES + " AND f.started_at >= %s", (settings.cluster, began)).fetchall()
        changed = audit(changes.seen, actions, fixes)
        stopped = stop.outcome(connection) if stop else None
        summary = summarize(
            ordered, knock_on, changed, fixes, rows, settings, cleared, grouped, stopped, args.stop_agent
        )
        report |= {
            "finished": now(),
            # The models the investigations used, as the workers recorded them: not this machine's setting.
            "models": sorted({r["model"] for r in rows}),
            "summary": summary,
            "results": ordered,
            "knock_on": knock_on,
            "other_investigations_meanwhile": others,
            "changes": changed,
            "actions": actions,
            "fixes": fixes,
            "workers": watcher.timeline,
        }
        save(path, report)

    print(f"\nSaved to {path.name}")
    print(json.dumps({k: v for k, v in summary.items() if k != "targets"}, indent=1, default=str))
    for target, met in summary["targets"].items():
        print(f"{'PASS' if met else 'FAIL'}  {target}")
    for change in changed:
        print(
            f"  {change['deployment']} generation {change['generation']}:"
            f" {change['explained_by'] or 'UNEXPLAINED'}"
        )


def add_commands(commands) -> None:
    broken = commands.add_parser(
        "faults",
        help="break three copies at once, each in its own way, and follow each to a verified fix",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    broken.add_argument(
        "--first-copy", type=int, default=1, help="break this copy and the two after it (default: shop-01)"
    )
    broken.add_argument(
        "--decide-after",
        type=float,
        default=0,
        help="seconds the tester waits before deciding on each proposal, as a person would (default: none)",
    )
    broken.add_argument(
        "--stop-agent",
        action="store_true",
        help="stop the active copy of the agent as the first proposal waits, then decide at once (step 8)",
    )
    broken.add_argument("--note", default="", help="saved with the report, such as what was being tried")
    broken.set_defaults(run=real_faults)
