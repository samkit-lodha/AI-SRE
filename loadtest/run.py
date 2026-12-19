"""Load tests (docs/scale.md): a burst of alerts on copies of the sample app, sent through Alertmanager as
real alerts are, while the agent's handling of each one is timed and counted.

    uv run loadtest setup     make the copies, shop-01 to shop-10, each with light traffic
    uv run loadtest burst     send 4 alerts about each copy within a minute, follow every one to its
                              outcome, then end them, and save a report in evals/results
    uv run loadtest clean     end any alerts about the copies still firing, and delete the copies

Nothing is really broken, so every alert is a false alarm: the agent should find no fault and propose
nothing. The alerts have to come through Alertmanager. Every minute the agent asks it what is still
firing and clears the rest, so an alert sent straight to the agent would be cleared unread.

Locally this needs `make connect`. On EKS, as for the test suite: SRE_KUBE_CONTEXT=eks-ai-sre, with
`make aws-connect` running and `source .eks/env` (docs/aws.md).

With two clusters (docs/scale.md, step 10), a burst can also send one critical alert from the other
cluster, which must start within 30 s however many of this cluster's alerts wait:
    --other-cluster ai-sre-2     through that cluster's Alertmanager, at --other-alertmanager
                                 (http://localhost:39093, from `make connect-b`), --other-alert-at
                                 seconds into the burst (10)

A burst can also stop a worker while it runs an investigation, to show that nothing is lost:
    --crash-worker-at 30    kill it at once, as a crash would (on EKS: its pod deleted with 2 s to stop)
    --stop-worker-at 50     ask it to stop, as Kubernetes does when it scales down or replaces a pod
or stop the agent's active copy, or the database (step 8):
    --stop-agent-at 40      delete the active copy's pod; on EKS, empty its node of the agent's pods,
                            as an upgrade of the nodes does, then let the node take pods again
    --stop-database-at 40   stop the database for --database-down-seconds (60); on EKS, reboot it on RDS

    uv run loadtest drill   break something on purpose, and check that the alerts about the agent
                            itself reach people (drills.py)
    uv run loadtest panels  check that every query of the dashboard has data
    uv run loadtest faults  break three copies at once, each in its own way, and follow each one to a
                            verified fix (real_faults.py)
    uv run loadtest approvals  with two clusters, check that someone allowed to approve only in one
                            can't approve the other's fix (approvals.py)
"""

import argparse
import json
import math
import os
import random
import re
import statistics
import subprocess
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path

import boto3
import httpx
import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from faults.cli import CONTEXT, kubectl
from loadtest import copies
from sre_agent import active, db
from sre_agent.alerts import service_from
from sre_agent.settings import Settings

RESULTS = Path(__file__).resolve().parent.parent / "evals" / "results"
PROMETHEUS_NAME = "monitoring/monitoring-kube-prometheus-prometheus"
# Each alert is sent to Alertmanager a second time this long after the first, as Prometheus repeats
# itself. Alertmanager also sends each group of alerts again every 30 s while it changes, so the agent
# gets most alerts several times. Each must still become one incident.
REPEAT_AFTER = 10
POLL_SECONDS = 3
# Alerts are ended this long ago. Alertmanager keeps an alert's later end time unless the new one has
# already passed by its own clock, so an end time of "now" can lose by a few milliseconds and leave the
# alert firing until its first end time. The agent records its own time when an alert ends.
ENDED_AGO = timedelta(seconds=10)
WORKERS = ("sre-agent", "sre-worker")
# A worker takes work in one transaction and the webhook queues it in another, each timed at its start,
# so this much overlap isn't counted as a critical alert left waiting.
SLACK = timedelta(seconds=1)
# What a worker's investigation shows once Bedrock turned it away and it went back in the queue.
REQUEUED = "throttled"
# With KEDA setting how many workers run (step 5), the targets of docs/scale.md, section 6: a second worker
# within a minute of the first alert, and back to one within 10 minutes of the work running out. After
# the last answer, the burst follows the workers until they are back to the fewest, or this long.
SECOND_WORKER_WITHIN = 60
BACK_TO_FEWEST_WITHIN = 600
FOLLOW_SCALE_DOWN_MINUTES = 12


@dataclass(frozen=True)
class Kind:
    """One of the alert rules in deploy/local/alerts.yaml, with the severity it gives."""

    name: str
    severity: str
    summary: str
    reason: str | None = None  # for alerts about a pod: why the pod stopped or waits

    @property
    def about_pod(self) -> bool:
        return self.reason is not None


KINDS = (
    Kind("HighErrorRate", "critical", "{service} is failing 8.4% of requests"),
    Kind("HighLatency", "warning", "{service} p95 latency is 1.62s"),
    Kind("ContainerOOMKilled", "critical", "{pod} was killed for exceeding its memory limit", "OOMKilled"),
    Kind("PodCrashLooping", "critical", "{pod} is crash looping", "CrashLoopBackOff"),
)


@dataclass(frozen=True)
class Planned:
    """One alert of the burst, sent `at` seconds after the burst starts."""

    key: str  # the alert's own problem: its name, namespace and service
    kind: Kind
    copy: str
    labels: dict
    annotations: dict
    at: float

    def incident_key(self, grouped: bool) -> str:
        """The incident the agent opens for it: one per copy when it groups alerts by service, as since
        step 7, or else one per alert."""
        return f"shop/{self.copy}" if grouped else self.key


# How pydantic reads "false" in a setting, which is how the agent's deployment turns grouping off.
OFF = ("false", "0", "no", "off", "f", "n")


def grouped_by_service() -> bool:
    """Whether the agent opens one incident per service, as its deployment sets SRE_GROUP_BY_SERVICE.
    Unset, it does: that's the default."""
    value = kubectl(
        "get",
        "deployment/sre-agent",
        "-n",
        "sre",
        "-o",
        'jsonpath={.spec.template.spec.containers[0].env[?(@.name=="SRE_GROUP_BY_SERVICE")].value}',
    )
    return value.strip().lower() not in OFF


def labels(kind: Kind, copy: str, pod: dict) -> dict:
    """The labels a real alert of this kind carries. An alert about a pod names its service in the
    container label, and the metrics collector in the service label."""
    common = {"alertname": kind.name, "namespace": "shop", "severity": kind.severity}
    common["prometheus"] = PROMETHEUS_NAME
    if not kind.about_pod:
        return common | {"service": copy}
    return common | {
        "pod": pod["pod"],
        "uid": pod["uid"],
        "container": copy,
        "reason": kind.reason,
        "job": "kube-state-metrics",
        "service": "monitoring-kube-state-metrics",
        "endpoint": "http",
    }


def plan(pods: dict[str, dict], seconds: float, seed: int) -> list[Planned]:
    """Every kind of alert about every copy, in a shuffled order, spread evenly over `seconds`.
    `pods` gives one pod of each copy."""
    pairs = [(kind, copy) for copy in sorted(pods) for kind in KINDS]
    random.Random(seed).shuffle(pairs)
    step = seconds / len(pairs)
    return [
        Planned(
            key=f"{kind.name}/shop/{copy}",
            kind=kind,
            copy=copy,
            labels=labels(kind, copy, pods[copy]),
            annotations={"summary": kind.summary.format(service=copy, pod=pods[copy]["pod"])},
            at=round(number * step, 2),
        )
        for number, (kind, copy) in enumerate(pairs)
    ]


def now() -> datetime:
    return datetime.now(UTC)


def post(settings: Settings, alerts: list[dict]) -> None:
    httpx.post(f"{settings.alertmanager_url}/api/v2/alerts", json=alerts, timeout=10).raise_for_status()


