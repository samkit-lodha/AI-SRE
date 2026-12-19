"""Drills for the alerts about the agent itself (docs/scale.md, step 4).

Each drill breaks one thing on purpose, then waits until the alerts about it reach the people who look
after the agent. Locally those people are a stand-in inbox in the cluster (deploy/local/inbox.yaml).
Then the drill puts everything back, waits until those alerts clear, and checks that none of them became
an incident. Alerts about the agent go to people, never to the agent, because an agent that is broken
can't be relied on to report itself (section 15, A4).

    uv run loadtest drill work-stopped       stop the workers, break the relay, then send an alert:
                                             AgentNoWorker, AgentRelayBehind and AgentWorkWaiting
    uv run loadtest drill fixer-stopped      stop the fixer: AgentFixerDown
    uv run loadtest drill fix-waiting        stop the fixer, then approve a drill's fix that waits for
                                             it: AgentFixerDown and AgentFixWaiting. Once the fixer
                                             is back it refuses the fix, as no alert is about it
    uv run loadtest drill agent-stopped      stop the agent: AgentNotReporting
    uv run loadtest drill bedrock-throttled  a worker on this machine investigates three alerts, and a
                                             stand-in for Bedrock turns every request away:
                                             AgentModelThrottled (kind only)
    uv run loadtest panels                   check that every panel of the dashboard has data

Nothing here calls the real Bedrock, so the drills cost nothing. The alerts a drill sends end before the
workers come back, so their investigations are skipped, not run. Each drill saves a report in
evals/results. Like the load test, the drills need `make connect`.
"""

import argparse
import contextlib
import json
import math
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from faults.cli import CONTEXT, kubectl
from loadtest import copies
from loadtest.run import KINDS, RESULTS, Planned, alert, end, labels, now, post, seconds
from sre_agent import db
from sre_agent.settings import Settings

# The stand-in inbox's list of what Alertmanager sent it, read through the Kubernetes API.
INBOX = "/api/v1/namespaces/monitoring/services/http:alert-inbox:80/proxy/alerts"
# The alert rules in deploy/local/agent/agent-alerts.yaml.
AGENT_ALERTS = (
    "AgentWorkWaiting",
    "AgentNoWorker",
    "AgentModelThrottled",
    "AgentRelayBehind",
    "AgentFixerDown",
    "AgentFixWaiting",
    "AgentNotReporting",
)
# Each alert about the agent must reach people within this long (docs/scale.md, section 6)...
FIRE_WITHIN = 300
# ...counted from when its condition can first be true. Some conditions take time by their own
# definition: work waiting more than 5 minutes, work unsent for more than a minute, Bedrock turning
# requests away for 5 minutes, an approved fix waiting more than 2 minutes. The others can be true as soon
# as the fault begins.
WAITS = {"AgentWorkWaiting": 300, "AgentRelayBehind": 60, "AgentModelThrottled": 300, "AgentFixWaiting": 120}
POLL_SECONDS = 5
SHOW_EVERY = 30
# The alerts about the shop that a drill sends fire this long at most, unless the drill ends them first.
FIRE = timedelta(minutes=30)
# A queue the relay can't send to: the kind cluster has no AWS credentials. 111122223333 is the example
# account number used in AWS's own documentation, not a real account.
UNREACHABLE_QUEUE = "https://sqs.ap-southeast-2.amazonaws.com/111122223333/drill-unreachable"
LOCAL_WORKER = "drill-local-worker"
# The fix-waiting drill's own alert and fix. It is about a service that no alert in the cluster is about,
# in a namespace of its own, so once the fixer runs again it refuses the fix and nothing is changed.
DRILL_LABELS = {
    "alertname": "DrillFixWaiting",
    "namespace": "drill",
    "service": "drill",
    "severity": "warning",
}
DRILL_FIX = {
    "action": "scale",
    "service": "drill",
    "replicas": 2,
    "change": "Nothing: a drill's fix, which the fixer refuses",
    "reason": "A drill of the alert AgentFixWaiting",
    "expected": "The fixer refuses it once it runs again",
    "before": {"revision": 1, "replicas": 2, "memory_limit": "64Mi"},
}


