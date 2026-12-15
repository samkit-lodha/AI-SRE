from datetime import UTC, datetime
from types import SimpleNamespace

import kubernetes.client as k8s
import pytest

from sre_agent import fixes
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis, Evidence
from sre_agent.model import Reply
from sre_agent.tools import Sources
from sre_agent.tools.workloads import REVISION

ALERT = Alert("f1", {"alertname": "HighErrorRate", "service": "shop"}, {}, datetime(2026, 1, 1, tzinfo=UTC))
DIAGNOSIS = Diagnosis(
    outcome="diagnosed",
    root_cause="Release shop:1.1.0 raises KeyError: 'sticker'",
    confidence="high",
    evidence=[Evidence(id="E1", quote="shop:1.1.0", shows="the new release")],
)


def template(image="shop:1.0.0", config="shop-config-v1", memory="256Mi") -> k8s.V1PodTemplateSpec:
    container = k8s.V1Container(
        name="shop",
        image=image,
        env_from=[k8s.V1EnvFromSource(config_map_ref=k8s.V1ConfigMapEnvSource(name=config))],
        resources=k8s.V1ResourceRequirements(limits={"memory": memory}),
    )
    return k8s.V1PodTemplateSpec(metadata=k8s.V1ObjectMeta(), spec=k8s.V1PodSpec(containers=[container]))


def replica_set(revision: int, **settings) -> k8s.V1ReplicaSet:
    owner = k8s.V1OwnerReference(api_version="apps/v1", kind="Deployment", name="shop", uid="u1")
    return k8s.V1ReplicaSet(
        metadata=k8s.V1ObjectMeta(annotations={REVISION: str(revision)}, owner_references=[owner]),
        spec=k8s.V1ReplicaSetSpec(selector=k8s.V1LabelSelector(), template=template(**settings)),
    )


def sources(revision: int, earlier=(), replicas=2, **settings) -> Sources:
    deployment = k8s.V1Deployment(
        metadata=k8s.V1ObjectMeta(name="shop", uid="u1", annotations={REVISION: str(revision)}),
        spec=k8s.V1DeploymentSpec(
            replicas=replicas, selector=k8s.V1LabelSelector(), template=template(**settings)
        ),
    )
    current = replica_set(revision, **settings)
    apps = SimpleNamespace(
        list_namespaced_deployment=lambda namespace, field_selector: SimpleNamespace(
            items=[deployment] if field_selector == "metadata.name=shop" else []
        ),
        list_namespaced_replica_set=lambda *_, **__: SimpleNamespace(items=[*earlier, current]),
    )
    return Sources("shop", SimpleNamespace(apps=apps, core=None), prometheus=None)


# A bad release on top of a history that holds an older bad release and a low memory limit.
BAD_RELEASE = sources(
    12,
    earlier=[replica_set(9, image="shop:1.1.0"), replica_set(10, memory="96Mi"), replica_set(11)],
    image="shop:1.1.0",
)


def service() -> fixes.Service:
    return fixes.read_service(BAD_RELEASE, "shop")


def form(**fields) -> fixes.Form:
    return fixes.Form(**({"reason": "r", "expected": "e"} | fields))


def test_earlier_revisions_say_what_rolling_back_would_change():
    found = service()
    assert (found.revision, found.replicas, found.memory_limit) == (12, 2, "256Mi")
    assert [r.number for r in found.earlier] == [11, 10, 9]
    assert found.earlier[0].changes == [
        {"field": "spec.containers.shop.image", "now": "shop:1.1.0", "after_rollback": "shop:1.0.0"}
    ]
    assert len(found.earlier[1].changes) == 2  # the image and the memory limit
    assert found.earlier[2].changes == []


@pytest.mark.parametrize(
    "fields",
    [
        {"action": "rollback", "revision": 11},
        {"action": "set_memory_limit", "memory_limit": "512Mi"},
        {"action": "scale", "replicas": 4},
        {"action": "scale", "replicas": 6},
    ],
)
def test_fixes_within_the_limits_pass(fields):
    assert fixes.check(form(**fields), service()) == []


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"action": "rollback"}, "earlier revisions"),
        ({"action": "rollback", "revision": 12}, "earlier revisions"),  # the current one
        ({"action": "rollback", "revision": 13}, "earlier revisions"),
        ({"action": "rollback", "revision": 3}, "earlier revisions"),  # no longer kept
        ({"action": "set_memory_limit"}, "in Mi"),
        ({"action": "set_memory_limit", "memory_limit": "1Gi"}, "in Mi"),
        ({"action": "set_memory_limit", "memory_limit": "300"}, "in Mi"),
        ({"action": "set_memory_limit", "memory_limit": "513Mi"}, "at most 512Mi"),
        ({"action": "set_memory_limit", "memory_limit": "128Mi"}, "only be raised"),
        ({"action": "set_memory_limit", "memory_limit": "256Mi"}, "only be raised"),
        ({"action": "scale"}, "between 2 and 6"),
        ({"action": "scale", "replicas": 0}, "between 2 and 6"),
        ({"action": "scale", "replicas": 7}, "between 2 and 6"),
        ({"action": "scale", "replicas": 2}, "already runs 2"),
    ],
)
def test_fixes_outside_the_limits_are_refused(fields, problem):
    [found] = fixes.check(form(**fields), service())
    assert problem in found


