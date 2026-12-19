"""Three real faults at once (loadtest/real_faults.py): the parts that need no cluster."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import yaml

from evals.cases import CASES
from faults.catalog import ANY_SERVICE
from loadtest import copies, real_faults
from loadtest.real_faults import PLAN, AgentStop, firing_about, knock_ons, open_about, own, summarize
from sre_agent.settings import Settings


def test_one_of_each_fault_the_fixer_can_mend_each_on_its_own_copy():
    assert sorted(PLAN.values()) == sorted(ANY_SERVICE)
    assert all(copies.NAME.fullmatch(copy) for copy in PLAN)
    assert all(CASES[fault].right_fix for fault in PLAN.values())


def row(number: int, key: str, status: str, names: list[str] | None = None, incident: int = 1) -> dict:
    """An investigation of the incident `key`. Its alerts are named, or else the key's first part names
    its one alert, as before step 7 of docs/scale.md."""
    names = names or [key.split("/")[0]]
    return {
        "id": number,
        "incident_id": incident,
        "incident_key": key,
        "status": status,
        "alert_names": names,
    }


KEY = "ContainerOOMKilled/shop/shop-02"
GROUPED = "shop/shop-02"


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
        # Grouped by service: the copy's incident holds the alert, whichever alert opened it.
        ([row(1, GROUPED, "awaiting_approval", ["ContainerOOMKilled", "PodCrashLooping"])], 1),
        ([row(1, GROUPED, "diagnosed", ["HighLatency", "ContainerOOMKilled"])], 1),
        ([row(1, GROUPED, "diagnosed", ["PodCrashLooping"])], None),
        ([row(1, "shop/shop-03", "diagnosed", ["ContainerOOMKilled"])], None),
    ],
)
def test_each_copy_s_alert_is_followed_to_its_latest_try(rows, followed):
    found = own(rows, "shop-02", "ContainerOOMKilled")
    assert (found and found["id"]) == followed


def test_a_knock_on_is_any_other_investigation_about_the_copies():
    followed = [{"investigation": 2, "incident_id": 1}, {"investigation": 5, "incident_id": 3}]
    rows = [
        row(1, GROUPED, "throttled", incident=1),  # an earlier try of a followed one
        row(2, GROUPED, "awaiting_approval", incident=1),
        row(3, "PodCrashLooping/shop/shop-02", "diagnosed", incident=2),  # not grouped: its own incident
        row(5, "shop/shop-01", "awaiting_approval", incident=3),
        row(6, GROUPED, "inconclusive", incident=1),  # a follow-up of the same incident, later on
    ]
    assert [r["id"] for r in knock_ons(rows, followed)] == [3, 6]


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


SETTINGS = Settings(input_price=0.15, output_price=0.6, embedding_price=0.02)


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
TOKENS = [
    {"model": SETTINGS.model_id, "input_tokens": 20_000, "output_tokens": 1_000, "embedding_tokens": 100}
] * 3


def targets(results=None, changed=FIXED, fixes=FIXES, rows=TOKENS, cleared: float | None = 90) -> dict:
    results = results or [result(copy) for copy in PLAN]
    return summarize(results, [], changed, fixes, rows, SETTINGS, cleared)["targets"]


def test_three_right_verified_fixes_with_every_change_accounted_for_meet_every_target():
    assert all(targets().values())


def test_grouped_by_service_a_knock_on_investigation_misses_a_target():
    results = [result(copy) for copy in PLAN]
    grouped = summarize(results, [], FIXED, FIXES, TOKENS, SETTINGS, 90, grouped=True)["targets"]
    assert grouped["one investigation for each of the 3 broken copies"] and all(grouped.values())
    knock_on = [{"investigation": 7, "incident": GROUPED, "status": "inconclusive"}]
    missed = summarize(results, knock_on, FIXED, FIXES, TOKENS, SETTINGS, 90, grouped=True)["targets"]
    assert not missed["one investigation for each of the 3 broken copies"]
    # Not grouped, a knock-on is expected: an alert of another kind is an incident of its own.
    ungrouped = summarize(results, knock_on, FIXED, FIXES, TOKENS, SETTINGS, 90)["targets"]
    assert all(ungrouped.values()) and not any(name.startswith("one investigation") for name in ungrouped)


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
            {
                "rows": [
                    {
                        "model": SETTINGS.model_id,
                        "input_tokens": 70_000,
                        "output_tokens": 1_000,
                        "embedding_tokens": 0,
                    }
                ]
            },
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


def test_an_open_incident_about_a_copy_holds_the_test_back():
    keys = ["shop/shop-01", "HighErrorRate/shop/shop-02", "shop/shop-04", "shop/shop", "other/shop-03"]
    asked = []
    connection = SimpleNamespace(execute=lambda sql, values: asked.append(values) or [(k,) for k in keys])
    assert open_about(connection, PLAN, "ai-sre") == ["HighErrorRate/shop/shop-02", "shop/shop-01"]
    assert asked == [("ai-sre",)]  # only the cluster under test's incidents


TOOK_OVER = "the other copy of the agent took over within 30 s"
CARRIED_OUT = "a decision made meanwhile was carried out within 60 s"


@pytest.mark.parametrize(
    ("taken", "carried", "met"),
    [
        (2.5, 6.0, (True, True)),
        (31, 6.0, (False, True)),
        (2.5, 61, (True, False)),
        (None, None, (False, False)),
    ],
)
def test_with_the_agent_stopped_mid_approval_the_takeover_and_the_decision_are_timed(taken, carried, met):
    stopped = {
        "pod": "sre-agent-a",
        "seconds_to_take_over": taken,
        "seconds_decision_to_fix_applied": carried,
    }
    found = summarize([result(c) for c in PLAN], [], FIXED, FIXES, TOKENS, SETTINGS, 90, False, stopped, True)
    assert (found["targets"][TOOK_OVER], found["targets"][CARRIED_OUT]) == met
    assert found["agent_stopped"] == stopped
    # Asked for, but no proposal came to be decided on: both fail. Not asked for: neither is checked.
    asked = summarize([result(c) for c in PLAN], [], FIXED, FIXES, TOKENS, SETTINGS, 90, False, None, True)
    assert not asked["targets"][TOOK_OVER] and not asked["targets"][CARRIED_OUT]
    assert TOOK_OVER not in targets()


class Answers:
    """Stands in for the test's connection: each query answers the next of `answers`."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def execute(self, *args):
        answer = self.answers.pop(0)
        return SimpleNamespace(fetchone=lambda: answer)


