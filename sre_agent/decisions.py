"""Decisions by people, with Kubernetes vouching for who made them (decision 32).

A person approves or rejects a proposed fix, pauses or unpauses all fixes, or forgets a remembered
incident by creating a Decision object in the cluster, with their own kubectl sign-in. `sre approve 12`
and the other commands do this for them. Kubernetes checks who the person is, as it does for every
request, and whether they may decide (the sre-approver role). An admission policy refuses any Decision
whose `spec.by` isn't the name Kubernetes knows the person by, and nobody can change a Decision once it's
made (deploy/local/agent/approvals.yaml). So `spec.by` is a name Kubernetes vouched for.

The agent records each Decision in the database, once, and answers in its status. It also posts every fix
that waits for a decision as a Proposal object, so a person needs only kubectl access to see and approve
it. An approval carries the SHA-256 of the proposal as it was shown, so it covers exactly that fix.

The fixer applies a fix only if such an approval is in the cluster, by the person the agent recorded. A
row in the database alone can no longer approve anything.

With many clusters (docs/scale.md, step 10), each cluster has its own Proposals, Decisions and fixer, and
its own approvers: those with the sre-approver role there. The agent posts each fix in the cluster its
alert came from, and carries out a Decision only for that cluster's own investigations, so having rights
in one cluster gives none over another's fixes. A pause stops one cluster's fixes, and a person can make
the agent forget only memories of the team whose cluster they decide in.

The fixer in each cluster works from that cluster alone, with no way into the database. An approved fix
stays posted until the fixer has handled it. The fixer records what it did in a Fix object, which only it
can write, and the agent reads the result back into the database, where the verifier takes over.
"""

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import psycopg
from kubernetes.client import ApiException, CustomObjectsApi
from psycopg import Connection
from psycopg.types.json import Jsonb

from sre_agent import active, clusters, db, memory, store
from sre_agent.alerts import FIRST_CLUSTER, service_from
from sre_agent.settings import Settings

GROUP, VERSION = "ai-sre.dev", "v1"
NAMESPACE = "sre"  # where decisions and proposals live, next to the agent and the fixer
LABEL = "ai-sre.dev/investigation"  # the admission policy keeps it equal to spec.investigation
ACTIONS = ("approve", "reject", "pause", "unpause", "forget")
POLL_SECONDS = 2
# Handled decisions are deleted after this long. The database keeps the record; by then any approval
# has long run out, so the fixer no longer needs to find it.
KEEP = timedelta(days=1)
TIDY_SECONDS = 600
# What a fixer may record that it did (deploy/local/agent/approvals.yaml, the Fix object).
FIX_RESULTS = ("applied", "refused", "failed")

log = logging.getLogger("sre_agent.decisions")


