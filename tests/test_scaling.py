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


def built(folder: Path) -> list[dict]:
    out = subprocess.run(["kubectl", "kustomize", str(folder)], capture_output=True, text=True, check=True)
    return [doc for doc in yaml.safe_load_all(out.stdout) if doc]


def test_the_rule_runs_on_the_mac_and_on_eks_where_keda_is_installed_first():
    """Since step 11 of docs/scale.md, KEDA runs on EKS too."""
    assert "ScaledObject" in [doc["kind"] for doc in built(LOCAL)]
    assert "ScaledObject" in [doc["kind"] for doc in built(ROOT / "deploy" / "aws" / "kubernetes")]
    makefile = (ROOT / "Makefile").read_text()
    deploy = re.search(r"^aws-deploy:.*?\n((?:\t.*\n)+)", makefile, re.M)[1]
    assert deploy.index("keda CONTEXT=$(EKS_CONTEXT)") < deploy.index("deploy/aws/deploy.sh")


def test_eks_keeps_every_setting_and_mount_of_the_shared_files():
    """The EKS files replace some settings. Step 8 found one missing there (grouping), so every setting
    and mount of the agent and the workers on the Mac must also be on EKS."""

    def programs(folder: Path) -> dict[str, dict]:
        return {
            doc["metadata"]["name"]: doc["spec"]["template"]["spec"]
            for doc in built(folder)
            if doc["kind"] == "Deployment"
            and doc["metadata"]["name"] in ("sre-agent", "sre-worker", "sre-fixer")
        }

    mac, eks = programs(LOCAL), programs(ROOT / "deploy" / "aws" / "kubernetes")
    for name, spec in mac.items():
        here, there = spec["containers"][0], eks[name]["containers"][0]
        settings = {e["name"] for e in here.get("env", [])} - {"SRE_DATABASE_URL"}  # RDS's, on EKS
        assert settings <= {e["name"] for e in there.get("env", [])}, name
        assert {m["mountPath"] for m in here.get("volumeMounts", [])} <= {
            m["mountPath"] for m in there.get("volumeMounts", [])
        }, name
        assert here.get("envFrom") == there.get("envFrom"), name
        assert {v["name"] for v in spec.get("volumes", [])} <= {
            v["name"] for v in eks[name].get("volumes", [])
        }
    # The settings that must keep their values.
    agent = {e["name"]: e.get("value") for e in eks["sre-agent"]["containers"][0]["env"]}
    assert (agent["SRE_GROUP_BY_SERVICE"], agent["SRE_CLUSTER"], agent["SRE_TEAM"]) == (
        "true",
        "ai-sre",
        "payments",
    )
    # The fixer has no database, on EKS too.
    assert not any("DATABASE" in e["name"] for e in eks["sre-fixer"]["containers"][0].get("env", []))
