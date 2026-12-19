from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import kubernetes.client as k8s
import pytest
from kubernetes.client import ApiException

from sre_agent import fixes
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis, Evidence
from sre_agent.model import Reply
from sre_agent.tools import Sources
from sre_agent.tools.workloads import REVISION, REVISION_HISTORY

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


def replica_set(revision: int, was=(), **settings) -> k8s.V1ReplicaSet:
    """A version of shop's pod template. `was` holds the numbers it had before being reused."""
    owner = k8s.V1OwnerReference(api_version="apps/v1", kind="Deployment", name="shop", uid="u1")
    annotations = {REVISION: str(revision)} | ({REVISION_HISTORY: ",".join(map(str, was))} if was else {})
    return k8s.V1ReplicaSet(
        metadata=k8s.V1ObjectMeta(annotations=annotations, owner_references=[owner]),
        spec=k8s.V1ReplicaSetSpec(selector=k8s.V1LabelSelector(), template=template(**settings)),
    )


def sources(revision: int, earlier=(), replicas=2, pods=None, created=None, **settings) -> Sources:
    """shop as Kubernetes shows it. Its pods can be read only if `pods` is given, or is an error to raise."""
    deployment = k8s.V1Deployment(
        metadata=k8s.V1ObjectMeta(
            name="shop", uid="u1", annotations={REVISION: str(revision)}, creation_timestamp=created
        ),
        spec=k8s.V1DeploymentSpec(
            replicas=replicas,
            selector=k8s.V1LabelSelector(match_labels={"app": "shop"}),
            template=template(**settings),
        ),
    )
    current = replica_set(revision, **settings)
    apps = SimpleNamespace(
        list_namespaced_deployment=lambda namespace, field_selector: SimpleNamespace(
            items=[deployment] if field_selector == "metadata.name=shop" else []
        ),
        list_namespaced_replica_set=lambda *_, **__: SimpleNamespace(items=[*earlier, current]),
    )

    def list_pods(namespace, label_selector):
        assert label_selector == "app=shop"
        if isinstance(pods, Exception):
            raise pods
        return SimpleNamespace(items=list(pods))

    core = None if pods is None else SimpleNamespace(list_namespaced_pod=list_pods)
    return Sources("shop", SimpleNamespace(apps=apps, core=core), prometheus=None)


# A bad release on top of a history that holds an older bad release and a low memory limit.
BAD_RELEASE = sources(
    12,
    earlier=[replica_set(9, image="shop:1.1.0"), replica_set(10, memory="96Mi"), replica_set(11)],
    image="shop:1.1.0",
)


def NO_FIXES(service: str) -> list[fixes.Applied]:
    return []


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
    assert fixes.check(form(**fields), service(), {}) == []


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
    [found] = fixes.check(form(**fields), service(), {})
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
    proposal = fixes.FixProposer(model, BAD_RELEASE, NO_FIXES)(ALERT, DIAGNOSIS)
    assert proposal.fix["revision"] == 11 and proposal.fix["reason"] == "1.0.0 had no KeyError"
    assert (proposal.problems, proposal.input_tokens, proposal.output_tokens) == ([], 100, 20)
    [(messages, must_use)] = model.sent
    assert must_use == fixes.PROPOSE
    assert "rolling_back_would_change" in messages[0]["content"][0]["text"]


def test_a_refused_proposal_gets_one_more_try_with_the_reason():
    model = ScriptedModel(ROLLBACK | {"revision": 12}, ROLLBACK)
    proposal = fixes.FixProposer(model, BAD_RELEASE, NO_FIXES)(ALERT, DIAGNOSIS)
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
    proposal = fixes.FixProposer(model, BAD_RELEASE, NO_FIXES)(ALERT, DIAGNOSIS)
    assert proposal.fix is None and len(proposal.problems) == 2


def test_an_incomplete_form_is_refused():
    model = ScriptedModel({"action": "scale", "replicas": 4}, ROLLBACK)
    proposal = fixes.FixProposer(model, BAD_RELEASE, NO_FIXES)(ALERT, DIAGNOSIS)
    assert proposal.fix["revision"] == 11
    assert proposal.problems == ["Fix proposal refused: Missing or invalid: reason, expected."]


def test_the_model_can_decline_to_propose():
    model = ScriptedModel(
        {"action": "none", "reason": "nothing here fixes a database outage", "expected": "-"}
    )
    proposal = fixes.FixProposer(model, BAD_RELEASE, NO_FIXES)(ALERT, DIAGNOSIS)
    assert proposal.fix is None
    assert proposal.problems == ["No fix proposed: nothing here fixes a database outage"]


