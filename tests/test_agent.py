from datetime import UTC, datetime

import pytest

from sre_agent import agent
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis, verify
from sre_agent.model import Reply, tool_spec
from sre_agent.tools import TOOLS
from sre_agent.tools.base import Arguments, Tool

ALERT = Alert("f1", {"alertname": "HighErrorRate", "service": "shop"}, {}, datetime(2026, 1, 1, tzinfo=UTC))
RESULTS = {"E1": '{"image":"shop:1.1.0"}', "E2": "Traceback\\nKeyError: 'sticker'"}


def evidence(id: str, quote: str) -> dict:
    return {"id": id, "quote": quote, "shows": "x"}


def answer(*items: dict, outcome: str = "diagnosed") -> dict:
    return {"outcome": outcome, "root_cause": "x", "confidence": "high", "evidence": list(items)}


GOOD = answer(evidence("E1", "shop:1.1.0"), evidence("E2", "KeyError: 'sticker'"))


def check(value: dict):
    return verify(Diagnosis.model_validate(value), RESULTS)


def test_real_quotes_are_accepted_despite_spacing_and_escaping():
    accepted, problems = check(
        answer(evidence("E1", '{"image": "shop:1.1.0"}'), evidence("E2", 'Traceback\nKeyError: "sticker"'))
    )
    assert accepted and problems == []


def test_an_invented_quote_is_removed_but_real_ones_still_count():
    accepted, problems = check(answer(*GOOD["evidence"], evidence("E1", "shop:9.9.9")))
    assert [item.id for item in accepted.evidence] == ["E1", "E2"]
    assert "shop:9.9.9" in problems[0]


@pytest.mark.parametrize(
    "items",
    [
        [],
        [evidence("E1", "shop:1.1.0"), evidence("E1", '"image"')],  # one source only
        [evidence("E1", "shop:1.1.0"), evidence("E2", "ValueError")],  # invented
        [evidence("E1", "shop:1.1.0"), evidence("E7", "KeyError")],  # no such result
        [evidence("E1", "shop:1.1.0"), evidence("E2", "...")],  # says nothing
    ],
)
def test_a_diagnosis_needs_two_real_sources(items):
    assert check(answer(*items))[0] is None


def test_inconclusive_needs_no_evidence():
    assert check(answer(outcome="inconclusive"))[0]


class ScriptedModel:
    """Plays back prepared tool requests. The last one repeats."""

    model_id = "scripted"

    def __init__(self, *turns: list[tuple[str, dict]]):
        self.turns = list(turns)
        self.forced = []

    def reply(self, system, messages, tools, must_use=None):
        self.forced.append(must_use)
        turn = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]
        content = [
            {"toolUse": {"toolUseId": f"t{i}", "name": n, "input": a}} for i, (n, a) in enumerate(turn)
        ]
        return Reply({"role": "assistant", "content": content or [{"text": "hm"}]}, "tool_use", 10, 1)


@pytest.fixture
def fake_tools(monkeypatch):
    for name in TOOLS:
        result = {"image": "shop:1.1.0"} if name == "get_deployment" else {"log": "KeyError: 'sticker'"}

        class Anything(Arguments, extra="allow"):
            pass

        monkeypatch.setitem(TOOLS, name, Tool(name, "", Anything, lambda *_, r=result: r))


def run(model, max_tool_calls=12, max_seconds=60):
    return agent.investigate(ALERT, model, None, max_tool_calls, max_seconds)


def test_a_supported_answer_ends_the_investigation(fake_tools):
    result = run(ScriptedModel([("get_logs", {})], [(agent.SUBMIT, GOOD)]))
    assert result.diagnosis.outcome == "diagnosed"
    assert [call.id for call in result.calls] == [f"E{n}" for n in range(1, len(agent.FIRST_CALLS) + 2)]
    assert result.input_tokens == 20


def test_an_unsupported_answer_ends_as_inconclusive(fake_tools):
    result = run(ScriptedModel([(agent.SUBMIT, answer(evidence("E1", "made up"), evidence("E2", "also")))]))
    assert result.diagnosis.outcome == "inconclusive"
    assert result.problems


def test_the_model_must_answer_once_the_tool_limit_is_reached(fake_tools):
    looping = [("get_logs", {"minutes": 1}), ("get_logs", {"minutes": 2})]
    model = ScriptedModel(looping, looping, [(agent.SUBMIT, GOOD)])
    result = run(model, max_tool_calls=3)
    assert len(result.calls) == len(agent.FIRST_CALLS) + 3
    assert model.forced == [None, None, agent.SUBMIT]


def test_the_model_must_answer_once_time_is_up(fake_tools):
    model = ScriptedModel([(agent.SUBMIT, GOOD)])
    run(model, max_seconds=0)
    assert model.forced == [agent.SUBMIT]


def test_a_model_that_never_calls_a_tool_cannot_loop_forever(fake_tools):
    assert run(ScriptedModel([])).diagnosis.outcome == "inconclusive"


def test_made_up_tools_are_refused(fake_tools):
    result = run(ScriptedModel([("delete_pod", {"name": "x"})], [(agent.SUBMIT, GOOD)]))
    assert result.calls[-1].is_error and "no tool named" in result.calls[-1].result


def test_pod_alerts_name_the_container_not_the_metrics_collector():
    labels = {"alertname": "PodCrashLooping", "pod": "shop-1", "container": "shop", "service": "ksm"}
    alert = Alert("f", labels, {}, datetime(2026, 1, 1, tzinfo=UTC))
    assert alert.service == "shop"
    assert "ksm" not in str(alert.describe())


def test_tool_schemas_are_plain():
    text = str(tool_spec("x", "", Diagnosis.model_json_schema()))
    assert "$ref" not in text and "$defs" not in text


def test_each_kind_of_alert_gets_its_own_first_checks():
    def first(name: str) -> list:
        return agent.first_calls(Alert("f", {"alertname": name}, {}, datetime(2026, 1, 1, tzinfo=UTC)))

    assert first("HighErrorRate") == agent.FIRST_CALLS
    assert ("get_metric", {"metric": "connection_pool_use"}) in first("HighLatency")
    assert ("get_metric", {"metric": "memory"}) in first("ContainerOOMKilled")
    assert ("get_logs", {"level": "errors", "previous": True}) in first("PodCrashLooping")
    for extras in agent.FIRST_CALLS_FOR.values():
        for name, arguments in extras:
            TOOLS[name].arguments.model_validate({"service": "shop"} | arguments)


def test_extra_first_checks_dont_use_up_the_models_tool_calls(fake_tools):
    labels = {"alertname": "HighLatency", "service": "shop"}
    latency = Alert("f", labels, {}, datetime(2026, 1, 1, tzinfo=UTC))
    model = ScriptedModel([("get_logs", {"minutes": 1})], [(agent.SUBMIT, GOOD)])
    result = agent.investigate(latency, model, None, 1, 60)
    assert len(result.calls) == len(agent.first_calls(latency)) + 1
    assert model.forced == [None, agent.SUBMIT]


def test_a_repeated_call_points_to_the_first_result(fake_tools):
    result = run(ScriptedModel([("get_logs", {})], [("get_logs", {})], [(agent.SUBMIT, GOOD)]))
    first, second = result.calls[-2:]
    assert not first.is_error
    assert second.is_error and first.id in second.result