def alert(planned: Planned, starts: datetime, ends: datetime) -> dict:
    return {
        "labels": planned.labels,
        "annotations": planned.annotations,
        "startsAt": starts.isoformat(),
        "endsAt": ends.isoformat(),
    }


class Sender(threading.Thread):
    """Sends the burst on time, each alert twice, while the main thread watches. `sent` records when
    each alert was first sent; `error` anything that stopped the sending."""

    def __init__(self, settings: Settings, burst: list[Planned], fire: timedelta):
        super().__init__(daemon=True)
        self.settings, self.burst, self.fire = settings, burst, fire
        self.sent: dict[str, datetime] = {}
        self.error: Exception | None = None

    def run(self) -> None:
        schedule = [(p.at, False, p) for p in self.burst] + [
            (p.at + REPEAT_AFTER, True, p) for p in self.burst
        ]
        schedule.sort(key=lambda item: (item[0], item[1]))
        began = time.monotonic()
        try:
            for at, repeat, planned in schedule:
                time.sleep(max(0.0, began + at - time.monotonic()))
                if not repeat:
                    self.sent[planned.key] = now()
                starts = self.sent[planned.key]
                post(self.settings, [alert(planned, starts, starts + self.fire)])
        except Exception as error:  # reported by the main thread, which then stops
            self.error = error


def end(settings: Settings, burst: list[Planned], sent: dict[str, datetime]) -> None:
    """End the burst's alerts, as Prometheus does once a condition clears."""
    ended = now() - ENDED_AGO
    post(settings, [alert(p, sent[p.key], ended) for p in burst if p.key in sent])


ROWS = (
    "SELECT i.id AS incident, i.key, i.severity, i.received_at,"
    " v.id AS investigation, v.status, v.worker, v.created_at, v.started_at, v.finished_at, v.error,"
    " v.model, v.model_requests, v.throttled_requests, v.input_tokens, v.output_tokens, v.embedding_tokens"
    " FROM incidents i LEFT JOIN investigations v ON v.incident_id = i.id AND v.triggered_by = 'alert'"
    " WHERE i.id > %s AND i.key = ANY(%s) AND i.cluster = %s ORDER BY i.id, v.id"
)


# Each alert of the burst that reached the agent, and the incident it joined.
ARRIVED = (
    "SELECT a.incident_id AS incident, a.labels, a.received_at"
    " FROM alerts a JOIN incidents i ON i.id = a.incident_id"
    " WHERE i.id > %s AND i.key = ANY(%s) AND i.cluster = %s ORDER BY a.id"
)


def read(connection, after_incident: int, keys: list[str], cluster: str) -> list[dict]:
    """The cluster's incidents with these keys, one row for each of their investigations. Another
    cluster's incidents may have the same keys."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(ROWS, (after_incident, keys, cluster)).fetchall()


def read_arrived(connection, after_incident: int, keys: list[str], cluster: str) -> list[dict]:
    """The alerts in those incidents, each named by its own problem, as the burst planned it."""
    with connection.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(ARRIVED, (after_incident, keys, cluster)).fetchall()
    return [
        {
            "key": f"{a['labels']['alertname']}/{a['labels']['namespace']}/{service_from(a['labels'])}",
            "incident": a["incident"],
            "received_at": a["received_at"],
        }
        for a in found
    ]


def _arrived_from(rows: list[dict]) -> list[dict]:
    """Without grouping, each incident is one alert, named by the incident's key."""
    return [{"key": r["key"], "incident": r["incident"], "received_at": r["received_at"]} for r in rows]


def unfinished(rows: list[dict], keys: list[str], arrived: list[dict] | None = None) -> int:
    """Alerts that have no incident yet, or whose incident still has work queued or running. An alert
    Alertmanager hasn't passed on yet is unfinished too: it holds news of a group for up to 30 s."""
    incidents = defaultdict(set)
    for alert in _arrived_from(rows) if arrived is None else arrived:
        incidents[alert["key"]].add(alert["incident"])
    work = defaultdict(list)
    for row in rows:
        work[row["incident"]].append(row)
    return sum(
        not incidents[key]
        or any(
            r["investigation"] is None or r["status"] in ("queued", "running")
            for incident in incidents[key]
            for r in work[incident]
        )
        or not any(work[incident] for incident in incidents[key])
        for key in keys
    )


def workers() -> dict[str, int]:
    """The ready pods of each program that runs investigations. Until the worker has a deployment of
    its own (step 3 of docs/scale.md), it is a thread of the agent: one. A pod that is stopping isn't
    counted."""
    found = json.loads(kubectl("get", "deployments", "-n", "sre", "-o", "json"))["items"]
    return {
        d["metadata"]["name"]: d["status"].get("readyReplicas", 0)
        for d in found
        if d["metadata"]["name"] in WORKERS
    }


def busy_worker(rows: list[dict]) -> dict | None:
    """The investigation of the burst that started last of those running now, and so the worker running
    it. The latest, so that a stop or a crash lands early in it, not as it ends."""
    running = [r for r in rows if r["status"] == "running" and r["worker"]]
    return max(running, key=lambda r: r["started_at"], default=None)


def on_eks() -> bool:
    """Whether the test runs against EKS, where a few drills work differently (docs/scale.md, step 11)."""
    return CONTEXT.startswith("eks-")


def crash(pod: str) -> None:
    """Kill a worker at once, as a crash would: its process gets no warning and cleans nothing up.
    Kubernetes then starts it again in the same pod. On kind, the signal is sent from the node, which is a
    Docker container of the same name.

    An EKS node can't be reached that way, so there the pod is deleted with no time to stop. Kubernetes
    asks the process to stop and kills it 2 seconds later, its shortest notice: far too soon to finish an
    investigation, which takes 10 seconds or more. Its replacement is a new pod."""
    if on_eks():
        kubectl("delete", "pod", pod, "-n", "sre", "--grace-period=0", "--force", "--wait=false")
        return
    found = json.loads(kubectl("get", "pod", pod, "-n", "sre", "-o", "json"))
    node, container = found["spec"]["nodeName"], found["spec"]["containers"][0]["name"]
    script = (
        f"id=$(crictl ps -q --name '^{container}$' --label io.kubernetes.pod.name={pod})"
        ' && kill -9 "$(crictl inspect --output go-template --template "{{.info.pid}}" "$id")"'
    )
    subprocess.run(["docker", "exec", node, "sh", "-c", script], check=True, capture_output=True, text=True)


def stop(pod: str) -> None:
    """Ask a worker to stop, as Kubernetes does when it scales down or replaces a pod."""
    kubectl("delete", "pod", pod, "-n", "sre", "--wait=false")


DISRUPTIONS = {"crash": crash, "stop": stop}
# The target each kind of disruption is checked against.
EXPECTED = {
    "crash": "a crashed worker's investigation is failed and tried again",
    "stop": "a stopped worker finishes its investigation first",
    "agent": "the other copy of the agent takes over within 30 s",
    "database": "work resumes within 3 minutes of the database's return, and interrupted work is tried again",
}
# Step 8's targets (docs/scale.md, section 6).
TAKE_OVER_WITHIN = 30
RESUME_WITHIN = 180


# On EKS the active copy is stopped by emptying its node, as an upgrade of the nodes does (docs/scale.md,
# step 11). Only the agent's own pods are taken off it. Monitoring stays: Alertmanager has one copy, and
# would lose the alerts it holds. So does the database tunnel, which carries this test's own connection.
AGENT_PODS = "app in (sre-agent,sre-worker,sre-fixer)"
# Workers get 240 s to finish an investigation before they go (deploy/local/agent/worker.yaml).
EMPTY_WITHIN = "300s"
# The threads emptying nodes. Python waits for them before it exits, even after an error, so a node is
# never left closed to new pods.
emptying: list[threading.Thread] = []