def test_a_proposal_describes_the_change_from_the_facts():
    proposal = fixes.describe(form(action="rollback", revision=11), service())
    assert proposal["change"] == (
        "Roll shop back from revision 12 to revision 11: spec.containers.shop.image shop:1.1.0 -> shop:1.0.0"
    )
    assert proposal["before"] == {"revision": 12, "replicas": 2, "memory_limit": "256Mi"}
    scale = fixes.describe(form(action="scale", replicas=4), service())
    assert (scale["replicas"], scale["change"]) == (4, "Scale shop from 2 to 4 pods")
    memory = fixes.describe(form(action="set_memory_limit", memory_limit="384Mi"), service())
    assert memory["change"] == "Raise shop's memory limit from 256Mi to 384Mi"


class ScriptedModel:
    """Answers each request with the next prepared form, and keeps what it was sent."""

    model_id = "scripted"

    def __init__(self, *inputs: dict):
        self.inputs = list(inputs)
        self.sent = []

    def reply(self, system, messages, tools, must_use=None):
        self.sent.append((list(messages), must_use))
        tool_use = {
            "toolUse": {"toolUseId": f"t{len(self.sent)}", "name": fixes.PROPOSE, "input": self.inputs.pop(0)}
        }
        return Reply({"role": "assistant", "content": [tool_use]}, "tool_use", 100, 20)


ROLLBACK = {
    "action": "rollback",
    "revision": 11,
    "reason": "1.0.0 had no KeyError",
    "expected": "errors < 1%",
}


def test_a_good_proposal_is_accepted_and_paid_for():
    model = ScriptedModel(ROLLBACK)
    proposal = fixes.FixProposer(model, BAD_RELEASE)(ALERT, DIAGNOSIS)
    assert proposal.fix["revision"] == 11 and proposal.fix["reason"] == "1.0.0 had no KeyError"
    assert (proposal.problems, proposal.input_tokens, proposal.output_tokens) == ([], 100, 20)
    [(messages, must_use)] = model.sent
    assert must_use == fixes.PROPOSE
    assert "rolling_back_would_change" in messages[0]["content"][0]["text"]


def test_a_refused_proposal_gets_one_more_try_with_the_reason():
    model = ScriptedModel(ROLLBACK | {"revision": 12}, ROLLBACK)
    proposal = fixes.FixProposer(model, BAD_RELEASE)(ALERT, DIAGNOSIS)
    assert proposal.fix["revision"] == 11
    assert proposal.problems == [
        "Fix proposal refused: A rollback must name one of the earlier revisions listed: [11, 10, 9]."
    ]
    assert proposal.input_tokens == 200
    retry = model.sent[1][0][-1]["content"][0]["toolResult"]
    assert retry["status"] == "error" and "earlier revisions" in retry["content"][0]["text"]


def test_two_refused_proposals_mean_no_fix():
    model = ScriptedModel(
        ROLLBACK | {"revision": 12}, {"action": "scale", "replicas": 9, "reason": "r", "expected": "e"}
    )
    proposal = fixes.FixProposer(model, BAD_RELEASE)(ALERT, DIAGNOSIS)
    assert proposal.fix is None and len(proposal.problems) == 2


def test_an_incomplete_form_is_refused():
    model = ScriptedModel({"action": "scale", "replicas": 4}, ROLLBACK)
    proposal = fixes.FixProposer(model, BAD_RELEASE)(ALERT, DIAGNOSIS)
    assert proposal.fix["revision"] == 11
    assert proposal.problems == ["Fix proposal refused: Missing or invalid: reason, expected."]


def test_the_model_can_decline_to_propose():
    model = ScriptedModel(
        {"action": "none", "reason": "nothing here fixes a database outage", "expected": "-"}
    )
    proposal = fixes.FixProposer(model, BAD_RELEASE)(ALERT, DIAGNOSIS)
    assert proposal.fix is None
    assert proposal.problems == ["No fix proposed: nothing here fixes a database outage"]


def test_the_model_cannot_pick_another_service():
    model = ScriptedModel(ROLLBACK | {"service": "payments"})
    assert fixes.FixProposer(model, BAD_RELEASE)(ALERT, DIAGNOSIS).fix["service"] == "shop"


def test_no_fix_is_proposed_for_a_service_that_cant_be_read():
    model = ScriptedModel()
    alert = Alert("f1", {"alertname": "HighErrorRate", "service": "cart"}, {}, ALERT.started_at)
    proposal = fixes.FixProposer(model, BAD_RELEASE)(alert, DIAGNOSIS)
    assert proposal.fix is None and "could not be read" in proposal.problems[0]
    assert model.sent == []


def test_the_form_is_a_plain_schema_and_never_asks_for_the_service():
    text = str(fixes._TOOL)
    assert "anyOf" not in text and "null" not in text and "'service'" not in text