def canonical(proposal: dict) -> str:
    """The proposal as one exact string, whatever order the database returns its keys in."""
    return json.dumps(proposal, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fingerprint(proposal: dict) -> str:
    return hashlib.sha256(canonical(proposal).encode()).hexdigest()


@dataclass(frozen=True)
class Made:
    """A Decision object, as a person made it, and the agent's answer if it has given one."""

    uid: str
    name: str
    action: str
    by: str
    made_at: datetime
    investigation: int | None = None
    proposal: str | None = None
    memory: int | None = None
    reason: str = ""
    outcome: str | None = None
    message: str | None = None
    # The cluster it was made in: where the agent read it, never what it says.
    cluster: str = FIRST_CLUSTER

    @classmethod
    def of(cls, item: dict, cluster: str = FIRST_CLUSTER) -> "Made":
        meta, spec, status = item["metadata"], item["spec"], item.get("status") or {}
        return cls(
            uid=meta["uid"],
            name=meta["name"],
            action=spec["action"],
            by=spec["by"],
            made_at=datetime.fromisoformat(meta["creationTimestamp"]),
            investigation=spec.get("investigation"),
            proposal=spec.get("proposal"),
            memory=spec.get("memory"),
            reason=spec.get("reason", ""),
            outcome=status.get("outcome"),
            message=status.get("message"),
            cluster=cluster,
        )


class Refused(Exception):
    """Why a decision couldn't be recorded. Nothing was changed."""


# The agent's side


def record(connection: Connection, made: Made) -> tuple[str, str]:
    """Carry out a person's decision in the database, once, and keep a record of it. Returns the
    outcome, "recorded" or "refused", and a message for the person."""
    try:
        with connection.transaction():
            if row := connection.execute(
                "SELECT outcome, message FROM decisions WHERE uid = %s", (made.uid,)
            ).fetchone():
                return row  # carried out before; only its answer in the cluster was lost
            try:
                with connection.transaction():
                    outcome, message = "recorded", carry_out(connection, made)
            except (Refused, store.NotDecided) as refusal:
                outcome, message = "refused", str(refusal)
            connection.execute(
                "INSERT INTO decisions (uid, cluster, name, action, investigation_id, memory_id, made_by,"
                " reason, made_at, outcome, message) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    made.uid,
                    made.cluster,
                    made.name,
                    made.action,
                    made.investigation,
                    made.memory,
                    made.by,
                    made.reason or None,
                    made.made_at,
                    outcome,
                    message,
                ),
            )
    except psycopg.errors.UniqueViolation:  # another agent recorded it at the same moment
        return connection.execute(
            "SELECT outcome, message FROM decisions WHERE uid = %s", (made.uid,)
        ).fetchone()
    return outcome, message


def carry_out(connection: Connection, made: Made) -> str:
    """Make the change the decision asks for. Raises Refused or store.NotDecided if it can't be made."""
    if made.action in ("approve", "reject"):
        own_cluster(connection, made)
    if made.action == "approve":
        row = connection.execute(
            "SELECT proposal FROM approvals WHERE investigation_id = %s", (made.investigation,)
        ).fetchone()
        if row and fingerprint(row[0]) != made.proposal:
            raise Refused(
                f"The fix proposed for investigation {made.investigation} isn't the one you were shown."
                " Look at it again with `sre pending`."
            )
        store.decide(connection, made.investigation, approved=True, by=made.by)
        return (
            f"Approved by {made.by}. The fixer checks it again and applies it within a few seconds."
            f" See the result with `sre show {made.investigation}`."
        )
    if made.action == "reject":
        store.decide(connection, made.investigation, approved=False, by=made.by, reason=made.reason)
        return f"Rejected by {made.by}. Nothing will be changed, and the incident stays with a person."
    if made.action == "pause":
        if not store.pause(connection, made.by, made.reason, made.cluster):
            raise Refused(
                f"Fixes in {made.cluster} were already paused."
                f" {paused(store.current_pause(connection, made.cluster))}"
            )
        return (
            f"All fixes in {made.cluster} are paused by {made.by}. None can be approved or applied there"
            " until `sre unpause`."
        )
    if made.action == "unpause":
        if not store.unpause(connection, made.by, made.cluster):
            raise Refused(f"Fixes in {made.cluster} weren't paused.")
        return (
            f"Fixes in {made.cluster} are allowed again, by {made.by}."
            " Each one still needs a person's approval."
        )
    if made.action == "forget":
        team = clusters.team_of(connection, made.cluster) or made.cluster
        forgotten = memory.forget(connection, made.by, made.memory, team)
        if made.memory is not None and not forgotten:
            raise Refused(
                f"There is no memory {made.memory} in the history of team {team},"
                " or it was already forgotten."
            )
        return (
            f"Forgot {forgotten} past incident(s) of team {team}, by {made.by}. They are kept for the record,"
            " but no investigation will be shown them."
        )
    raise Refused(f"{made.action!r} isn't a decision the agent knows.")


def own_cluster(connection: Connection, made: Made) -> None:
    """A decision on a fix counts only in the cluster the fix is for, where the person needs rights."""
    cluster = store.cluster_of(connection, made.investigation)
    if cluster is not None and cluster != made.cluster:
        raise Refused(
            f"Investigation {made.investigation} is about cluster {cluster}, not {made.cluster}. Only"
            f" someone allowed to decide in {cluster} can decide on it, there."
        )