def stop_active_copy(connection, part: str | None = None) -> dict | None:
    """Stop the copy of the agent that is active for `part`, or else the one active for the most parts.
    Every part it held moves to the other copy. None if no copy is active.

    On kind its pod is deleted, as Kubernetes deletes a pod it replaces. On EKS its node is emptied of the
    agent's pods, in the background: the node takes no new pods, and each of the agent's pods there is
    asked to stop and given its full time, workers included. The disruption budget keeps one copy of the
    agent running throughout (deploy/local/agent/agent.yaml)."""
    holding = {p: holder.split("/")[0] for p, holder in active.holders(connection).items()}
    if part is not None:
        pod = holding.get(part)
    else:
        pods = list(holding.values())
        pod = max(sorted(set(pods)), key=pods.count, default=None)
    if pod is None:
        return None
    stopped = {"kind": "agent", "pod": pod, "parts": sorted(p for p, by in holding.items() if by == pod)}
    if not on_eks():
        kubectl("delete", "pod", pod, "-n", "sre", "--wait=false")
        return {**stopped, "at": now()}
    node = kubectl("get", "pod", pod, "-n", "sre", "-o", "jsonpath={.spec.nodeName}")
    # The report names the node by its EC2 instance, as the AWS console does. Its name holds its address.
    provider = kubectl("get", "node", node, "-o", "jsonpath={.spec.providerID}")
    stopped |= {"at": now(), "node": provider.rsplit("/", 1)[-1]}
    emptying.append(threading.Thread(target=empty_node, args=(node, stopped)))
    emptying[-1].start()
    return stopped


def empty_node(node: str, record: dict) -> None:
    """Empty `node` of the agent's pods, then let it take pods again, noting the times in `record`. By then
    their replacements are running on the other node: it was closed to them while they started. Errors
    are noted with the node named by its instance, as everywhere in the report."""
    try:
        kubectl(
            "drain",
            node,
            f"--pod-selector={AGENT_PODS}",
            "--ignore-daemonsets",
            "--delete-emptydir-data",
            f"--timeout={EMPTY_WITHIN}",
        )
        record["emptied_at"] = now()
    except SystemExit as error:  # kubectl failed: reported, and the run fails its target
        record["error"] = str(error).replace(node, record["node"])
    finally:
        try:
            kubectl("uncordon", node)
            record["reopened_at"] = now()
        except SystemExit as error:
            record["error_reopening"] = str(error).replace(node, record["node"])
            print(f"The node is still closed to new pods. Run: kubectl uncordon {node}", file=sys.stderr)


def wait_for_nodes() -> None:
    """Wait until every node being emptied is done, and open to pods again."""
    for thread in emptying:
        thread.join()


class Takeover(threading.Thread):
    """Watches, on a connection of its own, until every part the stopped copy held is held by another pod.
    `at` is when that was first seen, None if not within `seconds`."""

    def __init__(self, settings: Settings, stopped: dict, seconds: float = 120):
        super().__init__(daemon=True)
        self.settings, self.stopped, self.seconds = settings, stopped, seconds
        self.at: datetime | None = None
        self.by: list[str] = []

    def run(self) -> None:
        deadline = time.monotonic() + self.seconds
        pod, parts = self.stopped["pod"], self.stopped["parts"]
        while time.monotonic() < deadline:
            try:
                with db.connect(self.settings) as connection:
                    connection.autocommit = True
                    while time.monotonic() < deadline:
                        holding = active.holders(connection)
                        if all(p in holding and holding[p].split("/")[0] != pod for p in parts):
                            self.at, self.by = now(), sorted({holding[p].split("/")[0] for p in parts})
                            return
                        time.sleep(0.25)
            except psycopg.OperationalError:
                time.sleep(1)

    def outcome(self) -> dict:
        return {"taken_over_by": self.by, "seconds_to_take_over": seconds(self.at, self.stopped["at"])}


def postgres_pods() -> list[str]:
    return kubectl("get", "pods", "-n", "sre", "-l", "app=postgres", "-o", "name").split()


def restart_database(record: dict, down_seconds: float) -> None:
    """Stop the database, keep it down `down_seconds`, then start it again, noting the times in `record`.
    Its deployment is scaled to none and back, rather than its pod deleted: Kubernetes would start the
    replacement while the old server still stopped, and two servers must never share the data."""
    try:
        kubectl("scale", "deployment/postgres", "-n", "sre", "--replicas=0")
        while postgres_pods():
            time.sleep(0.5)
        record["gone_at"] = now()
        time.sleep(down_seconds)
        record["starting_at"] = now()
        kubectl("scale", "deployment/postgres", "-n", "sre", "--replicas=1")
        kubectl("rollout", "status", "deployment/postgres", "-n", "sre", "--timeout=300s")
        record["ready_at"] = now()
    except SystemExit as error:  # kubectl failed: reported, and the run fails its target
        record["error"] = str(error)


def rds_instance(settings: Settings) -> str | None:
    """The RDS instance the database URL names, the first part of its address, as `ai-sre` in
    ai-sre.<id>.<region>.rds.amazonaws.com. None for the database in the cluster on the Mac."""
    host = conninfo_to_dict(settings.database_url).get("host") or ""
    return host.split(".")[0] if host.endswith(".rds.amazonaws.com") else None


def masked(error: Exception) -> str:
    """An AWS error without the account's number, which a refusal names in the identity it refused."""
    return re.sub(r"\b\d{12}\b", "<account>", str(error))


@cache
def rds():
    """RDS, as the person running the test: `source .eks/env` sets AWS_PROFILE and AWS_REGION."""
    return boto3.client("rds", region_name=os.environ.get("AWS_REGION"))


def rds_status(instance: str) -> str:
    return rds().describe_db_instances(DBInstanceIdentifier=instance)["DBInstances"][0]["DBInstanceStatus"]


def check_rds(instance: str) -> None:
    """Before rebooting the database: signed in to AWS, and the database available."""
    try:
        status = rds_status(instance)
    except (BotoCoreError, ClientError) as error:
        sys.exit(
            f"Can't read the database's state from RDS ({masked(error)}). Run `source .eks/env`, and sign in"
            " to AWS again if the session has expired."
        )
    if status != "available":
        sys.exit(f"RDS shows the database as {status}, not available: wait until it is.")


# An RDS reboot takes a minute or two. Past this, it's reported as stuck.
REBOOT_WITHIN = 900


def reboot_rds(record: dict, instance: str) -> None:
    """Reboot the database on RDS, as AWS does for some maintenance, noting in `record` when the reboot was
    asked for (gone_at) and when RDS called the database available again (ready_at). Its server's own start
    time, read once it's back, says when it took connections again (database_back). The first state read
    after the reboot may still be the old one, so available counts only after RDS has shown another."""
    try:
        rds().reboot_db_instance(DBInstanceIdentifier=instance)
        record["gone_at"] = now()
        deadline, rebooting, status = time.monotonic() + REBOOT_WITHIN, False, None
        while time.monotonic() < deadline:
            time.sleep(2)
            status = rds_status(instance)
            if status != "available":
                rebooting = True
            elif rebooting:
                record["ready_at"] = now()
                return
        record["error"] = f"RDS still showed the database as {status} after {REBOOT_WITHIN // 60} minutes"
    except (BotoCoreError, ClientError) as error:  # reported, and the run fails its target
        record["error"] = masked(error)


