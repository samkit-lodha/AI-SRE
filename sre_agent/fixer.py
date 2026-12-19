"""The fixer: applies fixes that a person approved, and nothing else.

It is a program of its own, with its own Kubernetes identity (sre/fixer), and one runs in each cluster.
That identity can change deployments in the shop namespace and read their ReplicaSets, which a rollback
needs, and nothing more. The agent that investigates can only read, and never holds this identity.

It works from its own cluster alone (docs/scale.md, step 10). It has no way into the database, which
holds every team's records, and the central service has no way to change the cluster's apps. In the
cluster it reads three kinds of object:
- Proposals, which the agent posts. One the agent recorded as approved names who approved it.
- Decisions, which people make with their own sign-in (sre_agent/decisions.py).
- Fixes, its own record of each fix: made before anything is checked, so that no fix is taken twice, and
  finished with what was done. Only the fixer can write them, and a finished one can't be changed. The
  agent reads them back into the database, and the verifier takes over from there.

The fixer trusts neither the agent nor the Proposal. For each approved fix it checks again, in order:
1. A person approved it before its 30 minutes to decide ran out, and they haven't run out since. That
   person's approval of exactly this fix is in the cluster as a Decision object, which only a person can
   make, which carries the name Kubernetes knows them by, and which the agent recorded.
2. Fixes in this cluster aren't paused.
3. An alert about the service is still firing, as this cluster's own Alertmanager reports.
4. The fix is for the alert's own service, and the fixer hasn't changed that service in 10 minutes, as
   its own records in the cluster show.
5. The action is one of the three allowed, and the proposal is complete.
6. The service is as it was when the fix was proposed: same revision, pods and memory limit.
7. The fix is within the same limits the proposal had to meet, and a rollback doesn't undo a fix this
   fixer applied, as its records show: it may not return to a revision a fix moved the service away from.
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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from kubernetes.client import ApiClient, ApiException, CustomObjectsApi
from pydantic import ValidationError

from sre_agent import alerts, decisions, fixes, store
from sre_agent.decisions import GROUP, LABEL, NAMESPACE, VERSION
from sre_agent.kube import connect, whoami
from sre_agent.settings import Settings
from sre_agent.tools import Sources, ToolError
from sre_agent.tools.workloads import REVISION, read_deployment, replica_sets

ACTIONS = ("rollback", "set_memory_limit", "scale")
MINUTES_BETWEEN_CHANGES = 10  # to the same service
POLL_SECONDS = 2
SETTLE_SECONDS = 10  # how long to wait for Kubernetes to take a change in, before recording it
TIMEOUT_SECONDS = 10  # for each change sent to Kubernetes
# Its finished records are deleted after this long, once the agent has read them back.
KEEP = timedelta(days=1)
TIDY_SECONDS = 600
# Kubernetes adds this label to each ReplicaSet's copy of the template. It isn't part of the deployment.
HASH_LABEL = "pod-template-hash"
# Kubernetes records this name against every field the fixer changes, so its changes can be told
# apart from anyone else's in the deployment's own record.
FIELD_MANAGER = "sre-fixer"
WHAT_A_FIX_CHANGES = {"revision": "revision", "replicas": "pods", "memory_limit": "memory limit"}
STOPPED = "The fixer stopped while handling this fix, so it may or may not have been made."

log = logging.getLogger("sre_agent.fixer")


class Refused(Exception):
    """Why a fix was not applied. Nothing was changed."""


@dataclass(frozen=True)
class World:
    """All the fixer reads and changes, in its own cluster."""

    sources: Sources  # the deployments, as the fixer's own identity
    alertmanager: httpx.Client  # this cluster's own
    fixer: str  # the identity Kubernetes knows the fixer by

    @property
    def custom(self) -> CustomObjectsApi:
        return self.sources.kube.custom


def now() -> datetime:
    return datetime.now(UTC)


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _list(custom: CustomObjectsApi, plural: str) -> list[dict]:
    return custom.list_namespaced_custom_object(GROUP, VERSION, NAMESPACE, plural)["items"]


def created(item: dict) -> datetime:
    return datetime.fromisoformat(item["metadata"]["creationTimestamp"])


def waiting(custom: CustomObjectsApi) -> list[dict]:
    """The proposals the agent recorded as approved that have no record of the fixer's yet, oldest
    approval first."""
    taken = {item["metadata"]["name"] for item in _list(custom, "fixes")}
    approved = [
        item
        for item in _list(custom, "proposals")
        if item["spec"].get("approvedBy") and item["metadata"]["name"] not in taken
    ]
    return sorted(
        approved, key=lambda item: (item["spec"].get("approvedAt", ""), item["spec"]["investigation"])
    )


def take(world: World, proposal: dict) -> bool:
    """Claim a fix by starting its record, named after its proposal. Returns False if it has one
    already: a fix with a record is never taken again."""
    spec = proposal["spec"]
    try:
        fix = json.loads(spec["proposal"])
    except (KeyError, TypeError, ValueError):
        fix = {}
    if not isinstance(fix, dict):
        fix = {}
    body = {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "Fix",
        "metadata": {"name": proposal["metadata"]["name"], "labels": {LABEL: str(spec["investigation"])}},
        "spec": {
            "investigation": spec["investigation"],
            # As the proposal names them, before any check.
            "service": str(fix.get("service", "")),
            "action": str(fix.get("action", "")),
            "fixer": world.fixer,
            "state": "applying",
        },
    }
    try:
        world.custom.create_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "fixes", body)
    except ApiException as error:
        if error.status == 409:
            return False
        raise
    return True


def approved(world: World, proposal: dict, at: datetime) -> tuple[dict, str]:
    """The fix and the service its alert is about, if a person approved it in time, the agent recorded
    their approval, and it is still wanted."""
    spec = proposal["spec"]
    investigation_id = spec["investigation"]
    try:
        fix = json.loads(spec["proposal"])
        deadline = datetime.fromisoformat(spec["expiresAt"])
    except (KeyError, TypeError, ValueError):
        raise Refused("The proposal can't be read.") from None
    by = spec.get("approvedBy")
    if not by:
        raise Refused("Nobody approved it.")
    try:
        decisions.approval_in_cluster(world.custom, investigation_id, by, fix, deadline)
    except decisions.Refused as refusal:
        raise Refused(str(refusal)) from None
    if at >= deadline:
        raise Refused(
            f"Its {store.DECISION_MINUTES} minutes ran out before it could be applied,"
            " so it may no longer fit."
        )
    refuse_if_paused(spec)
    service = spec.get("alertService", "")
    refuse_if_cleared(world, service)
    return fix, service


def refuse_if_paused(spec: dict) -> None:
    """The agent marks every proposal in a paused cluster, saying by whom, since when and why."""
    if pause := spec.get("paused"):
        raise Refused(pause)


def refuse_if_cleared(world: World, service: str) -> None:
    """A fix is applied only while an alert about its service still fires, as this cluster's own
    Alertmanager reports."""
    try:
        firing = alerts.firing(world.alertmanager, world.sources.namespace)
    except httpx.HTTPError as error:
        raise Refused(
            f"Alertmanager could not be asked whether the alert still fires: {type(error).__name__}"
        ) from None

    def about(alert: alerts.Alert) -> bool:
        try:
            return alert.service == service
        except KeyError:
            return False

    if not any(about(alert) for alert in firing):
        raise Refused("The alert cleared before the fix could be applied, so it isn't needed.")


def refuse_if_changed_recently(records: list[dict], service: str, at: datetime) -> None:
    """At most one change to a service every 10 minutes, as the fixer's own records show. A failed
    change counts, as it may have been made."""
    recent = [
        record
        for record in records
        if record["spec"].get("service") == service
        and record["spec"].get("state") in ("applied", "failed")
        and at - created(record) < timedelta(minutes=MINUTES_BETWEEN_CHANGES)
    ]
    if recent:
        latest = max(recent, key=created)
        minutes = int((at - created(latest)).total_seconds() // 60)
        ago = f"{minutes} min ago" if minutes else "less than a minute ago"
        raise Refused(
            f"The fixer changed {service} {ago}, for investigation {latest['spec']['investigation']}."
            f" At most one change per service every {MINUTES_BETWEEN_CHANGES} minutes."
        )


def applied(records: list[dict], service: str) -> list[fixes.Applied]:
    """The fixes this fixer applied to a service, from its records. It keeps them for a day after the
    agent has read them back (tidy), so this covers at least the last day. The agent checks the whole
    history, from the database."""
    found = []
    for record in records:
        spec = record["spec"]
        if spec.get("service") != service or spec.get("state") != "applied":
            continue
        try:
            before = json.loads(spec.get("before") or "{}")
            finished = datetime.fromisoformat(spec["finishedAt"])
            if finished.tzinfo is None:
                continue  # not a time this fixer wrote: it always gives UTC
            found.append(fixes.Applied(int(spec["investigation"]), str(spec.get("action")), before, finished))
        except (KeyError, TypeError, ValueError):
            continue  # not a record this fixer finished
    return found


def plan(
    world: World, proposal: dict, alert_service: str, records: list[dict], at: datetime
) -> tuple[list, fixes.Service]:
    """Check the fix against the rules and the service as it is now, then have Kubernetes check the
    change in a dry run. Returns the change to make and the service it was checked against."""
    sources = world.sources
    if not isinstance(proposal, dict):
        raise Refused("The proposal can't be read.")
    name = proposal.get("service")
    if name != alert_service:
        raise Refused(f"The fix is for the service {name!r}, but the alert is about {alert_service!r}.")
    refuse_if_changed_recently(records, name, at)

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
    current = service.snapshot()
    if changed := [
        f"{label} {before.get(key)} -> {current[key]}"
        for key, label in WHAT_A_FIX_CHANGES.items()
        if before.get(key) != current[key]
    ]:
        raise Refused(f"{name} has changed since the fix was proposed: {'; '.join(changed)}.")
    if problems := fixes.check(form, service, fixes.moved_away(applied(records, name), service)):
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


def still_unpaused(world: World, name: str) -> None:
    """Read the proposal again, in case a pause began during the checks."""
    try:
        proposal = world.custom.get_namespaced_custom_object(GROUP, VERSION, NAMESPACE, "proposals", name)
    except ApiException as error:
        raise Refused(f"The proposal could not be read again before the change: {explain(error)}") from None
    refuse_if_paused(proposal["spec"])


def handle(world: World, proposal: dict) -> tuple[str, str | None]:
    """Apply a claimed fix, or refuse it, and finish its record. Returns the status and reason."""
    name = proposal["metadata"]["name"]
    patch = before = None
    try:
        fix, alert_service = approved(world, proposal, now())
        patch, service = plan(world, fix, alert_service, _list(world.custom, "fixes"), now())
        before = service.snapshot()
        still_unpaused(world, name)  # once more, in case a pause began during the checks
    except Refused as refusal:
        return finish(world, name, "refused", str(refusal), patch, before)
    except Exception as error:  # nothing has been sent for real yet
        log.exception("%s could not be checked", name)
        reason = f"The checks could not be completed: {type(error).__name__}: {error}"
        return finish(world, name, "refused", reason[:1000], patch, before)

    try:
        send(world.sources, service.name, patch, dry_run=False)
    except ApiException as error:
        unchanged = " Nothing was changed." if error.status and error.status < 500 else ""
        reason = f"Kubernetes refused the change: {explain(error)}.{unchanged}"
        return finish(world, name, "failed", reason, patch, before)
    except Exception as error:
        reason = f"No answer came back, so the change may or may not have been made: {error}"
        return finish(world, name, "failed", reason[:1000], patch, before)
    return finish(world, name, "applied", None, patch, before, settled(world.sources, service.name))


def finish(
    world: World,
    name: str,
    status: str,
    reason: str | None,
    patch: list | None = None,
    before: dict | None = None,
    after: dict | None = None,
) -> tuple[str, str | None]:
    """Finish the fix's record. Once finished, the record can't be changed."""

    def text(value) -> str | None:
        return None if value is None else json.dumps(value, separators=(",", ":"))

    spec = {
        "state": status,
        "reason": reason,
        "patch": text(patch),
        "before": text(before),
        "after": text(after),
        "finishedAt": stamp(now()),
    }
    world.custom.patch_namespaced_custom_object(
        GROUP, VERSION, NAMESPACE, "fixes", name, {"spec": {k: v for k, v in spec.items() if v is not None}}
    )
    return status, reason


def recover(world: World) -> int:
    """Mark fixes that a stopped fixer left half-done as failed, for a person to check. Only one fixer
    runs in a cluster, so any record still being applied when it starts was left by one that stopped."""
    stopped = [item for item in _list(world.custom, "fixes") if item["spec"].get("state") == "applying"]
    for item in stopped:
        finish(world, item["metadata"]["name"], "failed", STOPPED)
    return len(stopped)


def tidy(world: World, at: datetime | None = None) -> int:
    """Delete finished records older than KEEP that the agent has read back: their proposal is gone.
    Returns how many were deleted."""
    at = at or now()
    posted = {item["metadata"]["name"] for item in _list(world.custom, "proposals")}
    old = [
        item
        for item in _list(world.custom, "fixes")
        if item["spec"].get("state") in decisions.FIX_RESULTS
        and item["metadata"]["name"] not in posted
        and at
        - datetime.fromisoformat(item["spec"].get("finishedAt") or item["metadata"]["creationTimestamp"])
        > KEEP
    ]
    for item in old:
        world.custom.delete_namespaced_custom_object(
            GROUP, VERSION, NAMESPACE, "fixes", item["metadata"]["name"]
        )
    return len(old)


def fix_once(world: World) -> bool:
    """Handle the next approved fix. Returns False if there is nothing to do."""
    for proposal in waiting(world.custom):
        if not take(world, proposal):
            continue
        status, reason = handle(world, proposal)
        log.info(
            "investigation=%d fix %s%s",
            proposal["spec"]["investigation"],
            status,
            f": {reason}" if reason else "",
        )
        return True
    return False


def connect_world(settings: Settings) -> World:
    kube = connect(settings, settings.fixer_account)
    return World(
        Sources(settings.namespace, kube, prometheus=None),
        httpx.Client(base_url=settings.alertmanager_url, timeout=TIMEOUT_SECONDS),
        whoami(kube),
    )


def run(settings: Settings, stopping: threading.Event, world: World | None = None) -> None:
    """Keep applying approved fixes until told to stop. After any failure, such as the cluster's API
    being out of reach, it starts again by marking what it left half-done."""
    world = world or connect_world(settings)
    log.info("fixer started as %s, for deployments in %s", world.fixer, settings.namespace)
    starting, tidied, last_error = True, 0.0, None
    while not stopping.is_set():
        try:
            if starting:
                if stopped := recover(world):
                    log.warning("%d fix(es) were left half-done by an earlier run", stopped)
                starting = False
            if time.monotonic() - tidied >= TIDY_SECONDS:
                tidy(world)
                tidied = time.monotonic()
            last_error = None
            if not fix_once(world):
                stopping.wait(POLL_SECONDS)
        except Exception as error:
            if (problem := f"{type(error).__name__}: {error}") != last_error:
                log.warning("could not handle fixes: %s", problem[:500])
                last_error = problem
            starting = True
            stopping.wait(POLL_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    stopping = threading.Event()
    # Kubernetes asks a pod to stop with SIGTERM. Finish the fix in hand first.
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    run(settings, stopping)


if __name__ == "__main__":
    main()
