"""Deployment status, rollout history, pods and events from the Kubernetes API."""

from datetime import UTC, datetime

from kubernetes.client import ApiClient

from sre_agent.tools.base import (
    SENSITIVE_NAME,
    Arguments,
    ServiceName,
    Sources,
    Tool,
    ToolError,
    redact,
    timestamp,
)

MAX_REVISIONS = 6
MAX_PODS = 20
MAX_EVENTS = 20
REVISION = "deployment.kubernetes.io/revision"
REVISION_HISTORY = "deployment.kubernetes.io/revision-history"
_OLDEST = datetime.min.replace(tzinfo=UTC)


class ServiceArguments(Arguments):
    service: ServiceName


def read_deployment(sources: Sources, service: str):
    deployments = sources.kube.apps.list_namespaced_deployment(
        sources.namespace, field_selector=f"metadata.name={service}"
    ).items
    if not deployments:
        raise ToolError(f"There is no deployment named '{service}'")
    return deployments[0]


def list_pods(sources: Sources, deployment) -> list:
    selector = ",".join(f"{k}={v}" for k, v in (deployment.spec.selector.match_labels or {}).items())
    return sources.kube.core.list_namespaced_pod(sources.namespace, label_selector=selector).items


def describe_container(container) -> dict:
    resources = container.resources
    references = [
        f"{kind} {source.name}"
        for env_from in container.env_from or []
        for kind, source in (("ConfigMap", env_from.config_map_ref), ("Secret", env_from.secret_ref))
        if source
    ]
    return {
        "name": container.name,
        "image": container.image,
        "requests": (resources and resources.requests) or {},
        "limits": (resources and resources.limits) or {},
        "environment_from": references,
    }


def get_deployment(sources: Sources, arguments: ServiceArguments) -> dict:
    deployment = read_deployment(sources, arguments.service)
    status = deployment.status
    return {
        "name": deployment.metadata.name,
        "revision": (deployment.metadata.annotations or {}).get(REVISION),
        "replicas": {
            "wanted": deployment.spec.replicas,
            "ready": status.ready_replicas or 0,
            "on_latest_revision": status.updated_replicas or 0,
            "unavailable": status.unavailable_replicas or 0,
        },
        "containers": [describe_container(c) for c in deployment.spec.template.spec.containers],
        "conditions": [
            {
                "type": condition.type,
                "status": condition.status,
                "reason": condition.reason,
                "message": redact(condition.message or ""),
                "since": timestamp(condition.last_transition_time),
            }
            for condition in status.conditions or []
        ],
    }


def flatten(value, path: str = "") -> dict[str, str]:
    """Turn nested data into dotted paths. Named list items use their name, so order doesn't matter."""
    if isinstance(value, dict):
        items = [(key, item) for key, item in value.items()]
    elif isinstance(value, list):
        items = [
            (item.get("name", str(i)) if isinstance(item, dict) else str(i), item)
            for i, item in enumerate(value)
        ]
    else:
        hidden = path.endswith(".value") and SENSITIVE_NAME.search(path)
        return {path: "[redacted]" if hidden else redact(str(value))}
    flat = {}
    for key, item in items:
        flat |= flatten(item, f"{path}.{key}" if path else str(key))
    return flat


def compare(before: dict[str, str], after: dict[str, str]) -> list[dict]:
    return [
        {"field": field, "before": before.get(field), "after": after.get(field)}
        for field in sorted(before.keys() | after.keys())
        if before.get(field) != after.get(field)
    ]


def revision_numbers(replica_set) -> list[int]:
    """Every revision this record has been, oldest first.

    Going back to an earlier version reuses its ReplicaSet under a new revision number. Kubernetes
    keeps the old numbers in a separate annotation, and without them the history has gaps.
    """
    annotations = replica_set.metadata.annotations or {}
    earlier = [int(n) for n in annotations.get(REVISION_HISTORY, "").split(",") if n.strip()]
    return [*earlier, int(annotations[REVISION])]


def replica_sets(sources: Sources, deployment) -> list:
    """The deployment's ReplicaSets: one for each version of its pod template."""
    return [
        replica_set
        for replica_set in sources.kube.apps.list_namespaced_replica_set(sources.namespace).items
        if any(o.uid == deployment.metadata.uid for o in replica_set.metadata.owner_references or [])
        and REVISION in (replica_set.metadata.annotations or {})
    ]


def template_settings(template) -> dict[str, str]:
    """A pod template's annotations and spec, flattened so two versions can be compared."""
    spec = ApiClient().sanitize_for_serialization(template.spec)
    return flatten({"annotations": template.metadata.annotations or {}, "spec": spec})