def test_the_model_cannot_pick_another_service():
    model = ScriptedModel(ROLLBACK | {"service": "payments"})
    assert fixes.FixProposer(model, BAD_RELEASE, NO_FIXES)(ALERT, DIAGNOSIS).fix["service"] == "shop"


def test_no_fix_is_proposed_for_a_service_that_cant_be_read():
    model = ScriptedModel()
    alert = Alert("f1", {"alertname": "HighErrorRate", "service": "cart"}, {}, ALERT.started_at)
    proposal = fixes.FixProposer(model, BAD_RELEASE, NO_FIXES)(alert, DIAGNOSIS)
    assert proposal.fix is None and "could not be read" in proposal.problems[0]
    assert model.sent == []


def test_the_form_is_a_plain_schema_and_never_asks_for_the_service():
    text = str(fixes._TOOL)
    assert "anyOf" not in text and "null" not in text and "'service'" not in text


# The two checks from Phase 4's step 11, where false alarms got confident, wrong proposals
# (docs/scale.md, section 25, finding 2).

FIXED_AT = datetime(2026, 12, 19, 16, 35, 21, tzinfo=UTC)


def applied(investigation=36, action="rollback", revision=2, finished=FIXED_AT) -> fixes.Applied:
    return fixes.Applied(investigation, action, {"revision": revision, "replicas": 1}, finished)


# shop-04 on EKS, run 5 then run 6: the bad release 1.1.0 was revision 2, and investigation 36's approved
# fix rolled it back, which made the good release revision 3. Six minutes later a false alarm's
# investigation, 43, proposed going back to revision 2.
AFTER_THE_FIX = sources(3, earlier=[replica_set(2, image="shop:1.1.0")])


def after_the_fix() -> fixes.Service:
    return fixes.read_service(AFTER_THE_FIX, "shop")


def test_a_rollback_may_not_undo_an_approved_fix():
    service = after_the_fix()
    left = fixes.moved_away([applied()], service)
    assert left == {2: "investigation 36's approved fix (applied 2026-12-19T16:35:21Z)"}
    [problem] = fixes.check(form(action="rollback", revision=2), service, left)
    assert problem.startswith(
        "Revision 2 is the version shop ran before investigation 36's approved fix (applied"
        " 2026-12-19T16:35:21Z) moved it away, so rolling back to it would undo that fix."
    )
    assert problem.endswith("or none.")


def test_a_memory_raise_leaves_its_revision_behind_too():
    """Going back to the revision before a memory raise would take the memory away again."""
    left = fixes.moved_away([applied(action="set_memory_limit", revision=10)], service())
    assert list(left) == [10]
    [problem] = fixes.check(form(action="rollback", revision=10), service(), left)
    assert "undo that fix" in problem


def test_a_scale_leaves_no_revision_behind():
    """Scaling doesn't change the pod template, so its revision is still the one running."""
    assert fixes.moved_away([applied(action="scale", revision=11)], service()) == {}


def test_a_rollback_to_a_version_no_fix_left_is_allowed():
    """The real faults: a fix rolled back from the bad release 9 once, and rolling back to 11 is fine."""
    left = fixes.moved_away([applied(revision=9)], service())
    assert fixes.check(form(action="rollback", revision=11), service(), left) == []


def test_a_version_that_was_reused_is_known_by_its_old_numbers():
    """Kubernetes reuses a version under a new number when it comes back. The version a fix left as 9,
    redeployed since as 11, is still the version that fix moved away from."""
    reused = sources(12, earlier=[replica_set(11, was=(9,), image="shop:1.1.0")], image="shop:1.2.0")
    service = fixes.read_service(reused, "shop")
    assert service.earlier[0].was == (9, 11)
    left = fixes.moved_away([applied(revision=9)], service)
    assert "undo that fix" in fixes.check(form(action="rollback", revision=11), service, left)[0]


def test_fixes_to_an_earlier_deployment_of_the_same_name_dont_count():
    """The load test deletes and remakes its copies, and their revision numbers start again at 1."""
    remade = sources(3, earlier=[replica_set(2, image="shop:1.1.0")], created=FIXED_AT + timedelta(hours=1))
    service = fixes.read_service(remade, "shop")
    assert fixes.moved_away([applied()], service) == {}


def test_the_proposer_asks_again_and_takes_no_for_an_answer():
    """Investigation 43: told the rollback would undo a fix, the model can propose nothing."""
    model = ScriptedModel(
        ROLLBACK | {"revision": 2}, {"action": "none", "reason": "no fault to fix", "expected": "-"}
    )
    proposal = fixes.FixProposer(model, AFTER_THE_FIX, lambda service: [applied()])(ALERT, DIAGNOSIS)
    assert proposal.fix is None
    assert proposal.problems[0].startswith("Fix proposal refused: Revision 2 is the version shop ran before")
    assert proposal.problems[1] == "No fix proposed: no fault to fix"
    retry = model.sent[1][0][-1]["content"][0]["toolResult"]["content"][0]["text"]
    assert "would undo that fix" in retry