def stop_database(
    rows: list[dict], down_seconds: float, instance: str | None = None
) -> tuple[dict, threading.Thread]:
    """Stop the database in the background, and start it again: on RDS, `instance`, by rebooting it. Returns
    the record of it, with the work under way at the stop, and the thread doing it, which the program waits
    for even if stopped early: the database is never left stopped."""
    record = {
        "kind": "database",
        "at": now(),
        "running": [r["investigation"] for r in rows if r["status"] == "running"],
        "queued": sum(r["status"] == "queued" for r in rows),
    }
    if instance:
        record["rds_instance"] = instance
        restart = threading.Thread(target=reboot_rds, args=(record, instance))
    else:
        record["down_seconds"] = down_seconds
        restart = threading.Thread(target=restart_database, args=(record, down_seconds))
    restart.start()
    return record, restart


def disrupt(kind: str, rows: list[dict], at: float) -> dict | None:
    """Crash or stop the worker of an investigation that is running. None if none is running."""
    running = busy_worker(rows)
    if running is None:
        return None
    DISRUPTIONS[kind](running["worker"])
    return {
        "kind": kind,
        "seconds": at,
        "worker": running["worker"],
        "investigation": running["investigation"],
    }


def tried_again(rows: list[dict], investigation: int) -> tuple[dict, list[int]]:
    """An investigation's row, and the later tries of the same incident."""
    row = next((r for r in rows if r["investigation"] == investigation), {})
    later = [
        r["investigation"]
        for r in rows
        if r["incident"] == row.get("incident") and r["investigation"] > investigation
    ]
    return row, later


# How the housekeeping fails an investigation whose worker stopped (store.recover).
STOPPED_BEFORE_FINISHING = "The worker stopped before finishing"


def database_outcome(disruption: dict, rows: list[dict]) -> dict:
    """After the database came back: when the first investigation started, and whether each one the stop
    interrupted was failed and tried again. Interrupted are those that started before it came back and
    were failed as having lost their worker; one running when the stop was asked for may have finished
    before the database went."""
    back = disruption.get("back_at")
    started = [r["started_at"] for r in rows if r["started_at"] and back and r["started_at"] > back]
    resumed = min(started, default=None)
    cut = [
        r["investigation"]
        for r in rows
        if r["status"] == "failed"
        and STOPPED_BEFORE_FINISHING in (r["error"] or "")
        and back
        and r["started_at"]
        and r["started_at"] < back
    ]
    retried = {investigation: tried_again(rows, investigation)[1] for investigation in cut}
    work_left = bool(disruption["running"] or disruption["queued"])
    resumed_in = seconds(resumed, back)
    return disruption | {
        "seconds_down": seconds(back, disruption.get("gone_at")),
        "resumed_at": resumed,
        "seconds_back_to_work_resumed": resumed_in,
        "interrupted": retried,
        "as_expected": back is not None
        and "error" not in disruption
        and all(retried.values())
        and (not work_left or (resumed_in is not None and resumed_in <= RESUME_WITHIN)),
    }


def interrupted(disruptions: list[dict], rows: list[dict]) -> list[dict]:
    """What became of each disruption. A crashed worker's investigation should be failed and tried
    again; a stopped worker's should be finished by that worker before it goes. A stopped copy of the
    agent should be taken over within TAKE_OVER_WITHIN; after the database, work should resume within
    RESUME_WITHIN."""
    by_id = {r["investigation"]: r for r in rows if r["investigation"] is not None}
    found = []
    for disruption in disruptions:
        if disruption["kind"] == "agent":
            taken = disruption.get("seconds_to_take_over")
            found.append(disruption | {"as_expected": taken is not None and taken <= TAKE_OVER_WITHIN})
            continue
        if disruption["kind"] == "database":
            found.append(database_outcome(disruption, rows))
            continue
        row = by_id.get(disruption["investigation"], {})
        retried = [
            r for r in rows if r["key"] == row.get("key") and r["investigation"] > disruption["investigation"]
        ]
        found.append(
            disruption
            | {
                "key": row.get("key"),
                "status": row.get("status"),
                "error": row.get("error"),
                "retried_as": [r["investigation"] for r in retried],
                "as_expected": (
                    row.get("status") == "failed" and bool(retried)
                    if disruption["kind"] == "crash"
                    else row.get("status") not in (None, "queued", "running", "failed")
                ),
            }
        )
    return found


def scaling() -> dict | None:
    """KEDA's rule for the workers (deploy/local/agent/scaling.yaml): the fewest and the most it runs.
    None if there is no rule, as before step 5, or no KEDA."""
    try:
        found = json.loads(kubectl("get", "scaledobject", "sre-worker", "-n", "sre", "-o", "json"))
    except SystemExit:  # kubectl's failures arrive as SystemExit: not found, or no such kind
        return None
    return {"fewest": found["spec"].get("minReplicaCount", 0), "most": found["spec"].get("maxReplicaCount")}


def scaling_times(timeline: list[dict], first_sent: datetime | None, last_done: datetime | None) -> dict:
    """When KEDA scaled: seconds from the first alert to a second worker being ready, and from the work
    running out (the last answer) to the workers being back to the fewest. None for what wasn't seen."""
    up = next((m["at"] for m in timeline if worker_count(m["workers"]) >= 2), None)
    fewest = min((worker_count(m["workers"]) for m in timeline), default=None)
    down = next(
        (
            m["at"]
            for m in timeline
            if last_done and m["at"] >= last_done and worker_count(m["workers"]) <= (fewest or 1)
        ),
        None,
    )
    return {
        "seconds_to_second_worker": seconds(up, first_sent),
        "seconds_work_done_to_fewest_workers": seconds(down, last_done),
    }


def follow_scale_down(timeline: list[dict], began: datetime, fewest: int, minutes: float) -> None:
    """After the burst, note the workers until KEDA has them back to the fewest, or the time is up."""
    deadline, shown = time.monotonic() + minutes * 60, 0.0
    print(f"Following the workers until they're back to {fewest} (at most {minutes:.0f} min)", flush=True)
    while True:
        at = now()
        moment = {"seconds": seconds(at, began), "at": at, "workers": workers(), "following": True}
        timeline.append(moment)
        count = worker_count(moment["workers"])
        if time.monotonic() - shown >= 30 or count <= fewest:
            shown = time.monotonic()
            print(f"  {moment['seconds']:>6.0f} s  workers {count}", flush=True)
        if count <= fewest or time.monotonic() > deadline:
            return
        time.sleep(5)


def worker_count(ready: dict[str, int]) -> int:
    """How many workers run: the worker's own pods once it has a deployment, else the agent's one."""
    return ready["sre-worker"] if "sre-worker" in ready else ready.get("sre-agent", 0)


def notifications(settings: Settings) -> float | None:
    """How many notifications Alertmanager has sent to the agent so far, by Prometheus's count."""
    query = 'sum(alertmanager_notifications_total{integration="webhook"})'
    try:
        answer = httpx.get(f"{settings.prometheus_url}/api/v1/query", params={"query": query}, timeout=10)
        return float(answer.json()["data"]["result"][0]["value"][1])
    except (httpx.HTTPError, KeyError, IndexError, ValueError):
        return None


def seconds(later: datetime | None, earlier: datetime | None) -> float | None:
    return round((later - earlier).total_seconds(), 1) if later and earlier else None


def percentile(values: list[float], share: float) -> float | None:
    """The value below which `share` of the values lie, by the nearest-rank method."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def cost(row: dict, settings: Settings) -> float:
    """At the prices of the model the investigation used, whatever this machine's settings name."""
    return settings.dollars(
        row.get("model"), row["input_tokens"], row["output_tokens"], row["embedding_tokens"]
    )


