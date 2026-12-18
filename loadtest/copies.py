"""Copies of the sample app for load tests: shop-01 to shop-10 in the `shop` namespace (docs/scale.md).

Each copy is made from the shop's own files with the names changed: one pod, its own Service and
ServiceMonitor, so Prometheus labels its metrics with its own name, and light traffic of its own. Its
container is named after it too, because an alert about a pod names the service by its container. The
copies share the shop's settings (the shop-config-v1 ConfigMap) and its images, and they need no new
rights: the agent may read, and the fixer may patch, any deployment in `shop`."""

import json
import re
from collections.abc import Iterable

import yaml

from faults.cli import MANIFESTS, kubectl, localise

COPIES = 10
# Requests a second to each copy: enough for its error rate and latency to be measured.
RATE = 2
NAME = re.compile(r"shop-\d{2}")


def name(number: int) -> str:
    return f"shop-{number:02d}"


def _documents(file: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((MANIFESTS / file).read_text()) if d]


def _only(documents: list[dict], kind: str) -> dict:
    (found,) = [d for d in documents if d["kind"] == kind]
    return found


def manifests(number: int) -> list[dict]:
    """The objects of one copy: its deployment, service, metrics collection and traffic."""
    copy = name(number)
    shop = _documents("shop.yaml")
    deployment, service = _only(shop, "Deployment"), _only(shop, "Service")
    monitor = _only(_documents("monitor.yaml"), "ServiceMonitor")
    loadgen = _only(_documents("loadgen.yaml"), "Deployment")

    deployment["metadata"] |= {"name": copy, "labels": {"app": copy}}
    deployment["spec"] |= {"replicas": 1, "selector": {"matchLabels": {"app": copy}}}
    deployment["spec"]["template"]["metadata"]["labels"] = {"app": copy}
    deployment["spec"]["template"]["spec"]["containers"][0]["name"] = copy

    service["metadata"] |= {"name": copy, "labels": {"app": copy}}
    service["spec"]["selector"] = {"app": copy}

    monitor["metadata"]["name"] = copy
    monitor["spec"]["selector"] = {"matchLabels": {"app": copy}}

    traffic = f"loadgen-{copy}"
    loadgen["metadata"]["name"] = traffic
    loadgen["spec"]["selector"] = {"matchLabels": {"app": traffic}}
    loadgen["spec"]["template"]["metadata"]["labels"] = {"app": traffic}
    loadgen["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "TARGET_URL", "value": f"http://{copy}.shop.svc.cluster.local"},
        {"name": "REQUESTS_PER_SECOND", "value": str(RATE)},
    ]
    return [deployment, service, monitor, loadgen]


def existing() -> list[str]:
    """The copies in the cluster now."""
    names = kubectl("get", "deployments", "-n", "shop", "-o", "jsonpath={.items[*].metadata.name}").split()
    return sorted(n for n in names if NAME.fullmatch(n))


def create(count: int) -> None:
    """Make the copies, or bring them back to their first state, and wait until each one is ready."""
    restore(range(1, count + 1))


def restore(numbers: Iterable[int]) -> None:
    """Make these copies, or bring them back to their first state, and wait until each one is ready.
    Copies left as they were don't change."""
    numbers = list(numbers)
    documents = [d for number in numbers for d in manifests(number)]
    kubectl("apply", "-f", "-", stdin=localise(yaml.safe_dump_all(documents, sort_keys=False)))
    for number in numbers:
        kubectl("rollout", "status", f"deployment/{name(number)}", "-n", "shop", "--timeout=300s")
        kubectl("rollout", "status", f"deployment/loadgen-{name(number)}", "-n", "traffic", "--timeout=300s")


def delete() -> list[str]:
    """Delete every copy and its traffic. Returns the copies deleted."""
    copies = existing()
    if copies:
        kubectl("delete", "deployment,service,servicemonitor", "-n", "shop", *copies, "--ignore-not-found")
        kubectl(
            "delete", "deployment", "-n", "traffic", *(f"loadgen-{c}" for c in copies), "--ignore-not-found"
        )
    return copies


def pods(copy: str) -> list[dict]:
    """The copy's pods: name and uid, as an alert about a pod carries them."""
    found = json.loads(kubectl("get", "pods", "-n", "shop", "-l", f"app={copy}", "-o", "json"))["items"]
    return [{"pod": p["metadata"]["name"], "uid": p["metadata"]["uid"]} for p in found]


def generations() -> dict[str, int]:
    """Every deployment in `shop`, with the number Kubernetes adds one to at each change of its spec."""
    found = json.loads(kubectl("get", "deployments", "-n", "shop", "-o", "json"))["items"]
    return {d["metadata"]["name"]: d["metadata"]["generation"] for d in found}