def paused(pause: store.Pause | None) -> str:
    if pause is None:
        return ""
    at = pause.at.astimezone(UTC)
    return f"Fixes are paused by {pause.by} since {at:%d %b %H:%M} UTC: {pause.reason}."


def answer(custom: CustomObjectsApi, made: Made, outcome: str, message: str) -> None:
    status = {"outcome": outcome, "message": message, "recordedAt": datetime.now(UTC).isoformat()}
    custom.patch_namespaced_custom_object_status(
        GROUP, VERSION, NAMESPACE, "decisions", made.name, {"status": status}
    )


def handle_decisions(connection: Connection, custom: CustomObjectsApi, cluster: str = FIRST_CLUSTER) -> int:
    """Record every decision made in the cluster and not yet answered, oldest first. Returns how many
    were handled."""
    items = custom.list_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "decisions")["items"]
    waiting = sorted(
        (made for made in (Made.of(item, cluster) for item in items) if made.outcome is None),
        key=lambda m: (m.made_at, m.name),
    )
    for made in waiting:
        outcome, message = record(connection, made)
        answer(custom, made, outcome, message)
        log.info(
            "decision %s in %s: %s %s by %s: %s",
            made.name,
            cluster,
            made.action,
            made.investigation or "",
            made.by,
            outcome,
        )
    return len(waiting)


def proposal_object(item: dict, pause: store.Pause | None) -> dict:
    fix = item["proposal"]
    try:
        alert_service = service_from(item["labels"])
    except (KeyError, TypeError):
        alert_service = ""
    spec = {
        "investigation": item["id"],
        "cluster": item["cluster"],
        "alert": item["alert"],
        # The service the alert is about, which the fixer checks the fix is for, and that it still alerts.
        "alertService": alert_service,
        "service": str(fix.get("service", "")),
        "change": str(fix.get("change", "")),
        "cause": item["root_cause"] or "",
        "why": str(fix.get("reason", "")),
        "expected": str(fix.get("expected", "")),
        "proposal": canonical(fix),
        "expiresAt": item["expires_at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if pause:
        spec["paused"] = paused(pause)
    if item.get("decision") == "approved":
        # Approved, and waiting for the cluster's fixer. The fixer checks the person's own Decision.
        spec["approvedBy"] = item["decided_by"]
        spec["approvedAt"] = item["decided_at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "Proposal",
        "metadata": {"name": f"investigation-{item['id']}", "labels": {LABEL: str(item["id"])}},
        "spec": spec,
    }


def post_proposals(connection: Connection, custom: CustomObjectsApi, cluster: str = FIRST_CLUSTER) -> None:
    """Make the cluster's Proposal objects match its fixes waiting for a decision, and those approved and
    waiting for its fixer."""
    pause = store.current_pause(connection, cluster)
    wanted = {
        body["metadata"]["name"]: body
        for body in (proposal_object(i, pause) for i in store.to_post(connection, cluster))
    }
    posted = {
        item["metadata"]["name"]: item
        for item in custom.list_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "proposals")["items"]
    }
    for name, body in wanted.items():
        if name not in posted:
            custom.create_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "proposals", body)
        elif (before := posted[name]["spec"]) != body["spec"]:
            # A merge patch keeps fields it doesn't mention, so one that is no longer wanted, such as
            # `paused` after a pause ends, has to be set to null to be removed.
            gone = {key: None for key in before.keys() - body["spec"].keys()}
            custom.patch_namespaced_custom_object(
                GROUP, VERSION, NAMESPACE, "proposals", name, {"spec": body["spec"] | gone}
            )
    for name in posted.keys() - wanted.keys():
        custom.delete_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "proposals", name)