def test_the_proposer_reads_the_history_of_the_alerts_own_service():
    asked = []
    model = ScriptedModel(ROLLBACK)
    fixes.FixProposer(model, BAD_RELEASE, lambda service: asked.append(service) or [])(ALERT, DIAGNOSIS)
    assert asked == ["shop"]


def pod(name="shop-7d9f-abcde", container="shop", restarts=0, now=None, last=None) -> k8s.V1Pod:
    status = k8s.V1ContainerStatus(
        name=container,
        image="shop:1.0.0",
        image_id="",
        ready=True,
        restart_count=restarts,
        state=now or k8s.V1ContainerState(running=k8s.V1ContainerStateRunning()),
        last_state=last or k8s.V1ContainerState(),
    )
    return k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(name=name), status=k8s.V1PodStatus(container_statuses=[status])
    )


def ended(reason, exit_code) -> k8s.V1ContainerState:
    finished = datetime(2026, 12, 18, 8, 6, 40, tzinfo=UTC)
    return k8s.V1ContainerState(
        terminated=k8s.V1ContainerStateTerminated(reason=reason, exit_code=exit_code, finished_at=finished)
    )


MEMORY_RAISE = {"action": "set_memory_limit", "memory_limit": "512Mi", "reason": "r", "expected": "e"}
NONE = {"action": "none", "reason": "no fault to fix", "expected": "-"}


def propose_memory(pods) -> fixes.Proposal:
    shop = sources(3, pods=pods)
    return fixes.FixProposer(ScriptedModel(MEMORY_RAISE, NONE), shop, NO_FIXES)(ALERT, DIAGNOSIS)


def test_a_memory_raise_needs_a_kill_for_memory():
    """Investigation 14, shop-10 on EKS: memory rising 48 to 112 MiB as it warmed up, under its 256 MiB
    limit, with no restarts. The model proposed 512Mi."""
    proposal = propose_memory([pod()])
    assert proposal.fix is None
    assert proposal.problems[0] == (
        "Fix proposal refused: A memory limit is raised only for a container killed for using too much"
        " memory, and none of shop's pods shows one: no container ended with OOMKilled or exit code 137."
        " An alert alone isn't proof. Propose another fix only if it removes the root cause, or none."
    )
    assert proposal.problems[1] == "No fix proposed: no fault to fix"


@pytest.mark.parametrize(
    "found",
    [
        pod(restarts=3, last=ended("OOMKilled", 137)),
        # Step 6: the first kill was recorded only as "Error", with the kill's exit code.
        pod(restarts=1, last=ended("Error", 137)),
        # Killed just now, not yet started again.
        pod(restarts=2, now=ended("OOMKilled", 137)),
    ],
)
def test_a_memory_raise_after_a_kill_for_memory_is_proposed(found):
    proposal = propose_memory([pod(name="shop-7d9f-other"), found])
    assert proposal.fix["memory_limit"] == "512Mi" and proposal.problems == []


def test_what_isnt_a_kill_for_memory_doesnt_count():
    """A crash with exit code 1, and a kill of another container in the pod, don't count."""
    assert propose_memory([pod(restarts=4, last=ended("Error", 1))]).fix is None
    assert propose_memory([pod(container="sidecar", restarts=1, last=ended("OOMKilled", 137))]).fix is None


def test_kills_say_which_pod_and_when():
    shop = sources(3, pods=[pod(restarts=3, last=ended("OOMKilled", 137))])
    deployment = fixes.read_deployment(shop, "shop")
    assert fixes.memory_kills(shop, deployment) == [
        "shop-7d9f-abcde: OOMKilled, exit code 137, at 2026-12-18T08:06:40Z, 3 restarts"
    ]


def test_pods_that_cant_be_read_mean_no_memory_raise():
    proposal = propose_memory(ApiException(403, "Forbidden"))
    assert proposal.fix is None
    assert "shop's pods could not be read to confirm a kill for memory" in proposal.problems[0]


def test_only_a_memory_raise_reads_the_pods():
    """BAD_RELEASE can't list pods: a rollback and a scale are checked without them."""
    for answer in (ROLLBACK, {"action": "scale", "replicas": 4, "reason": "r", "expected": "e"}):
        assert fixes.FixProposer(ScriptedModel(answer), BAD_RELEASE, NO_FIXES)(ALERT, DIAGNOSIS).fix
