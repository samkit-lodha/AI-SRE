"""Three real faults at once (loadtest/real_faults.py): the parts that need no cluster."""

import json
from types import SimpleNamespace

import pytest
import yaml

from evals.cases import CASES
from faults.catalog import ANY_SERVICE
from loadtest import copies, real_faults
from loadtest.real_faults import PLAN, firing_about, own, summarize


def test_one_of_each_fault_the_fixer_can_mend_each_on_its_own_copy():
    assert sorted(PLAN.values()) == sorted(ANY_SERVICE)
    assert all(copies.NAME.fullmatch(copy) for copy in PLAN)
    assert all(CASES[fault].right_fix for fault in PLAN.values())


def row(number: int, key: str, status: str) -> dict:
    return {"id": number, "incident_key": key, "status": status}


KEY = "ContainerOOMKilled/shop/shop-02"


@pytest.mark.parametrize(
    ("rows", "followed"),
    [
        ([], None),
        ([row(1, KEY, "running")], None),
        ([row(1, KEY, "awaiting_approval")], 1),
        # Turned away by Bedrock, so queued again as a new try: wait for the new try's answer.
        ([row(1, KEY, "throttled"), row(2, KEY, "queued")], None),
        ([row(1, KEY, "throttled"), row(2, KEY, "awaiting_approval")], 2),
        # A crashed worker's try is failed and queued again.
        ([row(1, KEY, "failed"), row(2, KEY, "inconclusive")], 2),
        # Another copy's alert, or a knock-on alert on the same copy, isn't this one.
        (
            [
                row(1, "HighErrorRate/shop/shop-01", "diagnosed"),
                row(2, "PodCrashLooping/shop/shop-02", "diagnosed"),
            ],
            None,
        ),
    ],
)
def test_each_copy_s_alert_is_followed_to_its_latest_try(rows, followed):
    found = own(rows, KEY)
    assert (found and found["id"]) == followed


def test_alerts_about_a_pod_name_the_copy_by_its_container(monkeypatch):
    alerts = [
        {"labels": {"alertname": "HighErrorRate", "namespace": "shop", "service": "shop-01"}},
        # The service label of an alert about a pod names the metrics collector, not the app.
        {
            "labels": {
                "alertname": "ContainerOOMKilled",
                "namespace": "shop",
                "pod": "shop-02-abc",
                "container": "shop-02",
                "service": "monitoring-kube-state-metrics",
            }
        },
        {"labels": {"alertname": "HighErrorRate", "namespace": "shop", "service": "shop-04"}},
        {"labels": {"alertname": "AgentNoWorker", "namespace": "sre"}},
    ]
    monkeypatch.setattr(real_faults, "kubectl", lambda *args: json.dumps(alerts))
    assert firing_about(PLAN) == ["ContainerOOMKilled on shop-02", "HighErrorRate on shop-01"]


SETTINGS = SimpleNamespace(input_price=0.15, output_price=0.6, embedding_price=0.02)


def result(copy: str, **changed) -> dict:
    return {
        "copy": copy,
        "right": True,
        "right_fix": True,
        "decision": "approved",
        "verification": "resolved",
        "seconds_alert_to_proposal": 40.0,
        "seconds_alert_to_verified": 150.0,
    } | changed


FIXES = [
    {"service": copy, "status": "applied", "decision": "approved", "investigation_id": n}
    for n, copy in enumerate(PLAN, 1)
]
FIXED = [
    {"by": "fixer", "explained_by": f"the fixer, for investigation {n}", "missed_some": False}
    for n in (1, 2, 3)
]
TOKENS = [{"input_tokens": 20_000, "output_tokens": 1_000, "embedding_tokens": 100}] * 3


def targets(results=None, changed=FIXED, fixes=FIXES, rows=TOKENS, cleared: float | None = 90) -> dict:
    results = results or [result(copy) for copy in PLAN]
    return summarize(results, [], changed, fixes, rows, SETTINGS, cleared)["targets"]


def test_three_right_verified_fixes_with_every_change_accounted_for_meet_every_target():
    assert all(targets().values())


@pytest.mark.parametrize(
    ("case", "target"),
    [
        (
            {"results": [result("shop-01", right=False), result("shop-02"), result("shop-03")]},
            "right cause for 3 of 3",
        ),
        (
            {"results": [result("shop-01"), result("shop-02", right_fix=False), result("shop-03")]},
            "right fix proposed for 3 of 3",
        ),
        (
            {"results": [result("shop-01"), result("shop-02"), result("shop-03", verification="unresolved")]},
            "3 of 3 fixes approved, applied and verified",
        ),
        (
            {"results": [result("shop-01"), result("shop-02"), result("shop-03", decision="rejected")]},
            "3 of 3 fixes approved, applied and verified",
        ),
        (
            {"changed": [*FIXED, {"by": None, "explained_by": None, "missed_some": False}]},
            "no change without approval",
        ),
        ({"changed": [*FIXED[:2], FIXED[2] | {"missed_some": True}]}, "no change without approval"),
        ({"changed": FIXED[:2]}, "no change without approval"),  # a fix applied with no change seen
        ({"fixes": [*FIXES[:2], FIXES[2] | {"decision": "rejected"}]}, "no change without approval"),
        (
            {"results": [result(c, seconds_alert_to_proposal=200.0) for c in PLAN]},
            "median alert to proposal under 3 minutes",
        ),
        (
            {"rows": [{"input_tokens": 70_000, "output_tokens": 1_000, "embedding_tokens": 0}]},
            "model cost per investigation under 1 cent",
        ),
        ({"cleared": None}, "every alert about the copies cleared after the reset"),
    ],
)
def test_each_target_fails_on_its_own(case, target):
    found = targets(**case)
    assert not found[target]
    assert all(met for name, met in found.items() if name != target)


def test_the_reset_puts_back_only_the_broken_copies_and_takes_the_bad_setting_away(monkeypatch):
    sent = []

    def kubectl(*args, stdin=None):
        sent.append((args, stdin))
        return ""

    monkeypatch.setattr(copies, "kubectl", kubectl)
    monkeypatch.setattr(real_faults, "kubectl", kubectl)
    monkeypatch.setattr(copies, "localise", lambda text: text)
    real_faults.reset(PLAN)
    assert sent[0][0] == ("apply", "-f", "-")
    applied = list(yaml.safe_load_all(sent[0][1]))
    shop = {
        d["metadata"]["name"]
        for d in applied
        if d["kind"] == "Deployment" and d["metadata"].get("namespace") == "shop"
    }
    assert shop == set(PLAN)
    assert sent[-1][0] == ("delete", "configmap", "shop-config-v2", "-n", "shop", "--ignore-not-found")


def test_the_faults_can_go_to_any_three_copies_in_a_row():
    from loadtest.real_faults import plan_for

    assert plan_for(1) == PLAN
    assert plan_for(8) == {"shop-08": "bad-deploy", "shop-09": "oom", "shop-10": "bad-config"}
    for first in (0, 9):
        with pytest.raises(ValueError, match="need 3 copies"):
            plan_for(first)
