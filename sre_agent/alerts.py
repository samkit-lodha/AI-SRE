"""Alerts as Alertmanager reports them."""

from dataclasses import dataclass
from datetime import datetime

import httpx

# Labels that describe how the alert was collected rather than what is wrong.
_COLLECTION_LABELS = {"endpoint", "instance", "job", "prometheus", "service", "uid"}
# The cluster there was before step 10 (docs/scale.md). Records from before it name this one.
FIRST_CLUSTER = "ai-sre"


def service_from(labels: dict[str, str]) -> str:
    """The affected service. On alerts about a pod, the service label names the metrics collector."""
    return labels["container"] if "pod" in labels else labels["service"]


@dataclass(frozen=True)
class Alert:
    fingerprint: str
    labels: dict[str, str]
    annotations: dict[str, str]
    started_at: datetime
    # Where it came from, as the token its Alertmanager sent says: never from its own labels.
    cluster: str = FIRST_CLUSTER

    @property
    def name(self) -> str:
        return self.labels["alertname"]

    @property
    def service(self) -> str:
        return service_from(self.labels)

    @property
    def problem(self) -> str:
        """One kind of alert on one service, for example one alert per pod."""
        return f"{self.name}/{self.labels['namespace']}/{self.service}"

    def incident_key(self, by_service: bool = True) -> str:
        """The open incident this alert joins. By service, every alert about a service is one incident,
        whatever its kind. Otherwise each kind of alert on a service is an incident of its own."""
        return f"{self.labels['namespace']}/{self.service}" if by_service else self.problem

    @property
    def severity(self) -> str:
        return self.labels.get("severity", "unknown")

    def describe(self) -> dict:
        return {
            "alert": self.name,
            "service": self.service,
            "summary": self.annotations.get("summary", ""),
            "started": self.started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "labels": {k: v for k, v in self.labels.items() if k not in _COLLECTION_LABELS | {"alertname"}},
        }


def parse(payload: dict, cluster: str = FIRST_CLUSTER) -> Alert:
    return Alert(
        fingerprint=payload["fingerprint"],
        labels=payload["labels"],
        annotations=payload.get("annotations", {}),
        started_at=datetime.fromisoformat(payload["startsAt"]),
        cluster=cluster,
    )


def firing(alertmanager: httpx.Client | str, namespace: str, cluster: str = FIRST_CLUSTER) -> list[Alert]:
    """The alerts in `namespace` that a cluster's Alertmanager reports now. Given a client, for another
    cluster's Alertmanager reached through that cluster's API, or the address of one."""
    query = {"params": {"filter": f'namespace="{namespace}"'}, "timeout": 10}
    if isinstance(alertmanager, str):
        response = httpx.get(f"{alertmanager}/api/v2/alerts", **query)
    else:
        response = alertmanager.get("/api/v2/alerts", **query)
    response.raise_for_status()
    return [parse(payload, cluster) for payload in response.json()]