@dataclass
class Scene:
    """A drill in progress: what it changed, and how to put each change back, latest first."""

    settings: Settings
    connection: object
    # When each fault began, by name: "stopped" for a deployment stopped, "sent" for alerts sent.
    faults: dict[str, datetime] = field(default_factory=dict)
    undo: list[tuple[str, Callable[[], None]]] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)  # incidents the drill's alerts open
    stand_in: "StandInBedrock | None" = None


@dataclass(frozen=True)
class Drill:
    about: str
    # Each alert the drill should set off, and the fault its time is counted from.
    expected: dict[str, str]
    start: Callable[[Scene], None]
    kind_only: bool = False


# Changes a drill makes, each recording how to undo it.


def pods(name: str) -> list[str]:
    return kubectl("get", "pods", "-n", "sre", "-l", f"app={name}", "-o", "name").split()


def wait_until(check: Callable[[], bool], timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise TimeoutError(f"gave up waiting for {what}")
        time.sleep(2)


def start_deployment(name: str, count: int) -> None:
    kubectl("scale", f"deployment/{name}", "-n", "sre", f"--replicas={count}")
    kubectl("rollout", "status", f"deployment/{name}", "-n", "sre", "--timeout=300s")


def stop_deployment(scene: Scene, name: str) -> None:
    """Scale a deployment to nothing, as if all its pods had failed."""
    count = int(kubectl("get", f"deployment/{name}", "-n", "sre", "-o", "jsonpath={.spec.replicas}"))
    scene.undo.append((f"start {name} again, {count} pod(s)", lambda: start_deployment(name, count)))
    kubectl("scale", f"deployment/{name}", "-n", "sre", "--replicas=0")
    scene.faults.setdefault("stopped", now())
    print(f"  stopped {name} (it had {count} pod(s))", flush=True)
    wait_until(lambda: not pods(name), 300, f"{name}'s pods to go")


def set_queue(value: str | None) -> None:
    setting = f"SRE_QUEUE_URL={value}" if value else "SRE_QUEUE_URL-"
    kubectl("set", "env", "deployment/sre-agent", "-n", "sre", setting)
    kubectl("rollout", "status", "deployment/sre-agent", "-n", "sre", "--timeout=300s")


def break_relay(scene: Scene) -> None:
    """Give the agent an SQS queue it can't send to, so its relay fails as it would if SQS were down."""
    scene.undo.append(("mend the relay", lambda: set_queue(None)))
    set_queue(UNREACHABLE_QUEUE)
    print("  the agent's relay now sends to a queue it can't reach", flush=True)


def shop_alerts(count: int) -> list[Planned]:
    """A HighErrorRate alert about each of the first `count` copies of the shop."""
    kind = KINDS[0]
    planned = []
    for number in range(1, count + 1):
        copy = copies.name(number)
        found = copies.pods(copy)
        if not found:
            sys.exit(f"{copy} has no pod. Run `uv run loadtest setup` first.")
        planned.append(
            Planned(
                key=f"{kind.name}/shop/{copy}",
                kind=kind,
                copy=copy,
                labels=labels(kind, copy, found[0]),
                annotations={"summary": kind.summary.format(service=copy, pod=found[0]["pod"])},
                at=0,
            )
        )
    return planned


def open_incidents(connection, keys: list[str]) -> int:
    return connection.execute(
        "SELECT count(*) FROM incidents WHERE key = ANY(%s) AND resolved_at IS NULL", (keys,)
    ).fetchone()[0]


def end_alerts(scene: Scene, planned: list[Planned], starts: datetime) -> None:
    """End the alerts, then wait until the agent has closed their incidents: work still queued for a
    closed incident is skipped by the next worker, not investigated."""
    end(scene.settings, planned, {p.key: starts for p in planned})
    keys = [p.key for p in planned]
    wait_until(lambda: not open_incidents(scene.connection, keys), 180, "the drill's incidents to close")


def send_alerts(scene: Scene, count: int) -> None:
    planned = shop_alerts(count)
    starts = now()
    post(scene.settings, [alert(p, starts, starts + FIRE) for p in planned])
    scene.faults["sent"] = starts
    scene.keys = [p.key for p in planned]
    scene.undo.append(("end the drill's alerts", lambda: end_alerts(scene, planned, starts)))
    print(f"  sent {count} alert(s) about the shop: {', '.join(p.copy for p in planned)}", flush=True)


# A worker on this machine, and a stand-in for Bedrock that turns it away.


class StandInBedrock:
    """Stands in for Bedrock on this machine, and turns every request away as Bedrock does when the
    account is over its limit."""

    def __init__(self):
        self.requests = 0
        stand_in, lock = self, threading.Lock()

        class TurnAway(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                with lock:
                    stand_in.requests += 1
                body = json.dumps({"message": "Too many requests, please wait before trying again."}).encode()
                self.send_response(429)
                self.send_header("x-amzn-ErrorType", "ThrottlingException")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TurnAway)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@contextlib.contextmanager
def bedrock_at(url: str):
    """Send this program's Bedrock requests to `url`, signed with made-up credentials. The real Bedrock
    key is kept out: the model module would otherwise load it from .env."""
    from sre_agent import model

    names = (
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_PROFILE",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_ENDPOINT_URL_BEDROCK_RUNTIME",
    )
    saved, loader = {name: os.environ.get(name) for name in names}, model.load_dotenv
    model.load_dotenv = lambda: None
    for name in ("AWS_BEARER_TOKEN_BEDROCK", "AWS_PROFILE", "AWS_SESSION_TOKEN"):
        os.environ.pop(name, None)
    os.environ.update(
        {
            "AWS_REGION": "ap-southeast-2",
            "AWS_ACCESS_KEY_ID": "not-a-key",
            "AWS_SECRET_ACCESS_KEY": "not-a-key",
            "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": url,
        }
    )
    try:
        yield
    finally:
        model.load_dotenv = loader
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class LocalWorker:
    """The worker's own code, run on this machine, with its Bedrock requests sent to the stand-in."""

    def __init__(self, settings: Settings, bedrock_url: str):
        self.settings = settings.model_copy(update={"worker_name": LOCAL_WORKER})
        self.url = bedrock_url
        self.stopping = threading.Event()
        self.thread: threading.Thread | None = None
        self.environment = contextlib.ExitStack()

    def start(self) -> None:
        import logging

        from sre_agent import outbox, worker  # importing the worker sets up logging

        logging.getLogger("botocore").setLevel(logging.WARNING)
        self.environment.enter_context(bedrock_at(self.url))
        self.thread = threading.Thread(
            target=worker.work, args=(self.settings, self.stopping, outbox.NoQueue()), daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        """Ask it to stop, and wait while it finishes what it is doing, as a worker's pod would."""
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(timeout=self.settings.max_seconds + 45)
        self.environment.close()


# The drills.


def work_stopped(scene: Scene) -> None:
    stop_deployment(scene, "sre-worker")
    break_relay(scene)
    send_alerts(scene, 1)


def fixer_stopped(scene: Scene) -> None:
    stop_deployment(scene, "sre-fixer")


def plant_fix(connection, cluster: str, what: str):
    """Record a fix that only a drill proposes, for `cluster`: an incident about a service no alert is
    about, and a finished investigation whose fix waits for a decision. No model is called. Returns the
    drill's alert and the investigation's number."""
    from sre_agent import store
    from sre_agent.agent import Investigation
    from sre_agent.alerts import Alert
    from sre_agent.diagnosis import Diagnosis

    alert = Alert(f"drill-{what}-{now():%Y%m%d%H%M%S}", DRILL_LABELS, {}, now(), cluster)
    with connection.transaction():
        incident_id, _ = store.open_incident(connection, alert, by_service=True)
        investigation_id = store.start_manual(connection, incident_id, "drill")
    diagnosis = Diagnosis(
        outcome="diagnosed", root_cause="A drill: nothing is wrong.", confidence="high", evidence=[]
    )
    store.finish(
        connection, investigation_id, Investigation(diagnosis, [], [], 0, 0, 0.0, proposal=DRILL_FIX)
    )
    return alert, investigation_id


def posted_fix(custom, investigation_id: int) -> str:
    """Wait until the agent posts the investigation's fix in the cluster. Returns its fingerprint, which a
    decision on it names."""
    from sre_agent import decisions

    def posted() -> dict | None:
        return next((p for p in decisions.proposals(custom) if p["investigation"] == investigation_id), None)

    wait_until(lambda: posted() is not None, 60, f"the agent to post investigation-{investigation_id}")
    return decisions.fingerprint(json.loads(posted()["proposal"]))


def approve_drill_fix(scene: Scene, planted: dict) -> None:
    """Record a fix that only this drill proposes, wait until the agent posts it, then approve it in the
    cluster as whoever runs the drill, as `sre approve` would."""
    from sre_agent import cli, decisions

    settings, connection = scene.settings, scene.connection
    alert, investigation_id = plant_fix(connection, settings.cluster, "fix-waiting")
    planted.update(alert=alert, investigation=investigation_id)
    scene.keys = [
        connection.execute(
            "SELECT i.key FROM incidents i JOIN investigations v ON v.incident_id = i.id WHERE v.id = %s",
            (investigation_id,),
        ).fetchone()[0]
    ]
    person = cli.signed_in(settings)
    shown = posted_fix(person.custom, investigation_id)
    made = decisions.make(person.custom, "approve", person.name, investigation_id, proposal=shown)
    answer = decisions.wait_for_answer(person.custom, made)
    if answer is None or answer[0] != "recorded":
        raise RuntimeError(f"the agent didn't record the drill's approval: {answer}")
    scene.faults["approved"] = now()
    planted["approved"] = True
    print(f"  {person.name} approved the drill's fix, investigation {investigation_id}", flush=True)


def close_drill_fix(scene: Scene, planted: dict) -> None:
    """Once the fixer runs again and the agent has read back its refusal, clear the drill's alert, which
    closes its incident."""
    from sre_agent import store

    if not planted:
        return
    if planted.get("approved"):

        def refused() -> bool:
            row = scene.connection.execute(
                "SELECT status FROM fixes WHERE investigation_id = %s", (planted["investigation"],)
            ).fetchone()
            return row is not None

        wait_until(refused, 180, "the fixer to refuse the drill's fix")
        status, reason = scene.connection.execute(
            "SELECT status, reason FROM fixes WHERE investigation_id = %s", (planted["investigation"],)
        ).fetchone()
        print(f"  the fixer's result for the drill's fix: {status}: {reason}", flush=True)
    store.resolve_alert(scene.connection, planted["alert"].fingerprint, planted["alert"].cluster)


def fix_waiting(scene: Scene) -> None:
    planted: dict = {}
    # Put back last: the fixer has to be running again first.
    scene.undo.append(
        ("close the drill's incident once its fix is refused", lambda: close_drill_fix(scene, planted))
    )
    stop_deployment(scene, "sre-fixer")
    approve_drill_fix(scene, planted)


def agent_stopped(scene: Scene) -> None:
    stop_deployment(scene, "sre-agent")


def bedrock_throttled(scene: Scene) -> None:
    stop_deployment(scene, "sre-worker")  # so that no alert reaches the real Bedrock
    scene.stand_in = stand_in = StandInBedrock()
    scene.undo.append(("stop the stand-in for Bedrock", stand_in.close))
    local = LocalWorker(scene.settings, stand_in.url)
    scene.undo.append(("stop the worker on this machine", local.stop))
    local.start()
    print(f"  a worker on this machine sends its Bedrock requests to {stand_in.url}", flush=True)
    # Each incident is queued again at most 10 times after Bedrock turns it away (store.MAX_THROTTLED),
    # and the worker waits 20 s after each. Three incidents keep it turned away for over 10 minutes.
    send_alerts(scene, 3)


DRILLS = {
    "work-stopped": Drill(
        "No worker runs and the relay can't reach SQS, so an alert's investigation waits.",
        {"AgentNoWorker": "stopped", "AgentRelayBehind": "sent", "AgentWorkWaiting": "sent"},
        work_stopped,
    ),
    "fixer-stopped": Drill("The fixer isn't running.", {"AgentFixerDown": "stopped"}, fixer_stopped),
    "fix-waiting": Drill(
        "The fixer isn't running, and a fix approved meanwhile waits for it.",
        {"AgentFixerDown": "stopped", "AgentFixWaiting": "approved"},
        fix_waiting,
    ),
    "agent-stopped": Drill(
        "The agent isn't running, so nothing receives alerts.",
        {"AgentNotReporting": "stopped"},
        agent_stopped,
    ),
    "bedrock-throttled": Drill(
        "Bedrock turns every request away, as when the account is over its limit.",
        {"AgentModelThrottled": "sent"},
        bedrock_throttled,
        kind_only=True,
    ),
}


# Watching for the alerts.


def inbox() -> list[dict]:
    return json.loads(kubectl("get", "--raw", INBOX))


def when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def arrivals(entries: list[dict], since: datetime) -> dict[str, dict]:
    """For each alert about the agent: when it first reached the inbox firing, at or after `since`, and
    when it next reached it resolved."""
    found: dict[str, dict] = {}
    for entry in sorted(entries, key=lambda e: e["received"]):
        name, received = entry["labels"].get("alertname"), when(entry["received"])
        if name not in AGENT_ALERTS or received < since:
            continue
        seen = found.get(name)
        if entry["status"] == "firing" and seen is None:
            found[name] = {"fired_at": received, "resolved_at": None, "summary": entry.get("summary")}
        elif entry["status"] == "resolved" and seen is not None and seen["resolved_at"] is None:
            seen["resolved_at"] = received
    return found


def prometheus_alerts(settings: Settings) -> dict[str, dict]:
    """The alerts about the agent that Prometheus holds now, pending or firing."""
    answer = httpx.get(f"{settings.prometheus_url}/api/v1/alerts", timeout=10).json()
    return {
        a["labels"]["alertname"]: a
        for a in answer["data"]["alerts"]
        if a["labels"].get("namespace") == "sre" and a["labels"].get("alertname") in AGENT_ALERTS
    }


def watch(scene: Scene, began: datetime, until: Callable[[dict], bool], timeout: float, what: str) -> dict:
    """Read the inbox until `until` holds for what has arrived, or the time is up. Returns what arrived,
    with when Prometheus first saw each alert's condition true ("active_at")."""
    deadline, shown, active, entries = time.monotonic() + timeout, 0.0, {}, []
    while True:
        try:
            entries = inbox()
        except SystemExit as error:  # kubectl's failures arrive as SystemExit. Try again next time.
            print(f"  could not read the inbox: {error}", flush=True)
        found = arrivals(entries, began)
        with contextlib.suppress(httpx.HTTPError, KeyError, ValueError):
            for name, held in prometheus_alerts(scene.settings).items():
                active.setdefault(name, {"active_at": when(held["activeAt"]), "state": held["state"]})
                active[name]["state"] = held["state"]
        for name, seen in found.items():
            if name in active:
                seen["active_at"] = active[name]["active_at"]
        done = until(found)
        if time.monotonic() - shown >= SHOW_EVERY or done:
            shown = time.monotonic()
            fired = [n for n, s in found.items() if s["resolved_at"] is None]
            cleared = [n for n, s in found.items() if s["resolved_at"] is not None]
            pending = [n for n, a in active.items() if a["state"] == "pending"]
            print(
                f"  {seconds(now(), began):>6.0f} s  firing: {', '.join(fired) or '-'}"
                f"  cleared: {', '.join(cleared) or '-'}  pending: {', '.join(pending) or '-'}",
                flush=True,
            )
        if done:
            return found
        if time.monotonic() > deadline:
            print(f"  gave up waiting for {what}", flush=True)
            return found
        time.sleep(POLL_SECONDS)


def put_back(scene: Scene) -> list[str]:
    """Undo every change, latest first. A step that fails doesn't stop the others. Returns the errors."""
    errors = []
    for what, step in reversed(scene.undo):
        print(f"  putting back: {what}", flush=True)
        try:
            step()
        except (Exception, SystemExit) as error:  # kubectl's failures arrive as SystemExit
            errors.append(f"{what}: {error}")
            print(f"  could not {what}: {error}", flush=True)
    scene.undo.clear()
    return errors


def incidents_about_agent(connection, after: int) -> list[str]:
    """Incidents opened since the drill began for an alert about the agent. There should be none."""
    return [
        key
        for (key,) in connection.execute(
            "SELECT key FROM incidents WHERE id > %s"
            " AND (split_part(key, '/', 1) = ANY(%s) OR split_part(key, '/', 2) = 'sre')",
            (after, list(AGENT_ALERTS)),
        ).fetchall()
    ]


def timings(name: str, seen: dict, fault_at: datetime | None, restored_at: datetime) -> dict:
    """How long the alert took to reach people after its fault began, and after its condition could
    first be true; and how long it took to clear once things were put back."""
    condition_at = fault_at + timedelta(seconds=WAITS.get(name, 0)) if fault_at else None
    return {
        "summary": seen.get("summary"),
        "fault_at": fault_at,
        "condition_from": condition_at,
        "active_at": seen.get("active_at"),
        "fired_at": seen.get("fired_at"),
        "resolved_at": seen.get("resolved_at"),
        "seconds_after_fault": seconds(seen.get("fired_at"), fault_at),
        "seconds_after_condition": seconds(seen.get("fired_at"), condition_at),
        "seconds_to_clear": seconds(seen.get("resolved_at"), restored_at),
    }


def targets(expected: dict[str, str], alerts: dict[str, dict], incidents: list[str]) -> dict[str, bool]:
    met = {}
    for name in expected:
        late = alerts.get(name, {}).get("seconds_after_condition")
        met[f"{name} reached people within 5 minutes of its condition"] = (
            late is not None and late <= FIRE_WITHIN
        )
        met[f"{name} cleared once things were put back"] = alerts.get(name, {}).get("resolved_at") is not None
    met["no alert about the agent became an incident"] = not incidents
    return met


def check_ready(scene: Scene, chosen: Drill) -> None:
    """Refuse to start a drill whose results couldn't be read cleanly."""
    if chosen.kind_only and not CONTEXT.startswith("kind-"):
        sys.exit("This drill runs a worker on this machine, so it is for the kind cluster only.")
    try:
        inbox()
    except SystemExit:
        sys.exit("The alert inbox can't be reached. Run `make agent`.")
    if firing := [n for n, a in prometheus_alerts(scene.settings).items() if a["state"] == "firing"]:
        sys.exit(f"Alerts about the agent are firing already: {', '.join(firing)}. Wait until they clear.")
    if busy := scene.connection.execute(
        "SELECT count(*) FROM investigations WHERE status IN ('queued', 'running')"
    ).fetchone()[0]:
        sys.exit(f"The agent has {busy} investigation(s) queued or running. Wait until it has none.")
    keys = [f"{KINDS[0].name}/shop/{copies.name(n)}" for n in range(1, 4)]
    if open_incidents(scene.connection, keys):
        sys.exit("Alerts from an earlier drill or burst are still open. Run `uv run loadtest clean`.")


def drill(args: argparse.Namespace) -> None:
    chosen = DRILLS[args.name]
    settings = Settings()
    path = RESULTS / f"drill-{args.name}-{now():%Y-%m-%d-%H%M}.json"
    with db.connect(settings) as connection:
        connection.autocommit = True
        scene = Scene(settings, connection)
        check_ready(scene, chosen)
        after = connection.execute("SELECT coalesce(max(id), 0) FROM incidents").fetchone()[0]
        began = now()
        print(f"Drill {args.name}: {chosen.about}  {began:%H:%M:%S} UTC", flush=True)
        print(f"  expecting: {', '.join(chosen.expected)}", flush=True)
        errors: list[str] = []
        try:
            chosen.start(scene)
            watch(
                scene,
                began,
                lambda found: all(name in found for name in chosen.expected),
                args.timeout_minutes * 60,
                "the alerts to fire",
            )
        finally:
            errors = put_back(scene)
            restored_at = now()
        turned_away = scene.stand_in.requests if scene.stand_in else None
        print(f"Put back at {restored_at:%H:%M:%S} UTC. Waiting for the alerts to clear.", flush=True)
        found = watch(
            scene,
            began,
            lambda found: all(seen["resolved_at"] for seen in found.values()),
            args.timeout_minutes * 60,
            "the alerts to clear",
        )
        incidents = incidents_about_agent(connection, after)
        skipped = connection.execute(
            "SELECT v.status, count(*) FROM investigations v JOIN incidents i ON i.id = v.incident_id"
            " WHERE i.id > %s AND i.key = ANY(%s) GROUP BY v.status",
            (after, scene.keys),
        ).fetchall()
    alerts = {
        name: timings(name, found.get(name, {}), scene.faults.get(fault), restored_at)
        for name, fault in chosen.expected.items()
    }
    met = targets(chosen.expected, alerts, incidents)
    report = {
        "kind": "drill",
        "drill": args.name,
        "about": chosen.about,
        "cluster": CONTEXT,
        "started": began,
        "faults": scene.faults,
        "restored": restored_at,
        "finished": now(),
        "alerts": alerts,
        "also_fired": sorted(set(found) - set(chosen.expected)),
        "incidents_about_agent": incidents,
        "drill_investigations": dict(skipped),
        "turned_away_by_stand_in": turned_away,
        "errors_putting_back": errors,
        "targets": met,
    }
    path.write_text(json.dumps(report, indent=2, default=str) + "\n")
    print(f"\nSaved to {path.name}")
    for name, seen in alerts.items():
        print(
            f"  {name}: reached people {_s(seen['seconds_after_fault'])} after the fault,"
            f" {_s(seen['seconds_after_condition'])} after its condition; cleared"
            f" {_s(seen['seconds_to_clear'])} after things were put back"
        )
    if report["also_fired"]:
        print(f"  also fired, as a side effect: {', '.join(report['also_fired'])}")
    if turned_away is not None:
        print(f"  the stand-in for Bedrock turned away {turned_away} request(s)")
    for error in errors:
        print(f"  NOT PUT BACK: {error}")
    for check, ok in met.items():
        print(f"{'PASS' if ok else 'FAIL'}  {check}")


def _s(value: float | None) -> str:
    return "never" if value is None else f"{value:.0f} s"


# Does the dashboard show anything?


def finite(series: list[dict]) -> list[float]:
    """The values of a range query's series that can be drawn: Prometheus gives NaN where a ratio or a
    percentile has nothing to work from."""
    values = (float(value) for each in series for _, value in each["values"])
    return [value for value in values if math.isfinite(value)]


def panels(args: argparse.Namespace) -> None:
    """Ask Prometheus every query of the dashboard as deployed, over the last few minutes, and show which
    have something to draw."""
    settings = Settings()
    found = json.loads(kubectl("get", "configmap", "ai-sre-dashboard", "-n", "sre", "-o", "json"))
    board = json.loads(found["data"]["ai-sre-bursts.json"])
    until = now()
    since = until - timedelta(minutes=args.minutes)
    results = []
    for panel in board["panels"]:
        for target in panel.get("targets", []):
            answer = httpx.get(
                f"{settings.prometheus_url}/api/v1/query_range",
                params={
                    "query": target["expr"],
                    "start": since.timestamp(),
                    "end": until.timestamp(),
                    "step": 15,
                },
                timeout=30,
            ).json()
            values = finite(answer["data"]["result"]) if answer.get("status") == "success" else []
            results.append(
                {
                    "panel": panel["title"],
                    "line": target.get("legendFormat") or "",
                    "query": target["expr"],
                    "points": len(values),
                    "max": max(values, default=None),
                    "error": answer.get("error"),
                }
            )
    path = RESULTS / f"panels-{until:%Y-%m-%d-%H%M}.json"
    report = {"kind": "panels", "cluster": CONTEXT, "since": since, "until": until, "queries": results}
    path.write_text(json.dumps(report, indent=2, default=str) + "\n")
    for result in results:
        shown = "" if result["max"] is None else f"  max {result['max']:.4g}"
        line = f" / {result['line']}" if result["line"] else ""
        state = "OK   " if result["points"] else "EMPTY"
        print(f"{state}  {result['panel']}{line}: {result['points']} points{shown}")
    print(
        f"\n{sum(r['points'] > 0 for r in results)} of {len(results)} queries have data. Saved to {path.name}"
    )


def add_commands(commands) -> None:
    drilled = commands.add_parser(
        "drill",
        help="break something on purpose and check that the alerts about the agent reach people",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    drilled.add_argument("name", choices=sorted(DRILLS))
    drilled.add_argument(
        "--timeout-minutes", type=float, default=12, help="give up waiting for the alerts after this"
    )
    drilled.set_defaults(run=drill)
    checked = commands.add_parser("panels", help="check that every query of the dashboard has data")
    checked.add_argument("--minutes", type=float, default=15, help="look back this far")
    checked.set_defaults(run=panels)