def get_rollout_history(sources: Sources, arguments: ServiceArguments) -> dict:
    deployment = read_deployment(sources, arguments.service)
    by_revision = {
        number: replica_set
        for replica_set in replica_sets(sources, deployment)
        for number in revision_numbers(replica_set)
    }
    numbers = sorted(by_revision, reverse=True)

    def settings(replica_set) -> dict[str, str]:
        return template_settings(replica_set.spec.template)

    def rolled_out(number: int) -> str | None:
        """When a revision rolled out, or None if Kubernetes no longer knows."""
        replica_set = by_revision[number]
        if number == revision_numbers(replica_set)[0]:
            return timestamp(replica_set.metadata.creation_timestamp)
        if number != numbers[0]:
            return None
        # A reused record keeps its old creation time, so use the rollout's latest progress. Pod ages
        # don't work here: pods that survived a failed rollout are older than the rollback.
        progress = [c for c in deployment.status.conditions or [] if c.type == "Progressing"]
        return timestamp(progress[0].last_update_time) if progress else None

    revisions = []
    for number, previous in zip(numbers, [*numbers[1:], None], strict=True):
        replica_set = by_revision[number]
        revision = {
            "revision": number,
            "rolled_out": rolled_out(number),
            "images": [c.image for c in replica_set.spec.template.spec.containers],
        }
        if previous is not None:
            revision["compared_with"] = previous
            revision["changes"] = compare(settings(by_revision[previous]), settings(replica_set))
        revisions.append(revision)
        if len(revisions) == MAX_REVISIONS:
            break
    return {
        "revisions_newest_first": revisions,
        "older_revisions_not_shown": len(numbers) - len(revisions),
    }


def describe_state(state) -> dict | None:
    if state is None:
        return None
    if state.waiting:
        return {"state": "waiting", "reason": state.waiting.reason}
    if state.terminated:
        ended = state.terminated
        return {
            "state": "terminated",
            "reason": ended.reason,
            "exit_code": ended.exit_code,
            "started": timestamp(ended.started_at),
            "finished": timestamp(ended.finished_at),
        }
    if state.running:
        return {"state": "running", "since": timestamp(state.running.started_at)}
    return None


def event_time(event) -> datetime:
    series = event.series.last_observed_time if event.series else None
    return series or event.last_timestamp or event.event_time or event.first_timestamp or _OLDEST


def get_pods(sources: Sources, arguments: ServiceArguments) -> dict:
    deployment = read_deployment(sources, arguments.service)
    pods = list_pods(sources, deployment)
    pods.sort(key=lambda pod: pod.metadata.creation_timestamp, reverse=True)

    prefix = f"{arguments.service}-"
    events = [
        event
        for event in sources.kube.core.list_namespaced_event(sources.namespace).items
        if event.involved_object.name == arguments.service
        or (event.involved_object.name or "").startswith(prefix)
    ]
    events.sort(key=event_time, reverse=True)

    return {
        "pods": [
            {
                "name": pod.metadata.name,
                "phase": "Terminating" if pod.metadata.deletion_timestamp else pod.status.phase,
                "created": timestamp(pod.metadata.creation_timestamp),
                "containers": [
                    {
                        "name": container.name,
                        "image": container.image,
                        "ready": container.ready,
                        "restarts": container.restart_count,
                        "now": describe_state(container.state),
                        "last_exit": describe_state(container.last_state),
                    }
                    for container in pod.status.container_statuses or []
                ],
            }
            for pod in pods[:MAX_PODS]
        ],
        "pods_not_shown": max(0, len(pods) - MAX_PODS),
        "events_newest_first": [
            {
                "time": timestamp(event_time(event)),
                "type": event.type,
                "reason": event.reason,
                "object": f"{event.involved_object.kind}/{event.involved_object.name}",
                "message": redact(event.message or "")[:300],
                "count": (event.series.count if event.series else event.count) or 1,
            }
            for event in events[:MAX_EVENTS]
        ],
        "events_not_shown": max(0, len(events) - MAX_EVENTS),
    }


DEPLOYMENT = Tool(
    name="get_deployment",
    description=(
        "Get a service's current deployment: replicas wanted and ready, image, CPU and memory "
        "requests and limits, and rollout conditions."
    ),
    arguments=ServiceArguments,
    function=get_deployment,
)
ROLLOUTS = Tool(
    name="get_rollout_history",
    description=(
        "List a service's recent revisions and exactly what changed in each one, such as the image, "
        "configuration or limits. Use it to check whether a change came just before the problem."
    ),
    arguments=ServiceArguments,
    function=get_rollout_history,
)
PODS = Tool(
    name="get_pods",
    description=(
        "List a service's pods with readiness, restarts, current state and the reason for the last exit, "
        "plus recent Kubernetes events. Events are kept for about an hour."
    ),
    arguments=ServiceArguments,
    function=get_pods,
)
