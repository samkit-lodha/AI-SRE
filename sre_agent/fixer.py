"""The fixer: applies fixes that a person approved, and nothing else.

It is a program of its own, with its own Kubernetes identity (sre/fixer). That identity can change
deployments in the shop namespace and read their ReplicaSets, which a rollback needs, and nothing more.
The agent that investigates can only read, and never holds this identity.

The fixer trusts neither the agent nor the database. For each approved fix it checks again, in order:
1. A person approved it before its 30 minutes to decide ran out, and they haven't run out since.
   That person's approval of exactly this fix is in the cluster as a Decision object, which only a
   person can make, and which carries the name Kubernetes knows them by (sre_agent/decisions.py).
2. Fixes aren't paused.
3. The alert is still firing.
4. The fix is for the alert's own service, and the fixer hasn't changed that service in 10 minutes.
5. The action is one of the three allowed, and the proposal is complete.
6. The service is as it was when the fix was proposed: same revision, pods and memory limit.
7. The fix is within the same limits the proposal had to meet.
8. Described afresh from the service as it is now, the change reads exactly as the person approved it.
Then Kubernetes checks the change in a dry run, and only then is it made. The change carries the version
of the deployment that was checked, so Kubernetes refuses it if anything changed in between.

Run with `python -m sre_agent.fixer`.
"""

import json
import logging
import signal
import threading
import time
from datetime import UTC

import psycopg
from kubernetes.client import ApiClient, ApiException
from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from sre_agent import db, decisions, fixes, store
from sre_agent.alerts import Alert
from sre_agent.kube import connect, whoami
from sre_agent.settings import Settings
from sre_agent.tools import Sources, ToolError
from sre_agent.tools.workloads import REVISION, read_deployment, replica_sets

ACTIONS = ("rollback", "set_memory_limit", "scale")
MINUTES_BETWEEN_CHANGES = 10  # to the same service
POLL_SECONDS = 2
SETTLE_SECONDS = 10  # how long to wait for Kubernetes to take a change in, before recording it
TIMEOUT_SECONDS = 10  # for each change sent to Kubernetes
# Kubernetes adds this label to each ReplicaSet's copy of the template. It isn't part of the deployment.
HASH_LABEL = "pod-template-hash"
# Kubernetes records this name against every field the fixer changes, so its changes can be told
# apart from anyone else's in the deployment's own record.
FIELD_MANAGER = "sre-fixer"
WHAT_A_FIX_CHANGES = {"revision": "revision", "replicas": "pods", "memory_limit": "memory limit"}
NOT_APPROVED = {
    "rejected": "It was rejected.",
    "expired": "Nobody decided on it in time.",
    "cancelled": "It was cancelled, because the alert cleared before anyone decided.",
}

log = logging.getLogger("sre_agent.fixer")


class Refused(Exception):
    """Why a fix was not applied. Nothing was changed."""


def take(connection: Connection, fixer: str) -> int | None:
    """Claim the oldest approved fix not yet handled, by starting its audit record. Returns its
    investigation, or None if there is nothing to do. A fix with a record is never taken again."""
    row = connection.execute(
        "INSERT INTO fixes (investigation_id, service, action, fixer)"
        " SELECT investigation_id, proposal ->> 'service', proposal ->> 'action', %s FROM approvals a"
        " WHERE decision = 'approved'"
        "   AND NOT EXISTS (SELECT 1 FROM fixes f WHERE f.investigation_id = a.investigation_id)"
        " ORDER BY decided_at, investigation_id LIMIT 1"
        " ON CONFLICT DO NOTHING RETURNING investigation_id",
        (fixer,),
    ).fetchone()
    return row[0] if row else None


def approved(connection: Connection, sources: Sources, investigation_id: int) -> tuple[dict, Alert]:
    """The proposal and its alert, if a person approved it in time and it is still wanted."""
    row = connection.execute(
        "SELECT a.proposal, a.decision, a.decided_by, a.expires_at, a.decided_at > a.expires_at,"
        " a.expires_at <= now(), i.fingerprint, i.labels, i.annotations, i.started_at,"
        " i.resolved_at IS NOT NULL"
        " FROM approvals a JOIN investigations v ON v.id = a.investigation_id"
        " JOIN incidents i ON i.id = v.incident_id WHERE a.investigation_id = %s",
        (investigation_id,),
    ).fetchone()
    if row is None:
        raise Refused(f"Investigation {investigation_id} has no proposed fix.")
    proposal, decision, by, expires_at, decided_late, ran_out, *alert, cleared = row
    if decision != "approved" or not by:
        raise Refused(NOT_APPROVED.get(decision, "Nobody approved it."))
    minutes = store.DECISION_MINUTES
    if decided_late:
        raise Refused(f"It was approved after its {minutes} minutes to decide had run out.")
    if ran_out:
        raise Refused(f"Its {minutes} minutes ran out before it could be applied, so it may no longer fit.")
    try:
        decisions.approval_in_cluster(sources.kube.custom, investigation_id, by, proposal, expires_at)
    except decisions.Refused as refusal:
        raise Refused(str(refusal)) from None
    refuse_if_paused(connection)
    if cleared:
        raise Refused("The alert cleared before the fix could be applied, so it isn't needed.")
    return proposal, Alert(*alert)