def peak_requests_a_minute(rows: list[dict]) -> int:
    """An estimate of the most model requests sent in any one minute: each investigation's requests
    are spread evenly over its own time."""
    spans = [
        (r["started_at"], r["finished_at"], r["model_requests"])
        for r in rows
        if r["started_at"] and r["finished_at"] and r["model_requests"]
    ]
    if not spans:
        return 0
    first, last = min(s for s, _, _ in spans), max(f for _, f, _ in spans)
    peak, window = 0.0, timedelta(minutes=1)
    moment = first
    while moment <= last:
        total = 0.0
        for started, finished, requests in spans:
            length = max((finished - started).total_seconds(), 0.001)
            overlap = (min(finished, moment + window) - max(started, moment)).total_seconds()
            total += requests * max(0.0, overlap) / length
        peak = max(peak, total)
        moment += timedelta(seconds=5)
    return round(peak)


def critical_left_waiting(rows: list[dict]) -> list[dict]:
    """Warnings started while a critical alert's investigation, queued earlier, still waited."""
    first = {}
    for row in rows:
        if row["investigation"] is not None:
            first.setdefault(row["incident"], row)
    critical = [r for r in first.values() if r["severity"] == "critical"]
    found = []
    for warning in (r for r in first.values() if r["severity"] != "critical" and r["started_at"]):
        for waiting in critical:
            queued_before = waiting["created_at"] + SLACK < warning["started_at"]
            if queued_before and (
                waiting["started_at"] is None or waiting["started_at"] > warning["started_at"]
            ):
                found.append({"warning": warning["key"], "critical": waiting["key"]})
    return found


def summarize(
    burst: list[Planned],
    sent: dict[str, datetime],
    rows: list[dict],
    changed: dict[str, list[int]],
    timeline: list[dict],
    settings: Settings,
    disruptions: list[dict] = (),
    requested: list[str] = (),
    scaled_by_keda: bool = False,
    arrived: list[dict] | None = None,
    grouped: bool = False,
) -> tuple[list[dict], dict]:
    """One line per alert of the burst, and the totals checked against the targets of docs/scale.md.

    `rows` are the incidents' investigations; `arrived` says which incident each alert joined. Without it,
    each incident is taken to be one alert, as before step 7. Model requests and cost are counted once per
    investigation, however many alerts it answered. With `grouped`, the agent should have opened one
    incident per copy, and investigated each once."""
    arrived = _arrived_from(rows) if arrived is None else arrived
    joined = defaultdict(list)
    for alert in arrived:
        joined[alert["key"]].append(alert)
    work = defaultdict(list)
    for row in rows:
        work[row["incident"]].append(row)
    unanswered = ("queued", "running", "failed", "skipped", REQUEUED)
    alerts, outcomes_at = [], []
    for planned in burst:
        found = joined.get(planned.key, [])
        incidents = sorted({a["incident"] for a in found})
        attempts = [r for i in incidents for r in work[i] if r["investigation"] is not None]
        final = attempts[-1] if attempts else None
        done = final is not None and final["status"] not in ("queued", "running")
        status = final["status"] if final else "no investigation"
        answered = [r for r in attempts if r["status"] not in unanswered]
        received = min((a["received_at"] for a in found), default=None)
        # An alert that joined after its incident's answer was answered when it arrived.
        outcome_at = max(final["finished_at"], received) if done and final["finished_at"] else None
        if outcome_at:
            outcomes_at.append(outcome_at)
        alerts.append(
            {
                "key": planned.key,
                "severity": planned.kind.severity,
                "sent": sent.get(planned.key),
                "incidents": len(incidents),
                "incident": incidents[0] if incidents else None,
                "attempts": len(attempts),
                "answers": len(answered),
                "investigation": final["investigation"] if final else None,
                "status": status,
                "lost": not done or status in ("failed", "skipped", REQUEUED, "no investigation"),
                "error": final["error"] if final else None,
                "seconds_alert_to_agent": seconds(received, sent.get(planned.key)),
                "seconds_waiting": seconds(attempts[0]["started_at"], attempts[0]["created_at"])
                if attempts
                else None,
                "seconds_investigating": seconds(final["finished_at"], final["started_at"])
                if final
                else None,
                "seconds_alert_to_outcome": seconds(outcome_at, sent.get(planned.key)) if done else None,
                "model_requests": sum(r["model_requests"] or 0 for r in attempts),
                "throttled_requests": sum(r["throttled_requests"] or 0 for r in attempts),
                "cost": round(sum(cost(r, settings) for r in attempts), 6),
            }
        )

    # Each investigation once, however many alerts its incident has.
    investigations = {r["investigation"]: r for r in rows if r["investigation"] is not None}
    burst_incidents = sorted({a["incident"] for a in alerts if a["incident"] is not None})
    per_incident = {i: [r for r in work[i] if r["investigation"] is not None] for i in burst_incidents}
    finished = [a for a in alerts if a["seconds_alert_to_outcome"] is not None]
    to_outcome = [a["seconds_alert_to_outcome"] for a in finished]
    requests = [sum(r["model_requests"] or 0 for r in tries) for tries in per_incident.values() if tries]
    first_sent = min(sent.values()) if sent else None
    last_done = max((r["finished_at"] for r in rows if r["finished_at"]), default=None)
    total_cost = sum(cost(r, settings) for r in investigations.values())
    statuses = defaultdict(int)
    for a in alerts:
        statuses[a["status"]] += 1
    waiting = critical_left_waiting(rows)
    throttle_failures = sum(
        any(word in (r["error"] or "") for word in ("Throttling", "ModelBusy"))
        for r in investigations.values()
        if r["status"] == "failed"
    )
    disrupted = interrupted(list(disruptions), rows)
    counts = [worker_count(moment["workers"]) for moment in timeline]
    scaled = scaling_times(timeline, first_sent, last_done) if scaled_by_keda else {}
    copies_alerted = len({p.copy for p in burst})
    answered_per_incident = {
        i: sum(r["status"] not in unanswered for r in tries) for i, tries in per_incident.items()
    }
    summary = {
        "alerts": len(burst),
        "grouped_by_service": grouped,
        "incidents": len(burst_incidents),
        "investigations": len(investigations),
        "alerts_per_incident": round(len(burst) / len(burst_incidents), 2) if burst_incidents else None,
        "lost": [a["key"] for a in alerts if a["lost"]],
        "investigated_twice": [a["key"] for a in alerts if a["incidents"] > 1 or a["answers"] > 1],
        "outcomes": dict(statuses),
        # The last alert may have joined its incident after the incident's last investigation ended.
        "seconds_first_alert_to_last_outcome": seconds(max(outcomes_at, default=last_done), first_sent),
        "median_seconds_alert_to_outcome": statistics.median(to_outcome) if to_outcome else None,
        "p95_seconds_alert_to_outcome": percentile(to_outcome, 0.95),
        "median_seconds_alert_to_agent": statistics.median(
            [a["seconds_alert_to_agent"] for a in alerts if a["seconds_alert_to_agent"] is not None] or [0]
        ),
        "median_seconds_waiting": statistics.median(
            [a["seconds_waiting"] for a in alerts if a["seconds_waiting"] is not None] or [0]
        ),
        "median_seconds_investigating": statistics.median(
            [a["seconds_investigating"] for a in alerts if a["seconds_investigating"] is not None] or [0]
        ),
        "model_requests_per_investigation": {
            "median": statistics.median(requests) if requests else None,
            "mean": round(statistics.mean(requests), 2) if requests else None,
            "max": max(requests, default=None),
        },
        "estimated_peak_model_requests_a_minute": peak_requests_a_minute(rows),
        "throttled_requests": sum(r["throttled_requests"] or 0 for r in investigations.values()),
        "queued_again_after_throttling": sum(r["status"] == REQUEUED for r in investigations.values()),
        "failed_by_throttling": throttle_failures,
        "workers_seen": sorted({r["worker"] for r in rows if r["worker"]}),
        "interrupted": disrupted,
        "critical_left_waiting": waiting,
        "most_workers": max(counts, default=None),
        **scaled,
        "deployments_changed": changed,
        "cost": round(total_cost, 4),
        "cost_per_alert": round(total_cost / len(burst), 5) if burst else None,
    }
    span = summary["seconds_first_alert_to_last_outcome"]
    median = summary["median_seconds_alert_to_outcome"]
    summary["targets"] = {
        "no alert lost": not summary["lost"],
        "no alert investigated twice": not summary["investigated_twice"],
        "no change to any deployment (nothing was approved)": not changed,
        "every alert answered within 2.5 minutes of the first": span is not None and span < 150,
        "median alert to outcome under 1 minute": median is not None and median < 60,
        "critical alerts first": not waiting,
        "no investigation failed by throttling": throttle_failures == 0,
        "model cost per alert under 1 cent": summary["cost_per_alert"] is not None
        and summary["cost_per_alert"] < 0.01,
    }
    if "database" in requested:
        # The database was stopped on purpose for a minute or more: the step's target is that work resumes
        # within 3 minutes of it coming back, not these.
        for target in (
            "every alert answered within 2.5 minutes of the first",
            "median alert to outcome under 1 minute",
        ):
            del summary["targets"][target]
        summary["time_targets_left_out"] = "the database was stopped on purpose during the burst"
    if grouped:
        summary["targets"][f"one incident per service, answered once ({copies_alerted} services)"] = len(
            burst_incidents
        ) == copies_alerted and all(n == 1 for n in answered_per_incident.values())
    if scaled_by_keda:
        up, down = scaled["seconds_to_second_worker"], scaled["seconds_work_done_to_fewest_workers"]
        summary["targets"] |= {
            "a second worker within 60 s of the first alert": up is not None and up <= SECOND_WORKER_WITHIN,
            "back to one worker within 10 minutes of the queue emptying": down is not None
            and down <= BACK_TO_FEWEST_WITHIN,
        }
    for item in disrupted:
        summary["targets"][EXPECTED[item["kind"]]] = item["as_expected"]
    for kind in set(requested) - {d["kind"] for d in disrupted}:
        summary["targets"][EXPECTED[kind]] = False  # no worker was busy when it was due
    return alerts, summary


