"""KEDA's rule for the workers (deploy/local/agent/scaling.yaml) against the plan in docs/scale.md, section
4: 1 to 4 workers, 2 items of work each, back down after 5 minutes. No cluster is needed, only kubectl
to build the EKS files."""

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / "deploy" / "local"


def rule() -> dict:
    return yaml.safe_load((LOCAL / "agent" / "scaling.yaml").read_text())


def test_the_rule_is_the_plan():
    spec = rule()["spec"]
    assert spec["scaleTargetRef"]["name"] == "sre-worker"
    assert (spec["minReplicaCount"], spec["maxReplicaCount"]) == (1, 4)
    assert spec["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]["scaleDown"] == {
        "stabilizationWindowSeconds": 300
    }
    (trigger,) = spec["triggers"]
    assert trigger["type"] == "prometheus"
    assert trigger["metadata"]["threshold"] == "2"
    assert trigger.get("metricType", "AverageValue") == "AverageValue"  # ready work / 2 = workers


def test_it_scales_on_the_work_ready_from_the_agent_s_own_prometheus():
    metadata = rule()["spec"]["triggers"][0]["metadata"]
    # The largest of the agent's copies, which all report the same total (dashboard.yaml).
    assert metadata["query"] == 'max(sre_work_ready{namespace="sre", job="sre-agent"})'
    worker = (LOCAL / "agent" / "worker.yaml").read_text()
    prometheus = re.search(r"SRE_PROMETHEUS_URL\s+value: http://([\w-]+)\.monitoring:9090", worker)[1]
    assert metadata["serverAddress"] == f"http://{prometheus}.monitoring.svc:9090"


def test_a_missing_number_falls_back_and_never_scales_down():
    spec = rule()["spec"]
    # An empty answer is a failure, not "no work", so the fallback applies when Prometheus or the agent
    # is down.
    assert spec["triggers"][0]["metadata"]["ignoreNullValues"] == "false"
    assert spec["fallback"] == {"failureThreshold": 3, "replicas": 2, "behavior": "currentReplicasIfHigher"}


def test_nothing_else_sets_how_many_workers_run():
    worker = yaml.safe_load((LOCAL / "agent" / "worker.yaml").read_text())
    assert "replicas" not in worker["spec"]  # applying the file would undo KEDA's choice


def test_keda_is_installed_at_a_fixed_version_before_the_agent():
    makefile = (ROOT / "Makefile").read_text()
    assert re.search(r"^KEDA_VERSION\s*:=\s*\d+\.\d+\.\d+$", makefile, re.M)
    assert "--version $(KEDA_VERSION)" in makefile
    up = re.search(r"^up: (.*) ##", makefile, re.M)[1].split()
    assert up.index("keda") < up.index("agent")


def test_the_rule_runs_on_the_mac_but_not_yet_on_eks():
    """KEDA comes to EKS at step 11. Until then, applying a ScaledObject there would fail."""

    def kinds(folder: Path) -> list[str]:
        built = subprocess.run(
            ["kubectl", "kustomize", str(folder)], capture_output=True, text=True, check=True
        )
        return [doc["kind"] for doc in yaml.safe_load_all(built.stdout) if doc]

    assert "ScaledObject" in kinds(LOCAL)
    assert "ScaledObject" not in kinds(ROOT / "deploy" / "aws" / "kubernetes")