def test_only_the_first_proposal_has_the_agent_stopped_under_it(monkeypatch):
    stops = []

    def stop_active_copy(connection, part):
        stops.append(part)
        return {"kind": "agent", "at": datetime.now(UTC), "pod": "sre-agent-a", "parts": ["decisions"]}

    class Takeover:
        def __init__(self, settings, stopped):
            self.stopped = stopped

        def start(self):
            pass

        def join(self):
            pass

        def outcome(self):
            return {"taken_over_by": ["sre-agent-b"], "seconds_to_take_over": 2.1}

    monkeypatch.setattr(real_faults, "stop_active_copy", stop_active_copy)
    monkeypatch.setattr(real_faults, "Takeover", Takeover)
    stop = AgentStop(SETTINGS)
    assert stop.outcome(None) is None  # nothing decided on, nothing stopped
    stop.before_deciding(None, "shop-07", 41)
    stop.before_deciding(None, "shop-08", 42)
    assert stops == ["decisions"]
    made = datetime(2026, 12, 18, 12, tzinfo=UTC)
    found = stop.outcome(
        Answers((made, made + timedelta(seconds=3)), ("applied", made + timedelta(seconds=4.5)))
    )
    assert found["investigation"] == 41 and found["seconds_to_take_over"] == 2.1
    assert (found["seconds_decision_to_recorded"], found["seconds_decision_to_fix_applied"]) == (3, 4.5)
    # A fix that failed was not carried out.
    found = stop.outcome(Answers((made, made), ("failed", made)))
    assert found["seconds_decision_to_fix_applied"] is None


def test_a_stop_that_fails_is_noted_and_the_test_goes_on(monkeypatch):
    def fails(connection, part):
        raise SystemExit('kubectl failed: pods "copy-a" not found')

    monkeypatch.setattr(real_faults, "stop_active_copy", fails)
    stop = AgentStop(SETTINGS)
    stop.before_deciding(None, "shop-07", 41)  # doesn't raise
    assert stop.stopped == {
        "kind": "agent",
        "error": 'kubectl failed: pods "copy-a" not found',
        "investigation": 41,
    }
    made = datetime(2026, 12, 18, 12, tzinfo=UTC)
    found = stop.outcome(Answers((made, made), ("applied", made)))
    assert "seconds_to_take_over" not in found  # nothing was stopped, so nothing was timed
    targets = summarize(
        [result(c) for c in PLAN], [], FIXED, FIXES, TOKENS, SETTINGS, 90, False, found, True
    )["targets"]
    assert not targets[TOOK_OVER]