def changed_deployments(before: dict[str, int], after: dict[str, int], alerted: set[str]) -> dict[str, list]:
    """The deployments in `shop` whose spec changed during the burst, with their generations before and
    after. Copies the burst sent no alert about are left out: they may be another test's, running
    alongside (real_faults.py), which accounts for their changes itself."""
    return {
        name: [before.get(name), generation]
        for name, generation in after.items()
        if before.get(name) != generation and (name in alerted or not copies.NAME.fullmatch(name))
    }


def check_ready(connection, keys: list[str], count: int, settings: Settings) -> None:
    """Refuse to start a burst that couldn't be measured cleanly."""
    present = copies.existing()
    missing = [copies.name(n) for n in range(1, count + 1) if copies.name(n) not in present]
    if missing:
        sys.exit(f"Missing copies: {', '.join(missing)}. Run `uv run loadtest setup` first.")
    if connection.execute(
        "SELECT count(*) FROM incidents WHERE key = ANY(%s) AND resolved_at IS NULL", (keys,)
    ).fetchone()[0]:
        sys.exit(
            "Alerts from an earlier burst are still open. Run `uv run loadtest clean`, then wait a minute."
        )
    if busy := connection.execute(
        "SELECT count(*) FROM investigations WHERE status IN ('queued', 'running')"
    ).fetchone()[0]:
        sys.exit(f"The agent has {busy} investigation(s) queued or running. Wait until it has none.")
    started = connection.execute(
        "SELECT count(*) FROM investigations"
        " WHERE triggered_by = 'alert' AND started_at > now() - interval '1 hour'"
    ).fetchone()[0]
    if started + len(keys) > settings.max_investigations_per_hour:
        print(
            f"Note: {started} investigation(s) started in the last hour. With {len(keys)} more, the"
            f" hourly cap of {settings.max_investigations_per_hour} holds some back.",
            flush=True,
        )


def check_copies(connection) -> None:
    """Before stopping a copy of the agent: two copies ready, and one of them active for every part. On
    EKS, also on two nodes: emptying a node that held both would stop both, which isn't the drill. Their
    spreading is a preference, not a rule (deploy/local/agent/agent.yaml)."""
    ready = kubectl("get", "deployment/sre-agent", "-n", "sre", "-o", "jsonpath={.status.readyReplicas}")
    if int(ready or 0) < 2:
        sys.exit(f"The agent has {ready or 0} copy(ies) ready, not 2: wait until both are ready.")
    if missing := sorted(set(active.PARTS) - set(active.holders(connection))):
        sys.exit(f"No copy of the agent is active for: {', '.join(missing)}. Wait a few seconds.")
    if on_eks():
        found = kubectl(
            "get",
            "pods",
            "-n",
            "sre",
            "-l",
            "app=sre-agent",
            "-o",
            "jsonpath={range .items[*]}{.metadata.name} {.spec.nodeName}{'\\n'}{end}",
        )
        nodes = dict(line.split() for line in found.splitlines() if line.strip())
        if len(set(nodes.values())) < 2:
            # As after a node was emptied: both replacements went to the other node. A replacement for
            # one of them goes to the node with fewer copies.
            sys.exit(
                "Both copies of the agent run on one node. Delete one, and its replacement goes to the"
                f" other: kubectl delete pod {min(nodes)} -n sre"
            )


def reconnect(settings: Settings, connection):
    """A connection that works, made again if the last one was lost. None while the database is away."""
    if connection is not None and not connection.closed:
        return connection
    try:
        connection = db.connect(settings)
    except psycopg.OperationalError:
        return None
    connection.autocommit = True
    return connection


def database_back(connection, stopped: dict) -> None:
    """Note when the database started again after it was stopped: the time its server started, once that
    is later than the stop."""
    if "back_at" in stopped:
        return
    started = connection.execute("SELECT pg_postmaster_start_time()").fetchone()[0]
    if started > stopped["at"]:
        stopped["back_at"] = started


def disrupt_now(
    kind: str,
    connection,
    rows: list[dict],
    at: float,
    args: argparse.Namespace,
    restarts: list,
    rds_name: str | None = None,
) -> dict | None:
    """Start the disruption of this kind, if it can start now. A worker or the database is disrupted only
    while an investigation runs, so that there is work to interrupt. With `rds_name`, the database is
    that RDS instance, which is rebooted."""
    if kind == "agent":
        done = stop_active_copy(connection)
    elif kind == "database":
        running = any(r["status"] == "running" for r in rows)
        done = stop_database(rows, args.database_down_seconds, rds_name) if running else None
    else:
        done = disrupt(kind, rows, at)
    if isinstance(done, tuple):
        done, restart = done
        restarts.append(restart)
    if done:
        done["seconds"] = at
    return done


