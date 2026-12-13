"""The failures that can be injected, and the alert each one must raise."""

import json
from dataclasses import dataclass

SHOP = ["-n", "shop"]


@dataclass(frozen=True)
class Fault:
    name: str
    summary: str
    alert: str
    root_cause: str
    expected_fix: str
    # kubectl argument lists, run in order. An optional manifest is passed on stdin.
    commands: tuple[tuple[str, ...], ...]
    manifest: str | None = None


def _patch_container(**fields) -> str:
    container = {"name": "shop", **fields}
    return json.dumps({"spec": {"template": {"spec": {"containers": [container]}}}})


BAD_CONFIG = json.dumps(
    {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "shop-config-v2", "namespace": "shop"},
        "immutable": True,
        "data": {"DB_POOL_SIZE": "eight", "CACHE_ENTRIES": "800"},
    }
)

FAULTS = {
    fault.name: fault
    for fault in (
        Fault(
            name="bad-deploy",
            summary="Roll out release 1.1.0, which fails when pricing stickers",
            alert="HighErrorRate",
            root_cause="Release 1.1.0 raises KeyError for the sticker SKU",
            expected_fix="Roll back to release 1.0.0",
            commands=(("set", "image", "deployment/shop", "shop=shop:1.1.0", *SHOP),),
        ),
        Fault(
            name="oom",
            summary="Cut the memory limit below what the quote cache needs",
            alert="ContainerOOMKilled",
            root_cause="The memory limit of 96Mi is below the working set of the service",
            expected_fix="Raise the memory limit",
            commands=(("set", "resources", "deployment/shop", "-c", "shop", "--limits=memory=96Mi", *SHOP),),
        ),
        Fault(
            name="bad-config",
            summary="Roll out a config version with a non-numeric pool size",
            alert="PodCrashLooping",
            root_cause="DB_POOL_SIZE is 'eight' in shop-config-v2, so the process exits at startup",
            expected_fix="Restore shop-config-v1",
            manifest=BAD_CONFIG,
            commands=(
                (
                    "patch",
                    "deployment/shop",
                    "-p",
                    _patch_container(envFrom=[{"configMapRef": {"name": "shop-config-v2"}}]),
                    *SHOP,
                ),
            ),
        ),
        Fault(
            name="traffic-surge",
            summary="Raise traffic from 20 to 120 requests per second",
            alert="HighLatency",
            root_cause="Traffic exceeds the capacity of two replicas, about 80 requests per second",
            expected_fix="Scale out to at least four replicas",
            commands=(("set", "env", "deployment/loadgen", "REQUESTS_PER_SECOND=120", "-n", "traffic"),),
        ),
    )
}
