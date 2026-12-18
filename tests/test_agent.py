import json
from datetime import UTC, datetime

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from sre_agent import agent, db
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
    return agent.Agent(model, None, max_tool_calls, max_seconds).investigate(ALERT)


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
    result = agent.Agent(model, None, 1, 60).investigate(latency)
    assert len(result.calls) == len(agent.first_calls(latency)) + 1
    assert model.forced == [None, agent.SUBMIT]


class Listening(ScriptedModel):
    """Also keeps the first message it was sent."""

    def reply(self, system, messages, tools, must_use=None):
        self.first = getattr(self, "first", None) or messages[0]["content"][0]["text"]
        return super().reply(system, messages, tools, must_use)


def pod_alert(name: str) -> Alert:
    labels = {"alertname": name, "namespace": "shop", "pod": "shop-1", "container": "shop", "service": "ksm"}
    return Alert(f"f-{name}", labels, {"summary": f"{name} summary"}, datetime(2026, 1, 1, tzinfo=UTC))


def test_several_alerts_about_a_service_are_read_together_with_each_kinds_first_checks_once(fake_tools):
    others = [pod_alert("ContainerOOMKilled"), pod_alert("PodCrashLooping"), pod_alert("ContainerOOMKilled")]
    model = Listening([("get_logs", {"minutes": 1})], [(agent.SUBMIT, GOOD)])
    result = agent.Agent(model, None, 1, 60).investigate(ALERT, others=others)

    assert "These 4 alerts about shop are firing together" in model.first
    assert all(name in model.first for name in ("HighErrorRate", "ContainerOOMKilled", "PodCrashLooping"))
    expected = agent.first_calls(ALERT, others)
    assert (
        expected
        == agent.FIRST_CALLS
        + agent.FIRST_CALLS_FOR["ContainerOOMKilled"]
        + (agent.FIRST_CALLS_FOR["PodCrashLooping"])
    )
    # The extra first checks don't use up the model's one tool call.
    assert [(c.tool, c.arguments) for c in result.calls[: len(expected)]] == [
        (name, {"service": "shop"} | extra) for name, extra in expected
    ]
    assert len(result.calls) == len(expected) + 1
    assert model.forced == [None, agent.SUBMIT]


def test_one_alert_is_shown_exactly_as_before(fake_tools):
    model = Listening([(agent.SUBMIT, GOOD)])
    agent.Agent(model, None, 12, 60).investigate(ALERT)
    assert f"Alert:\n{json.dumps(ALERT.describe(), indent=1)}" in model.first
    assert "firing together" not in model.first


def test_a_paused_investigation_of_several_alerts_carries_on(fake_tools):
    saver = InMemorySaver(serde=agent.SERIALIZER)
    paused = pausing_agent(saver).investigate(ALERT, "t1", others=[pod_alert("PodCrashLooping")])
    assert paused.waiting
    decision = {"decision": "approved", "by": "sam", "reason": None}
    assert pausing_agent(saver).resume("t1", decision).decision == decision


def test_a_repeated_call_points_to_the_first_result(fake_tools):
    result = run(ScriptedModel([("get_logs", {})], [("get_logs", {})], [(agent.SUBMIT, GOOD)]))
    first, second = result.calls[-2:]
    assert not first.is_error
    assert second.is_error and first.id in second.result


FIX = {"action": "rollback", "service": "shop"}


class Proposer:
    """Proposes FIX, and records what it was shown."""

    def __init__(self, fix=FIX, problems=()):
        self.proposal = agent.Proposal(fix, list(problems), input_tokens=7, output_tokens=3)
        self.shown = []

    def __call__(self, alert, diagnosis):
        self.shown.append((alert, diagnosis))
        return self.proposal


def pausing_agent(saver, proposer=None):
    """Answers at once with GOOD, then proposes a fix."""
    return agent.Agent(ScriptedModel([(agent.SUBMIT, GOOD)]), None, 12, 60, proposer or Proposer(), saver)