def described(done: dict) -> str:
    if done["kind"] == "agent":
        how = f"emptying its node, {done['node']}, of the agent's pods" if "node" in done else "deleted"
        return f"stopped {done['pod']}, the active copy of the agent for: {', '.join(done['parts'])} ({how})"
    if done["kind"] == "database" and "rds_instance" in done:
        return (
            f"rebooting the database, RDS instance {done['rds_instance']}, with {len(done['running'])}"
            f" investigation(s) running and {done['queued']} queued"
        )
    if done["kind"] == "database":
        return (
            f"stopping the database for {done['down_seconds']:.0f} s, with {len(done['running'])}"
            f" investigation(s) running and {done['queued']} queued"
        )
    return f"{done['kind']}: {done['worker']}, busy with investigation {done['investigation']}"


# One critical alert from another cluster during the burst. It must start this soon after it reaches the
# agent (docs/scale.md, section 6, Part 3), however many of this cluster's alerts wait.
OTHER_WITHIN = 30
OTHER_COPY = "shop-01"


class OtherCluster:
    """Sends one critical alert through another cluster's Alertmanager, as a fault there would, and finds
    what the agent made of it."""

    def __init__(self, name: str, alertmanager: str, at: float, fire: timedelta):
        self.name, self.alertmanager, self.at, self.fire = name, alertmanager, at, fire
        self.labels = {
            "alertname": "HighErrorRate",
            "namespace": "shop",
            "service": OTHER_COPY,
            "severity": "critical",
            "prometheus": PROMETHEUS_NAME,
        }
        self.annotations = {"summary": f"{OTHER_COPY} is failing 30% of requests"}
        self.sent: datetime | None = None
        self.error: Exception | None = None

    def check(self) -> None:
        try:
            httpx.get(f"{self.alertmanager}/api/v2/status", timeout=10).raise_for_status()
        except httpx.HTTPError as error:
            sys.exit(
                f"{self.name}'s Alertmanager can't be reached at {self.alertmanager}:"
                f" run `make connect-b`. {error}"
            )

    def _post(self, ends: datetime) -> None:
        body = [
            {
                "labels": self.labels,
                "annotations": self.annotations,
                "startsAt": self.sent.isoformat(),
                "endsAt": ends.isoformat(),
            }
        ]
        httpx.post(f"{self.alertmanager}/api/v2/alerts", json=body, timeout=10).raise_for_status()

    def start(self) -> None:
        def send() -> None:
            try:
                self.sent = now()
                self._post(self.sent + self.fire)
            except Exception as error:  # reported with the results
                self.error = error

        self.timer = threading.Timer(self.at, send)
        self.timer.daemon = True
        self.timer.start()

    def end(self) -> None:
        self.timer.cancel()
        if self.sent is not None:
            self._post(now() - ENDED_AGO)

    def outcome(self, connection, after_incident: int) -> dict:
        with connection.cursor(row_factory=dict_row) as cursor:
            row = cursor.execute(
                "SELECT i.id AS incident, i.received_at, v.id AS investigation, v.status, v.started_at"
                " FROM incidents i LEFT JOIN investigations v"
                "   ON v.incident_id = i.id AND v.triggered_by = 'alert'"
                " WHERE i.cluster = %s AND i.id > %s AND i.labels ->> 'service' = %s"
                " ORDER BY i.id, v.id LIMIT 1",
                (self.name, after_incident, OTHER_COPY),
            ).fetchone()
        row = row or {}
        return {
            "cluster": self.name,
            "sent_at": self.sent,
            "error": None if self.error is None else str(self.error),
            **row,
            "seconds_to_start": seconds(row.get("started_at"), row.get("received_at")),
            "seconds_from_sent": seconds(row.get("started_at"), self.sent),
        }


def burst(args: argparse.Namespace) -> None:
    settings = Settings()
    rds_name = rds_instance(settings)
    fire = timedelta(minutes=args.fire_minutes)
    pods = {}
    for number in range(1, args.copies + 1):
        found = copies.pods(copies.name(number))
        if not found:
            sys.exit(f"{copies.name(number)} has no pod. Run `uv run loadtest setup` first.")
        pods[copies.name(number)] = found[0]
    planned = plan(pods, args.seconds, args.seed)
    keys = [p.key for p in planned]
    grouped = grouped_by_service()
    incident_keys = sorted({p.incident_key(grouped) for p in planned})
    path = RESULTS / f"loadtest-{now():%Y-%m-%d-%H%M}.json"
    scaled = scaling()
    if scaled and (running := worker_count(workers())) != scaled["fewest"]:
        sys.exit(
            f"KEDA has {running} worker(s) running, not {scaled['fewest']}: wait until it's back to the"
            " fewest, so the scaling can be measured from the start."
        )
    image = kubectl(
        "get", "deployment/sre-agent", "-n", "sre", "-o", "jsonpath={.spec.template.spec.containers[0].image}"
    )
    report = {
        "kind": "burst",
        "note": args.note,
        "cluster": CONTEXT,
        "agent_image": image.rsplit("/", 1)[-1],
        "plan": {
            "copies": args.copies,
            "alerts": len(planned),
            "seconds": args.seconds,
            "fire_minutes": args.fire_minutes,
            "seed": args.seed,
            "sent_twice": True,
            "grouped_by_service": grouped,
            "scaling": scaled,
        },
    }
    other = None
    if args.other_cluster:
        other = OtherCluster(args.other_cluster, args.other_alertmanager, args.other_alert_at, fire)
        other.check()
        report["plan"]["other_cluster"] = {"cluster": other.name, "alert_at": other.at, "copy": OTHER_COPY}
    connection = db.connect(settings)
    try:
        connection.autocommit = True
        check_ready(connection, incident_keys, args.copies, settings)
        if args.stop_agent_at is not None:
            check_copies(connection)
        if rds_name and args.stop_database_at is not None:
            check_rds(rds_name)
        after = connection.execute("SELECT coalesce(max(id), 0) FROM incidents").fetchone()[0]
        before = copies.generations()
        notified = notifications(settings)
        report["started"] = began = now()
        print(
            f"Sending {len(planned)} alerts about {len(pods)} services over {args.seconds:.0f} s, each twice,"
            f" one incident per {'service' if grouped else 'alert'}  {began:%H:%M:%S} UTC",
            flush=True,
        )
        sender = Sender(settings, planned, fire)
        sender.start()
        if other:
            other.start()
        timeline, shown = [], 0.0
        due = {
            kind: at
            for kind, at in (
                ("crash", args.crash_worker_at),
                ("stop", args.stop_worker_at),
                ("agent", args.stop_agent_at),
                ("database", args.stop_database_at),
            )
            if at is not None
        }
        report["plan"]["disruptions"] = dict(due)
        if "database" in due and rds_name:
            report["plan"]["database_rebooted"] = f"RDS instance {rds_name}"
        elif "database" in due:
            report["plan"]["database_down_seconds"] = args.database_down_seconds
        disruptions, watchers, restarts, rows, arrived, away = [], [], [], [], [], None
        deadline = time.monotonic() + args.timeout_minutes * 60
        while True:
            # The database may be stopped on purpose: the burst waits for it, and reads again once it's back.
            connection = reconnect(settings, connection)
            try:
                if connection is None:
                    raise psycopg.OperationalError("the database is away")
                for stopped in (d for d in disruptions if d["kind"] == "database"):
                    database_back(connection, stopped)
                rows = read(connection, after, incident_keys, settings.cluster)
                arrived = read_arrived(connection, after, incident_keys, settings.cluster)
            except psycopg.OperationalError:
                if connection is not None:
                    connection.close()
                    connection = None
                if away is None:
                    away = now()
                    print(
                        f"  {seconds(away, began):>6.0f} s  the database is away; waiting for it", flush=True
                    )
                # The workers are still counted, so the scaling is timed through the gap too.
                at = now()
                timeline.append(
                    {"seconds": seconds(at, began), "at": at, "workers": workers(), "database": "away"}
                )
                if time.monotonic() > deadline:
                    break
                time.sleep(POLL_SECONDS)
                continue
            if away is not None:
                print(f"  {seconds(now(), began):>6.0f} s  the database is back", flush=True)
                away = None
            left = unfinished(rows, keys, arrived)
            at = now()
            moment = {"seconds": seconds(at, began), "at": at, "workers": workers(), "unfinished": left}
            moment["queued"] = sum(r["status"] == "queued" for r in rows)
            moment["running"] = sum(r["status"] == "running" for r in rows)
            timeline.append(moment)
            for kind, at in list(due.items()):
                if moment["seconds"] >= at and (
                    done := disrupt_now(kind, connection, rows, moment["seconds"], args, restarts, rds_name)
                ):
                    disruptions.append(done)
                    del due[kind]
                    if kind == "agent":
                        watchers.append((done, Takeover(settings, done)))
                        watchers[-1][1].start()
                    print(f"  {moment['seconds']:>6.0f} s  {described(done)}", flush=True)
            if time.monotonic() - shown >= 15 or not left:
                shown = time.monotonic()
                print(
                    f"  {moment['seconds']:>6.0f} s  unfinished {left:>2}  queued {moment['queued']:>2}"
                    f"  running {moment['running']}  workers {moment['workers']}",
                    flush=True,
                )
            if sender.error or (not left and not sender.is_alive()) or time.monotonic() > deadline:
                break
            time.sleep(POLL_SECONDS)
        for restart in restarts:
            restart.join()
        wait_for_nodes()
        for stopped, watcher in watchers:
            watcher.join()
            stopped |= watcher.outcome()
            print(f"  taken over by {', '.join(watcher.by) or 'no other copy'}", flush=True)
        sender.join()
        sent = sender.sent
        end(settings, planned, sent)
        if other:
            other.end()
        if sender.error:
            raise sender.error
        if scaled and not unfinished(rows, keys, arrived):
            follow_scale_down(timeline, began, scaled["fewest"], args.follow_scale_down_minutes)
        changed = changed_deployments(before, copies.generations(), set(pods))
        alerts, summary = summarize(
            planned,
            sent,
            rows,
            changed,
            timeline,
            settings,
            disruptions,
            list(report["plan"]["disruptions"]),
            scaled_by_keda=scaled is not None,
            arrived=arrived,
            grouped=grouped,
        )
        later = notifications(settings)
        summary["webhook_notifications"] = (
            later - notified if later is not None and notified is not None else None
        )
        if other:
            connection = reconnect(settings, connection)
            summary["other_cluster"] = found = other.outcome(connection, after)
            took = found["seconds_to_start"]
            summary["targets"][
                f"a critical alert from {other.name} started within {OTHER_WITHIN} s of reaching the agent"
            ] = took is not None and took <= OTHER_WITHIN
        report |= {
            "finished": now(),
            # The models the investigations used, as the workers recorded them: not this machine's setting.
            "models": sorted({r["model"] for r in rows if r.get("model")}),
            "summary": summary,
            "alerts": alerts,
            "timeline": timeline,
        }
    finally:
        if connection is not None:
            connection.close()
    path.write_text(json.dumps(report, indent=2, default=str) + "\n")
    print(f"\nSaved to {path.name}")
    print(json.dumps({k: v for k, v in summary.items() if k != "targets"}, indent=1, default=str))
    for check, met in summary["targets"].items():
        print(f"{'PASS' if met else 'FAIL'}  {check}")