def read_fixes(connection: Connection, custom: CustomObjectsApi, cluster: str = FIRST_CLUSTER) -> int:
    """Copy what the cluster's fixer did into the database, once for each fix: the fixes table is the
    record the verifier, the commands and the test tools read. Only for fixes approved for that
    cluster's own investigations. Returns how many were copied."""
    items = custom.list_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "fixes")["items"]
    done = {
        item["spec"]["investigation"]: item
        for item in items
        if (item.get("spec") or {}).get("state") in FIX_RESULTS
        and isinstance(item["spec"].get("investigation"), int)
    }
    if not done:
        return 0
    known = {
        investigation_id
        for (investigation_id,) in connection.execute(
            "SELECT investigation_id FROM fixes WHERE investigation_id = ANY(%s)", (list(done),)
        )
    }
    return sum(record_fix(connection, cluster, item) for i, item in done.items() if i not in known)


def _json(text: str | None):
    if not text:
        return None
    try:
        return Jsonb(json.loads(text))
    except ValueError:
        return Jsonb({"unreadable": text[:1000]})


def record_fix(connection: Connection, cluster: str, item: dict) -> bool:
    """Record one fix as the cluster's fixer handled it. Returns False if it isn't that cluster's to
    record: no such approved fix there, or already recorded."""
    spec = item["spec"]
    started = datetime.fromisoformat(item["metadata"]["creationTimestamp"])
    finished = datetime.fromisoformat(spec["finishedAt"]) if spec.get("finishedAt") else started
    with connection.transaction():
        recorded = connection.execute(
            "INSERT INTO fixes (investigation_id, service, action, status, reason, patch, before, after,"
            " fixer, started_at, finished_at)"
            " SELECT a.investigation_id, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s FROM approvals a"
            " JOIN investigations v ON v.id = a.investigation_id JOIN incidents i ON i.id = v.incident_id"
            " WHERE a.investigation_id = %s AND a.decision = 'approved' AND i.cluster = %s"
            " ON CONFLICT DO NOTHING",
            (
                spec.get("service"),
                spec.get("action"),
                spec["state"],
                spec.get("reason"),
                _json(spec.get("patch")),
                _json(spec.get("before")),
                _json(spec.get("after")),
                str(spec.get("fixer", "")),
                started,
                max(finished, started),
                spec["investigation"],
                cluster,
            ),
        ).rowcount
        if recorded:
            connection.execute(
                "UPDATE investigations SET status = %s WHERE id = %s",
                (f"fix_{spec['state']}", spec["investigation"]),
            )
    if recorded:
        log.info("investigation=%d fix %s in %s, by its fixer", spec["investigation"], spec["state"], cluster)
    else:
        log.warning(
            "ignored the fixer's record for investigation %s in %s: no fix approved for it there",
            spec["investigation"],
            cluster,
        )
    return bool(recorded)


def tidy(custom: CustomObjectsApi, now: datetime | None = None) -> int:
    """Delete answered decisions older than KEEP. Returns how many were deleted."""
    now = now or datetime.now(UTC)
    old = [
        made
        for made in map(
            Made.of, custom.list_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "decisions")["items"]
        )
        if made.outcome and now - made.made_at > KEEP
    ]
    for made in old:
        custom.delete_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "decisions", made.name)
    return len(old)


def serve_cluster(connection: Connection, custom: CustomObjectsApi, cluster: str, tidy_now: bool) -> int:
    """One round for one cluster: its decisions, its proposals and its fixer's results. Returns how many
    decisions were handled."""
    handled = handle_decisions(connection, custom, cluster)
    post_proposals(connection, custom, cluster)
    read_fixes(connection, custom, cluster)
    if tidy_now:
        tidy(custom)
    return handled


