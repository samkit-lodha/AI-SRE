"""Alerts as Alertmanager reports them."""

from dataclasses import dataclass
from datetime import datetime

import httpx

# Labels that describe how the alert was collected rather than what is wrong.
_COLLECTION_LABELS = {"endpoint", "instance", "job", "prometheus", "service", "uid"}


def service_from(labels: dict[str, str]) -> str:
    """The affected service. On alerts about a pod, the service label names the metrics collector."""
    return labels["container"] if "pod" in labels else labels["service"]


@dataclass(frozen=True)
class Alert:
    fingerprint: str
    labels: dict[str, str]
    annotations: dict[str, str]
    started_at: datetime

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


def parse(payload: dict) -> Alert:
    return Alert(
        fingerprint=payload["fingerprint"],
        labels=payload["labels"],
        annotations=payload.get("annotations", {}),
        started_at=datetime.fromisoformat(payload["startsAt"]),
    )


def firing(alertmanager_url: str, namespace: str) -> list[Alert]:
    response = httpx.get(
        f"{alertmanager_url}/api/v2/alerts", params={"filter": f'namespace="{namespace}"'}, timeout=10
    )
    response.raise_for_status()
    return [parse(payload) for payload in response.json()]
