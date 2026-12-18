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

The fixer applies a fix only if such an approval is in the cluster, by the person the database names. A
row in the database alone can no longer approve anything.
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

from sre_agent import active, db, memory, store
from sre_agent.kube import Kube, connect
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

    @classmethod
    def of(cls, item: dict) -> "Made":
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
                "INSERT INTO decisions (uid, name, action, investigation_id, memory_id, made_by, reason,"
                " made_at, outcome, message) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    made.uid,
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
        if not store.pause(connection, made.by, made.reason):
            raise Refused(f"Fixes were already paused. {paused(store.current_pause(connection))}")
        return f"All fixes are paused by {made.by}. None can be approved or applied until `sre unpause`."
    if made.action == "unpause":
        if not store.unpause(connection, made.by):
            raise Refused("Fixes weren't paused.")
        return f"Fixes are allowed again, by {made.by}. Each one still needs a person's approval."
    if made.action == "forget":
        forgotten = memory.forget(connection, made.by, made.memory)
        if made.memory is not None and not forgotten:
            raise Refused(f"There is no memory {made.memory}, or it was already forgotten.")
        return (
            f"Forgot {forgotten} past incident(s), by {made.by}. They are kept for the record, but no"
            " investigation will be shown them."
        )
    raise Refused(f"{made.action!r} isn't a decision the agent knows.")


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


def handle_decisions(connection: Connection, custom: CustomObjectsApi) -> int:
    """Record every decision not yet answered, oldest first. Returns how many were handled."""
    items = custom.list_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "decisions")["items"]
    waiting = sorted(
        (made for made in map(Made.of, items) if made.outcome is None), key=lambda m: (m.made_at, m.name)
    )
    for made in waiting:
        outcome, message = record(connection, made)
        answer(custom, made, outcome, message)
        log.info(
            "decision %s: %s %s by %s: %s", made.name, made.action, made.investigation or "", made.by, outcome
        )
    return len(waiting)


def proposal_object(item: dict, pause: store.Pause | None) -> dict:
    fix = item["proposal"]
    spec = {
        "investigation": item["id"],
        "alert": item["alert"],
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
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "Proposal",
        "metadata": {"name": f"investigation-{item['id']}", "labels": {LABEL: str(item["id"])}},
        "spec": spec,
    }


def post_proposals(connection: Connection, custom: CustomObjectsApi) -> None:
    """Make the Proposal objects match the fixes waiting for a decision."""
    pause = store.current_pause(connection)
    wanted = {
        body["metadata"]["name"]: body
        for body in (proposal_object(i, pause) for i in store.pending(connection))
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


def watch(settings: Settings, stopping: threading.Event, kube: Kube | None = None) -> None:
    """Once this copy is the active one for the decisions, keep recording them and posting proposals until
    told to stop. Errors are logged once each, then tried again, so a missing resource type or a database
    restart can't stop the thread."""
    custom = (kube or connect(settings)).custom
    last_error = None
    tidied = 0.0
    while not stopping.is_set():
        try:
            with db.connect(settings, "decisions") as connection:
                connection.autocommit = True
                if not active.take_turn(connection, "decisions", stopping):
                    break
                while not stopping.is_set():
                    handled = handle_decisions(connection, custom)
                    post_proposals(connection, custom)
                    if time.monotonic() - tidied >= TIDY_SECONDS:
                        tidy(custom)
                        tidied = time.monotonic()
                    last_error = None
                    if not handled:
                        stopping.wait(POLL_SECONDS)
        except Exception as error:
            if (problem := f"{type(error).__name__}: {error}") != last_error:
                log.warning("could not handle decisions or post proposals: %s", problem[:500])
                last_error = problem
            stopping.wait(POLL_SECONDS)


# The fixer's side


def approval_in_cluster(
    custom: CustomObjectsApi, investigation_id: int, by: str, proposal: dict, deadline: datetime
) -> str:
    """The name of a person's Decision in the cluster that approves exactly this proposal for this
    investigation, by `by`, made before the deadline. Raises Refused if there is none."""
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
        ):
            return made.name
    raise Refused(
        f"No approval of this exact fix by {by} was found in the cluster, so the approval in the"
        " database isn't trusted."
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
    """The fixes waiting for a decision, as the agent posted them, oldest investigation first."""
    items = custom.list_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "proposals")["items"]
    return sorted((item["spec"] for item in items), key=lambda spec: spec["investigation"])