def watch(
    settings: Settings, stopping: threading.Event, connections: clusters.Connections | None = None
) -> None:
    """Once this copy is the active one for the decisions, keep recording them, posting proposals and
    reading back fixes, in every cluster listed and this one, until told to stop. Errors are logged once
    each, then tried again, so a missing resource type, a cluster out of reach or a database restart can't
    stop the thread. A cluster out of reach holds up no other."""
    connections = connections or clusters.Connections(settings)
    last_error: dict[str, str | None] = {}
    tidied: dict[str, float] = {}

    def failed(where: str, error: Exception) -> None:
        if (problem := f"{type(error).__name__}: {error}") != last_error.get(where):
            log.warning("could not handle decisions or post proposals in %s: %s", where, problem[:500])
            last_error[where] = problem

    while not stopping.is_set():
        try:
            with db.connect(settings, "decisions") as connection:
                connection.autocommit = True
                if not active.take_turn(connection, "decisions", stopping):
                    break
                while not stopping.is_set():
                    handled = 0
                    for cluster in clusters.names(connection, settings):
                        tidy_now = time.monotonic() - tidied.get(cluster, 0.0) >= TIDY_SECONDS
                        try:
                            custom = connections.get(cluster).kube.custom
                            handled += serve_cluster(connection, custom, cluster, tidy_now)
                        except psycopg.Error:
                            raise
                        except Exception as error:
                            failed(cluster, error)
                            connections.drop(cluster)
                            continue
                        if tidy_now:
                            tidied[cluster] = time.monotonic()
                        last_error[cluster] = None
                    if not handled:
                        stopping.wait(POLL_SECONDS)
        except Exception as error:
            failed("the database", error)
            stopping.wait(POLL_SECONDS)


# The fixer's side


def approval_in_cluster(
    custom: CustomObjectsApi, investigation_id: int, by: str, proposal: dict, deadline: datetime
) -> str:
    """The name of a person's Decision in the cluster that approves exactly this proposal for this
    investigation, by `by`, made before the deadline, and that the agent recorded. Raises Refused if
    there is none."""
    try:
        items = custom.list_namespaced_custom_object(
            GROUP, VERSION, NAMESPACE, "decisions", label_selector=f"{LABEL}={investigation_id}"
        )["items"]
    except ApiException as error:
        raise Refused(
            f"The decisions in the cluster could not be read: {error.status} {error.reason}"
        ) from None
    wanted = fingerprint(proposal)
    for made in map(Made.of, items):
        if (
            made.action == "approve"
            and made.investigation == investigation_id
            and made.by == by
            and made.proposal == wanted
            and made.made_at <= deadline
            and made.outcome == "recorded"
        ):
            return made.name
    raise Refused(
        f"No approval of this exact fix by {by}, recorded by the agent in time, was found in the cluster,"
        " so the approval isn't trusted."
    )


# People's side: the commands and the test suite


def make(
    custom: CustomObjectsApi,
    action: str,
    by: str,
    investigation: int | None = None,
    proposal: str | None = None,
    memory: int | None = None,
    reason: str = "",
) -> str:
    """Make a Decision as the person `custom` signs in as, whose name Kubernetes knows as `by`.
    Returns its name. Raises ApiException if Kubernetes refuses it."""
    spec = {"action": action, "by": by}
    labels = {}
    if investigation is not None:
        spec["investigation"] = investigation
        labels[LABEL] = str(investigation)
    if proposal is not None:
        spec["proposal"] = proposal
    if memory is not None:
        spec["memory"] = memory
    if reason:
        spec["reason"] = reason
    body = {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "Decision",
        "metadata": {"generateName": f"{action}-", "labels": labels},
        "spec": spec,
    }
    return custom.create_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "decisions", body)["metadata"][
        "name"
    ]


def wait_for_answer(custom: CustomObjectsApi, name: str, seconds: float = 30) -> tuple[str, str] | None:
    """The agent's answer to a decision, or None if it hasn't answered in time."""
    deadline = time.monotonic() + seconds
    while True:
        item = custom.get_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "decisions", name)
        if outcome := (item.get("status") or {}).get("outcome"):
            return outcome, item["status"].get("message", "")
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def proposals(custom: CustomObjectsApi) -> list[dict]:
    """The fixes waiting for a decision, as the agent posted them, oldest investigation first. Those
    already approved, and waiting for the fixer, are left out."""
    items = custom.list_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "proposals")["items"]
    return sorted(
        (item["spec"] for item in items if "approvedBy" not in item["spec"]),
        key=lambda spec: spec["investigation"],
    )