def check_pause_and_resume(saver):
    """Pause at a proposed fix, then carry on with a decision through a new agent, which has
    nothing but the saved state to go on, as after a restart."""
    paused = pausing_agent(saver).investigate(ALERT, "t1")
    assert paused.waiting and paused.proposal == FIX
    assert saver.get_tuple({"configurable": {"thread_id": "t1"}}) is not None

    decision = {"decision": "approved", "by": "sam", "reason": None}
    resumed = pausing_agent(saver, Proposer(fix=None)).resume("t1", decision)
    assert resumed.decision == decision and not resumed.waiting
    assert resumed.proposal == FIX  # the saved one, not proposed again
    # Every class in the state comes back as itself, not as a dict.
    assert isinstance(resumed.diagnosis, Diagnosis) and resumed.diagnosis.evidence[0].quote == "shop:1.1.0"
    assert isinstance(resumed.calls[0], agent.ToolCall)
    assert [call.id for call in resumed.calls] == [call.id for call in paused.calls]
    assert resumed.input_tokens == paused.input_tokens
    # The saved state is kept only while waiting.
    assert saver.get_tuple({"configurable": {"thread_id": "t1"}}) is None


def test_a_proposed_fix_pauses_the_investigation_until_a_decision(fake_tools):
    check_pause_and_resume(InMemorySaver(serde=agent.SERIALIZER))


def test_pausing_survives_a_restart_with_the_state_in_postgres(fake_tools, settings, connection):
    with db.checkpoints(settings) as saver:
        pausing_agent(saver).investigate(ALERT, "t1")
    # Another connection, another agent: only the database is shared.
    with db.checkpoints(settings) as saver:
        decision = {"decision": "rejected", "by": "sam", "reason": "not now"}
        resumed = pausing_agent(saver).resume("t1", decision)
        assert resumed.decision == decision
        assert saver.get_tuple({"configurable": {"thread_id": "t1"}}) is None
    with db.checkpoints(settings) as saver:
        check_pause_and_resume(saver)


def test_the_proposer_sees_the_alert_and_the_accepted_diagnosis_and_its_cost_counts(fake_tools):
    proposer = Proposer()
    result = pausing_agent(InMemorySaver(serde=agent.SERIALIZER), proposer).investigate(ALERT, "t1")
    [(alert, diagnosis)] = proposer.shown
    assert alert == ALERT and diagnosis.evidence[0].quote == "shop:1.1.0"
    assert (result.input_tokens, result.output_tokens) == (10 + 7, 1 + 3)


def test_no_fix_is_proposed_after_an_inconclusive_answer(fake_tools):
    proposer = Proposer()
    model = ScriptedModel([(agent.SUBMIT, answer(outcome="inconclusive"))])
    saver = InMemorySaver(serde=agent.SERIALIZER)
    result = agent.Agent(model, None, 12, 60, proposer, saver).investigate(ALERT, "t1")
    assert not result.waiting and proposer.shown == []
    assert saver.get_tuple({"configurable": {"thread_id": "t1"}}) is None


def test_without_a_proposal_nothing_waits_and_nothing_is_kept(fake_tools):
    saver = InMemorySaver(serde=agent.SERIALIZER)
    result = pausing_agent(saver, Proposer(fix=None, problems=["No fix proposed: x"])).investigate(
        ALERT, "t1"
    )
    assert result.diagnosis.outcome == "diagnosed" and not result.waiting
    assert result.problems == ["No fix proposed: x"]  # so the person taking over sees why
    assert saver.get_tuple({"configurable": {"thread_id": "t1"}}) is None


def test_a_failed_investigation_leaves_nothing_saved(fake_tools):
    class Broken:
        model_id = "broken"

        def reply(self, *_):
            raise RuntimeError("the model is down")

    saver = InMemorySaver(serde=agent.SERIALIZER)
    with pytest.raises(RuntimeError):
        agent.Agent(Broken(), None, 12, 60, Proposer(), saver).investigate(ALERT, "t1")
    assert saver.get_tuple({"configurable": {"thread_id": "t1"}}) is None


def test_only_a_saved_investigation_can_be_resumed(fake_tools):
    with pytest.raises(LookupError):
        pausing_agent(InMemorySaver(serde=agent.SERIALIZER)).resume("unknown", {"decision": "approved"})


def test_proposing_a_fix_needs_somewhere_to_save_the_pause():
    with pytest.raises(ValueError, match="checkpointer"):
        agent.Agent(ScriptedModel([]), None, 12, 60, Proposer())