def clean(args: argparse.Namespace) -> None:
    """End every alert about a copy that Alertmanager still holds, then delete the copies."""
    settings = Settings()
    held = httpx.get(f"{settings.alertmanager_url}/api/v2/alerts", timeout=10).json()
    mine = [
        a
        for a in held
        if a["labels"].get("namespace") == "shop"
        and any(copies.NAME.fullmatch(a["labels"].get(label, "")) for label in ("service", "container"))
    ]
    if mine:
        ended = (now() - ENDED_AGO).isoformat()
        post(
            settings,
            [
                {
                    "labels": a["labels"],
                    "annotations": a["annotations"],
                    "startsAt": a["startsAt"],
                    "endsAt": ended,
                }
                for a in mine
            ],
        )
    print(f"Ended {len(mine)} alert(s). Deleted: {', '.join(copies.delete()) or 'no copies'}")


def setup(args: argparse.Namespace) -> None:
    copies.create(args.copies)
    print(f"Ready: {', '.join(copies.existing())}")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="loadtest", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    made = commands.add_parser("setup", help="make the copies of the sample app")
    made.add_argument("--copies", type=int, default=copies.COPIES)
    made.set_defaults(run=setup)
    sent = commands.add_parser("burst", help="send a burst of alerts and measure how it is handled")
    sent.add_argument("--copies", type=int, default=copies.COPIES, help="alerts go to shop-01 up to this one")
    sent.add_argument("--seconds", type=float, default=60, help="the burst is spread over this long")
    sent.add_argument("--fire-minutes", type=float, default=15, help="each alert fires this long at most")
    sent.add_argument(
        "--timeout-minutes", type=float, default=30, help="stop following the alerts after this"
    )
    sent.add_argument("--seed", type=int, default=4, help="for the order of the alerts")
    sent.add_argument("--note", default="", help="saved with the report, such as what was being tried")
    sent.add_argument(
        "--follow-scale-down-minutes",
        type=float,
        default=FOLLOW_SCALE_DOWN_MINUTES,
        help="with KEDA: after the last answer, follow the workers this long at most, until they're back to"
        " the fewest",
    )
    sent.add_argument(
        "--crash-worker-at",
        type=float,
        metavar="SECONDS",
        help="kill a busy worker at once (on EKS, its pod deleted with 2 s to stop)",
    )
    sent.add_argument(
        "--stop-worker-at",
        type=float,
        metavar="SECONDS",
        help="ask a busy worker to stop, as Kubernetes does",
    )
    sent.add_argument(
        "--stop-agent-at",
        type=float,
        metavar="SECONDS",
        help="stop the active copy of the agent, and time the other copy taking over (step 8); on EKS,"
        " by emptying its node of the agent's pods",
    )
    sent.add_argument(
        "--stop-database-at",
        type=float,
        metavar="SECONDS",
        help="stop the database once an investigation runs, and start it again (step 8); on EKS, by"
        " rebooting it on RDS",
    )
    sent.add_argument(
        "--other-cluster", metavar="NAME", help="also send one critical alert from this cluster"
    )
    sent.add_argument(
        "--other-alertmanager",
        default="http://localhost:39093",
        metavar="URL",
        help="with --other-cluster: its Alertmanager, as `make connect-b` forwards it",
    )
    sent.add_argument(
        "--other-alert-at",
        type=float,
        default=10,
        metavar="SECONDS",
        help="with --other-cluster: when to send its alert",
    )
    sent.add_argument(
        "--database-down-seconds",
        type=float,
        default=60,
        help="with --stop-database-at: how long the database stays stopped (not on RDS, where the reboot"
        " takes its own time)",
    )
    sent.set_defaults(run=burst)
    gone = commands.add_parser("clean", help="end the copies' alerts and delete the copies")
    gone.set_defaults(run=clean)
    from loadtest import approvals, drills, real_faults  # here, as they use this module

    drills.add_commands(commands)
    real_faults.add_commands(commands)
    approvals.add_commands(commands)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