def refuse_if_paused(connection: Connection) -> None:
    if pause := store.current_pause(connection):
        # Stored with the record, so the time names its zone.
        at = pause.at.astimezone(UTC)
        raise Refused(f"Fixes are paused by {pause.by} since {at:%H:%M} UTC: {pause.reason}.")


def refuse_if_changed_recently(connection: Connection, service: str) -> None:
    """At most one change to a service every 10 minutes. A failed change counts, as it may have been made."""
    row = connection.execute(
        "SELECT investigation_id, now() - started_at FROM fixes"
        " WHERE service = %s AND status IN ('applied', 'failed')"
        "   AND started_at > now() - make_interval(mins => %s)"
        " ORDER BY started_at DESC LIMIT 1",
        (service, MINUTES_BETWEEN_CHANGES),
    ).fetchone()
    if row:
        minutes = int(row[1].total_seconds() // 60)
        ago = f"{minutes} min ago" if minutes else "less than a minute ago"
        raise Refused(
            f"The fixer changed {service} {ago}, for investigation {row[0]}."
            f" At most one change per service every {MINUTES_BETWEEN_CHANGES} minutes."
        )


def plan(
    connection: Connection, sources: Sources, proposal: dict, alert: Alert
) -> tuple[list, fixes.Service]:
    """Check the fix against the rules and the service as it is now, then have Kubernetes check the
    change in a dry run. Returns the change to make and the service it was checked against."""
    if not isinstance(proposal, dict):
        raise Refused("The proposal can't be read.")
    name = proposal.get("service")
    if name != alert.service:
        raise Refused(f"The fix is for the service {name!r}, but the alert is about {alert.service!r}.")
    refuse_if_changed_recently(connection, name)

    if proposal.get("action") not in ACTIONS:
        raise Refused(f"{proposal.get('action')!r} is not an action the fixer applies: {', '.join(ACTIONS)}.")
    try:
        form = fixes.Form.model_validate(proposal)
    except ValidationError as error:
        fields = ", ".join(str(e["loc"][0]) for e in error.errors())
        raise Refused(f"The proposal is incomplete or invalid: {fields}.") from None

    # One reading of the deployment is checked, described, and patched, so they all agree.
    try:
        deployment = read_deployment(sources, name)
        service = fixes.service_of(sources, deployment)
    except ApiException as error:
        raise Refused(f"{name} could not be read: {explain(error)}") from None
    except ToolError as error:
        raise Refused(str(error)) from None
    before = proposal.get("before")
    if not isinstance(before, dict):
        raise Refused("The proposal doesn't record how the service was, so changes since can't be ruled out.")
    now = service.snapshot()
    if changed := [
        f"{label} {before.get(key)} -> {now[key]}"
        for key, label in WHAT_A_FIX_CHANGES.items()
        if before.get(key) != now[key]
    ]:
        raise Refused(f"{name} has changed since the fix was proposed: {'; '.join(changed)}.")
    if problems := fixes.check(form, service):
        raise Refused(" ".join(problems))
    if (change := fixes.describe(form, service)["change"]) != proposal.get("change"):
        raise Refused(
            f"Described from {name} as it is now, the change would be: {change}."
            " That isn't what was approved."
        )

    patch = write_patch(form, deployment, sources)
    try:
        send(sources, name, patch, dry_run=True)
    except ApiException as error:
        raise Refused(f"Kubernetes refused the change in a dry run: {explain(error)}") from None
    return patch, service


def write_patch(form: fixes.Form, deployment, sources: Sources) -> list[dict]:
    """A JSON patch that makes the change, but only to the version of the deployment that was checked."""
    guard = {"op": "test", "path": "/metadata/resourceVersion", "value": deployment.metadata.resource_version}
    if form.action == "rollback":
        # What `kubectl rollout undo` does: put back the pod template kept in that revision's ReplicaSet.
        earlier = next(
            replica_set
            for replica_set in replica_sets(sources, deployment)
            if int(replica_set.metadata.annotations[REVISION]) == form.revision
        )
        template = ApiClient().sanitize_for_serialization(earlier.spec.template)
        template.get("metadata", {}).get("labels", {}).pop(HASH_LABEL, None)
        return [guard, {"op": "replace", "path": "/spec/template", "value": template}]
    if form.action == "set_memory_limit":
        index = fixes.container_index(deployment)
        container = deployment.spec.template.spec.containers[index]
        resources = f"/spec/template/spec/containers/{index}/resources"
        if container.resources and container.resources.limits:
            change = {"op": "add", "path": f"{resources}/limits/memory", "value": form.memory_limit}
        else:
            change = {"op": "add", "path": f"{resources}/limits", "value": {"memory": form.memory_limit}}
        return [guard, change]
    return [guard, {"op": "replace", "path": "/spec/replicas", "value": form.replicas}]


def send(sources: Sources, name: str, patch: list[dict], dry_run: bool):
    return sources.kube.apps.patch_namespaced_deployment(
        name,
        sources.namespace,
        patch,
        dry_run="All" if dry_run else None,
        field_manager=FIELD_MANAGER,
        _request_timeout=TIMEOUT_SECONDS,
    )


def explain(error: ApiException) -> str:
    try:
        return json.loads(error.body)["message"]
    except (TypeError, ValueError, KeyError):
        return f"{error.status} {error.reason}"


def settled(sources: Sources, name: str) -> dict | None:
    """The service once Kubernetes has taken the change in. A rollback, for one, gets a new revision."""
    deadline = time.monotonic() + SETTLE_SECONDS
    try:
        while True:
            deployment = read_deployment(sources, name)
            taken_in = (deployment.status.observed_generation or 0) >= deployment.metadata.generation
            if taken_in or time.monotonic() >= deadline:
                return fixes.service_of(sources, deployment).snapshot()
            time.sleep(0.5)
    except Exception:
        log.exception("could not read %s after changing it", name)
        return None


def handle(connection: Connection, sources: Sources, investigation_id: int) -> tuple[str, str | None]:
    """Apply a claimed fix, or refuse it, and complete its audit record. Returns the status and reason."""
    patch = before = None
    try:
        proposal, alert = approved(connection, sources, investigation_id)
        patch, service = plan(connection, sources, proposal, alert)
        before = service.snapshot()
        refuse_if_paused(connection)  # once more, in case a pause began during the checks
    except Refused as refusal:
        return finish(connection, investigation_id, "refused", str(refusal), patch, before)
    except Exception as error:  # nothing has been sent for real yet
        log.exception("investigation=%d could not be checked", investigation_id)
        reason = f"The checks could not be completed: {type(error).__name__}: {error}"
        return finish(connection, investigation_id, "refused", reason[:1000], patch, before)

    try:
        send(sources, service.name, patch, dry_run=False)
    except ApiException as error:
        unchanged = " Nothing was changed." if error.status and error.status < 500 else ""
        reason = f"Kubernetes refused the change: {explain(error)}.{unchanged}"
        return finish(connection, investigation_id, "failed", reason, patch, before)
    except Exception as error:
        reason = f"No answer came back, so the change may or may not have been made: {error}"
        return finish(connection, investigation_id, "failed", reason[:1000], patch, before)
    return finish(
        connection, investigation_id, "applied", None, patch, before, settled(sources, service.name)
    )


def finish(
    connection: Connection,
    investigation_id: int,
    status: str,
    reason: str | None,
    patch: list | None = None,
    before: dict | None = None,
    after: dict | None = None,
) -> tuple[str, str | None]:
    def json_or_null(value):
        return None if value is None else Jsonb(value)

    with connection.transaction():
        connection.execute(
            "UPDATE fixes SET status = %s, reason = %s, patch = %s, before = %s, after = %s,"
            " finished_at = now() WHERE investigation_id = %s",
            (
                status,
                reason,
                json_or_null(patch),
                json_or_null(before),
                json_or_null(after),
                investigation_id,
            ),
        )
        connection.execute(
            "UPDATE investigations SET status = %s WHERE id = %s", (f"fix_{status}", investigation_id)
        )
    return status, reason


def recover(connection: Connection) -> int:
    """Mark fixes that a stopped fixer left half-done as failed, for a person to check."""
    with connection.transaction():
        stopped = [
            investigation_id
            for (investigation_id,) in connection.execute(
                "UPDATE fixes SET status = 'failed', finished_at = now(), reason = %s"
                " WHERE status = 'applying' RETURNING investigation_id",
                ("The fixer stopped while handling this fix, so it may or may not have been made.",),
            )
        ]
        connection.execute("UPDATE investigations SET status = 'fix_failed' WHERE id = ANY(%s)", (stopped,))
    return len(stopped)


def fix_once(connection: Connection, sources: Sources, fixer: str) -> bool:
    """Handle the next approved fix. Returns False if there is nothing to do."""
    investigation_id = take(connection, fixer)
    if investigation_id is None:
        return False
    status, reason = handle(connection, sources, investigation_id)
    log.info("investigation=%d fix %s%s", investigation_id, status, f": {reason}" if reason else "")
    return True


def run(settings: Settings, stopping: threading.Event) -> None:
    kube = connect(settings, settings.fixer_account)
    sources = Sources(settings.namespace, kube, prometheus=None)
    fixer = whoami(kube)
    log.info("fixer started as %s, for deployments in %s", fixer, settings.namespace)
    while not stopping.is_set():
        try:
            with db.connect(settings) as connection:
                connection.autocommit = True
                if stopped := recover(connection):
                    log.warning("%d fix(es) were left half-done by an earlier run", stopped)
                while not stopping.is_set():
                    if not fix_once(connection, sources, fixer):
                        stopping.wait(POLL_SECONDS)
        except psycopg.OperationalError:
            log.exception("database connection lost")
            stopping.wait(POLL_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()
    stopping = threading.Event()
    # Kubernetes asks a pod to stop with SIGTERM. Finish the fix in hand first.
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    if settings.migrate_on_start:
        db.migrate(settings)
    run(settings, stopping)


if __name__ == "__main__":
    main()
