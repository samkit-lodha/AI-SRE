"""The parts of the drills (loadtest/drills.py) that don't need the cluster: reading the inbox, timing
the alerts, judging the targets, the stand-in for Bedrock, and putting things back. The drills themselves
run against the kind cluster (docs/scale.md, step 4)."""

import math
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from loadtest import drills
from sre_agent import model
from sre_agent.model import BedrockModel, ModelBusy
from tests.test_model import TOOL

RULES = Path(__file__).resolve().parent.parent / "deploy" / "local" / "agent" / "agent-alerts.yaml"
T = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def rules() -> dict[str, dict]:
    found = yaml.safe_load(RULES.read_text())
    return {rule["alert"]: rule for group in found["spec"]["groups"] for rule in group["rules"]}


def entry(name: str, status: str, seconds: float) -> dict:
    """One alert as the inbox keeps it."""
    return {
        "received": (T + timedelta(seconds=seconds)).isoformat(),
        "status": status,
        "labels": {"alertname": name, "namespace": "sre"},
        "summary": f"{name} {status}",
    }


def test_every_alert_about_the_agent_has_a_drill():
    assert set(drills.AGENT_ALERTS) == set(rules())
    drilled = {name for each in drills.DRILLS.values() for name in each.expected}
    assert drilled == set(rules())


def test_the_waits_match_the_rules():
    """The target counts from when a rule's condition can first be true. A rule that waits by its own
    definition must have that wait here, or its drill would be judged too harshly."""
    found = rules()
    assert found["AgentWorkWaiting"]["expr"].strip().endswith("> 300")
    assert found["AgentRelayBehind"]["expr"].strip().endswith("> 60")
    assert found["AgentModelThrottled"]["for"] == "5m"
    assert found["AgentFixWaiting"]["expr"].strip().endswith("> 120")
    assert drills.WAITS == {
        "AgentWorkWaiting": 300,
        "AgentRelayBehind": 60,
        "AgentModelThrottled": 300,
        "AgentFixWaiting": 120,
    }


def test_arrivals_takes_the_first_firing_and_the_resolved_after_it():
    entries = [
        entry("AgentNoWorker", "firing", -60),  # from before the drill
        entry("AgentNoWorker", "resolved", -30),
        entry("AgentNoWorker", "firing", 150),
        entry("AgentNoWorker", "firing", 180),  # Alertmanager repeating itself
        entry("AgentNoWorker", "resolved", 260),
        entry("AgentNoWorker", "resolved", 290),
        entry("AgentWorkWaiting", "resolved", 100),  # resolved without having fired in the drill
        entry("HighErrorRate", "firing", 10),  # not about the agent
    ]
    found = drills.arrivals(entries, T)
    assert set(found) == {"AgentNoWorker"}
    assert found["AgentNoWorker"]["fired_at"] == T + timedelta(seconds=150)
    assert found["AgentNoWorker"]["resolved_at"] == T + timedelta(seconds=260)
    assert found["AgentNoWorker"]["summary"] == "AgentNoWorker firing"


def test_an_alert_is_timed_from_its_condition():
    restored = T + timedelta(seconds=400)
    waited = drills.timings(
        "AgentWorkWaiting",
        {"fired_at": T + timedelta(seconds=345), "resolved_at": T + timedelta(seconds=460)},
        T,
        restored,
    )
    assert waited["seconds_after_fault"] == 345
    assert waited["seconds_after_condition"] == 45  # the work had to wait 5 minutes first
    assert waited["seconds_to_clear"] == 60
    stopped = drills.timings("AgentNoWorker", {"fired_at": T + timedelta(seconds=150)}, T, restored)
    assert stopped["seconds_after_condition"] == 150
    assert stopped["seconds_to_clear"] is None


def test_the_targets():
    expected = {"AgentNoWorker": "stopped", "AgentWorkWaiting": "sent"}
    on_time = {"seconds_after_condition": 150, "resolved_at": T}
    alerts = {"AgentNoWorker": on_time, "AgentWorkWaiting": on_time}
    assert all(drills.targets(expected, alerts, []).values())

    late = alerts | {"AgentWorkWaiting": {"seconds_after_condition": 301, "resolved_at": T}}
    assert not drills.targets(expected, late, [])[
        "AgentWorkWaiting reached people within 5 minutes of its condition"
    ]
    never = alerts | {"AgentWorkWaiting": {"seconds_after_condition": None, "resolved_at": None}}
    met = drills.targets(expected, never, [])
    assert not met["AgentWorkWaiting reached people within 5 minutes of its condition"]
    assert not met["AgentWorkWaiting cleared once things were put back"]
    assert not drills.targets(expected, alerts, ["AgentNoWorker/sre/"])[
        "no alert about the agent became an incident"
    ]


def test_the_stand_in_turns_bedrock_requests_away_and_the_real_key_stays_out(monkeypatch):
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "must-not-be-used")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr("botocore.endpoint.time.sleep", lambda seconds: None)  # no waiting between tries
    loader = model.load_dotenv
    stand_in = drills.StandInBedrock()
    try:
        with drills.bedrock_at(stand_in.url):
            assert "AWS_BEARER_TOKEN_BEDROCK" not in os.environ
            assert model.load_dotenv is not loader  # .env, and the key in it, isn't read
            bedrock = BedrockModel("openai.gpt-oss-120b-1:0")
            with pytest.raises(ModelBusy, match="ThrottlingException"):
                bedrock.reply("system", [{"role": "user", "content": [{"text": "hi"}]}], [TOOL])
        assert (bedrock.requests, bedrock.throttled) == (3, 3)  # each try counted, as on Bedrock
        assert stand_in.requests == 3
    finally:
        stand_in.close()
    # Everything as it was.
    assert os.environ["AWS_BEARER_TOKEN_BEDROCK"] == "must-not-be-used"
    assert os.environ["AWS_REGION"] == "us-east-1"
    assert "AWS_ENDPOINT_URL_BEDROCK_RUNTIME" not in os.environ
    assert model.load_dotenv is loader


def test_putting_back_undoes_every_change_latest_first_even_if_one_fails():
    done = []

    def fails():
        raise SystemExit("kubectl scale failed: the cluster is gone")

    scene = drills.Scene(settings=None, connection=None)
    scene.undo += [("start the worker", lambda: done.append("worker")), ("mend the relay", fails)]
    scene.undo.append(("end the alerts", lambda: done.append("alerts")))
    errors = drills.put_back(scene)
    assert done == ["alerts", "worker"]
    assert errors == ["mend the relay: kubectl scale failed: the cluster is gone"]
    assert scene.undo == []


def test_only_values_that_can_be_drawn_count_as_data():
    series = [{"values": [[1, "NaN"], [2, "0.5"]]}, {"values": [[1, "+Inf"], [2, "0"]]}]
    assert drills.finite(series) == [0.5, 0.0]
    assert drills.finite([{"values": [[1, "NaN"]]}]) == []
    assert not any(math.isnan(v) for v in drills.finite(series))
