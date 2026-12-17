"""What each identity may do, asked of the local cluster itself after `make agent`: the fixer, the
agent's pod, its workers, and people who decide on fixes. Then what the admission policy and the
Decision's own rules let through. Skipped if the cluster isn't reachable."""

import json

import pytest
from kubernetes import client, config
from kubernetes.client import ApiException

from sre_agent import decisions

CONTEXT = "kind-ai-sre"
FIXER = "fixer"
INVESTIGATOR = "investigator"
WORKER = "worker"
RBAC = "rbac.authorization.k8s.io"
AI_SRE = decisions.GROUP
APPROVERS = "ai-sre-approvers"


def may(user: str, groups: list[str], verb: str, resource: str, namespace: str, group: str) -> bool:
    """Ask Kubernetes whether this user in these groups may do this. Uses this machine's admin rights
    to ask, as `kubectl auth can-i --as` does."""
    resource, _, subresource = resource.partition("/")
    review = client.V1SubjectAccessReview(
        spec=client.V1SubjectAccessReviewSpec(
            user=user,
            groups=groups,
            resource_attributes=client.V1ResourceAttributes(
                namespace=namespace, verb=verb, group=group, resource=resource, subresource=subresource
            ),
        )
    )
    api = client.AuthorizationV1Api(config.new_client_from_config(context=CONTEXT))
    return api.create_subject_access_review(review).status.allowed


def allowed(account: str, verb: str, resource: str, namespace: str = "shop", group: str = "") -> bool:
    """Whether the service account sre/<account> may do this, with the groups every service account has."""
    groups = ["system:serviceaccounts", "system:serviceaccounts:sre", "system:authenticated"]
    return may(f"system:serviceaccount:sre:{account}", groups, verb, resource, namespace, group)


@pytest.fixture(scope="module", autouse=True)
def cluster():
    try:
        allowed(FIXER, "get", "deployments", group="apps")
    except Exception as error:
        pytest.skip(f"the local cluster isn't reachable: {type(error).__name__}")


# Everything a fix needs: read the deployment and its earlier versions, and change the deployment.
FIXER_MAY = [
    ("get", "deployments", "shop", "apps"),
    ("list", "deployments", "shop", "apps"),
    ("patch", "deployments", "shop", "apps"),
    ("list", "replicasets", "shop", "apps"),
]
FIXER_MAY_NOT = [
    ("patch", "deployments", "sre", "apps"),  # where the agent and the fixer themselves run
    ("patch", "deployments", "monitoring", "apps"),
    ("patch", "deployments", "kube-system", "apps"),
    ("create", "deployments", "shop", "apps"),
    ("delete", "deployments", "shop", "apps"),
    ("update", "deployments", "shop", "apps"),  # replaces the whole deployment
    ("patch", "replicasets", "shop", "apps"),
    ("patch", "statefulsets", "shop", "apps"),
    ("create", "pods", "shop", ""),
    ("delete", "pods", "shop", ""),
    ("create", "pods/exec", "shop", ""),
    ("get", "pods/log", "shop", ""),
    ("get", "secrets", "shop", ""),
    ("get", "configmaps", "shop", ""),
    ("patch", "configmaps", "shop", ""),
    ("patch", "services", "shop", ""),
    ("create", "rolebindings", "shop", RBAC),
    ("patch", "roles", "shop", RBAC),
    ("patch", "nodes", "", ""),
]
# The agent that investigates can't change anything, scaling included.
INVESTIGATOR_MAY_NOT = [
    ("patch", "deployments", "shop", "apps"),
    ("update", "deployments", "shop", "apps"),
    ("patch", "deployments/scale", "shop", "apps"),
    ("delete", "pods", "shop", ""),
    ("get", "secrets", "shop", ""),
]


@pytest.mark.parametrize(("verb", "resource", "namespace", "group"), FIXER_MAY)
def test_the_fixer_may_read_and_change_deployments_in_shop(verb, resource, namespace, group):
    assert allowed(FIXER, verb, resource, namespace, group)


@pytest.mark.parametrize(("verb", "resource", "namespace", "group"), FIXER_MAY_NOT)
def test_the_fixer_may_do_nothing_else(verb, resource, namespace, group):
    assert not allowed(FIXER, verb, resource, namespace, group)


@pytest.mark.parametrize(("verb", "resource", "namespace", "group"), INVESTIGATOR_MAY_NOT)
def test_the_investigator_may_change_nothing(verb, resource, namespace, group):
    assert not allowed(INVESTIGATOR, verb, resource, namespace, group)


# What an investigation reads, and the verifier too: the app's pods, their logs and events, its
# deployments and their earlier versions.
READS = [
    ("get", "pods", "shop", ""),
    ("list", "pods", "shop", ""),
    ("get", "pods/log", "shop", ""),
    ("list", "events", "shop", ""),
    ("get", "deployments", "shop", "apps"),
    ("list", "replicasets", "shop", "apps"),
]


@pytest.mark.parametrize("account", [INVESTIGATOR, WORKER])
@pytest.mark.parametrize(("verb", "resource", "namespace", "group"), READS)
def test_the_agent_s_pod_and_the_workers_may_read_the_app(account, verb, resource, namespace, group):
    assert allowed(account, verb, resource, namespace, group)


# The workers can change nothing either, nor read where the programs themselves run: their own Bedrock key
# is given to them by Kubernetes, not read.
WORKER_MAY_NOT = [
    *INVESTIGATOR_MAY_NOT,
    ("get", "secrets", "sre", ""),
    ("list", "pods", "sre", ""),
    ("patch", "deployments", "sre", "apps"),
]


@pytest.mark.parametrize(("verb", "resource", "namespace", "group"), WORKER_MAY_NOT)
def test_the_workers_may_change_nothing(verb, resource, namespace, group):
    assert not allowed(WORKER, verb, resource, namespace, group)


# Decisions and proposals (decision 32). A person in the approvers' group may make decisions and read
# proposals, and nothing more; the agent records decisions and posts proposals but can't make a
# decision; the fixer may only read decisions.
APPROVER_MAY = [("create", "decisions"), ("get", "decisions"), ("list", "decisions"), ("list", "proposals")]
APPROVER_MAY_NOT = [
    ("patch", "decisions"),
    ("update", "decisions"),
    ("delete", "decisions"),
    ("patch", "decisions/status"),  # only the agent answers
    ("create", "proposals"),
    ("patch", "proposals"),
]
INVESTIGATOR_MAY = [
    ("list", "decisions"),
    ("patch", "decisions/status"),
    ("delete", "decisions"),  # answered ones, after a day
    ("create", "proposals"),
    ("patch", "proposals"),
    ("delete", "proposals"),
]
INVESTIGATOR_MAY_NOT_DECIDE = [("create", "decisions"), ("patch", "decisions"), ("update", "decisions")]
FIXER_MAY_NOT_DECIDE = [
    ("create", "decisions"),
    ("delete", "decisions"),
    ("patch", "decisions/status"),
    ("create", "proposals"),
]


def approver(name: str = "alice") -> tuple[str, list[str]]:
    return name, [APPROVERS, "system:authenticated"]


@pytest.mark.parametrize(("verb", "resource"), APPROVER_MAY)
def test_an_approver_may_decide_and_read_proposals(verb, resource):
    assert may(*approver(), verb, resource, "sre", AI_SRE)


@pytest.mark.parametrize(("verb", "resource"), APPROVER_MAY_NOT)
def test_an_approver_may_not_change_or_answer_a_decision(verb, resource):
    assert not may(*approver(), verb, resource, "sre", AI_SRE)


@pytest.mark.parametrize(("verb", "resource"), [("create", "decisions"), ("list", "proposals")])
def test_someone_signed_in_but_not_an_approver_may_not_decide_or_look(verb, resource):
    assert not may("mallory", ["system:authenticated"], verb, resource, "sre", AI_SRE)
    assert not may(*approver(), verb, resource, "shop", AI_SRE)  # nor may approvers elsewhere


@pytest.mark.parametrize(("verb", "resource"), INVESTIGATOR_MAY)
def test_the_investigator_records_decisions_and_posts_proposals(verb, resource):
    assert allowed(INVESTIGATOR, verb, resource, "sre", AI_SRE)


@pytest.mark.parametrize(("verb", "resource"), INVESTIGATOR_MAY_NOT_DECIDE)
def test_the_investigator_may_not_make_or_change_a_decision(verb, resource):
    assert not allowed(INVESTIGATOR, verb, resource, "sre", AI_SRE)


@pytest.mark.parametrize(
    ("verb", "resource"), [*INVESTIGATOR_MAY, *INVESTIGATOR_MAY_NOT_DECIDE, ("list", "proposals")]
)
def test_the_workers_may_not_post_proposals_or_touch_decisions(verb, resource):
    """The agent's pod does both. A worker's findings reach people only through the database."""
    assert not allowed(WORKER, verb, resource, "sre", AI_SRE)


def test_the_fixer_may_read_decisions_only():
    assert allowed(FIXER, "list", "decisions", "sre", AI_SRE)
    for verb, resource in FIXER_MAY_NOT_DECIDE:
        assert not allowed(FIXER, verb, resource, "sre", AI_SRE), (verb, resource)


def custom_as(user: str | None = None, group: str | None = None) -> client.CustomObjectsApi:
    api = config.new_client_from_config(context=CONTEXT)
    if user:
        api.set_default_header("Impersonate-User", user)
    if group:
        api.set_default_header("Impersonate-Group", group)
    return client.CustomObjectsApi(api)


def decision(by: str, label: str | None = "7", **spec) -> dict:
    spec = {"action": "approve", "investigation": 7, "proposal": "a" * 64} | spec
    labels = {decisions.LABEL: label} if label else {}
    return {
        "apiVersion": f"{AI_SRE}/{decisions.VERSION}",
        "kind": "Decision",
        "metadata": {"generateName": "test-", "labels": labels},
        "spec": {key: value for key, value in spec.items() if value is not None} | {"by": by},
    }


def refusal(custom: client.CustomObjectsApi, body: dict, namespace: str = "sre") -> str | None:
    """Why Kubernetes refuses to create this decision, or None if it would. A dry run: nothing is
    kept, so the agent never sees it."""
    try:
        custom.create_namespaced_custom_object(
            AI_SRE, decisions.VERSION, namespace, "decisions", body, dry_run="All"
        )
    except ApiException as error:
        return json.loads(error.body)["message"]
    return None


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (decision("alice"), None),
        (decision("sam"), "spec.by must be your own name as Kubernetes knows you, alice"),
        (decision("alice", label="8"), "the label ai-sre.dev/investigation must name"),
        (decision("alice", label=None), "the label ai-sre.dev/investigation must name"),
        (decision("alice", proposal=None), "an approval names the investigation and the proposal"),
        (decision("alice", proposal="not a fingerprint"), "spec.proposal"),
        (decision("alice", action="reject", proposal=None), "a rejection names the investigation"),
        (decision("alice", action="pause", investigation=None, label=None, proposal=None), "a pause gives"),
        (decision("alice", action="delete_everything"), "spec.action"),
    ],
    ids=[
        "own name",
        "someone else's name",
        "label of another investigation",
        "no label",
        "approval without a fingerprint",
        "a fingerprint that isn't one",
        "rejection without a reason",
        "pause without a reason",
        "unknown action",
    ],
)
def test_kubernetes_lets_through_only_well_formed_decisions_in_the_makers_own_name(body, reason):
    found = refusal(custom_as("alice", APPROVERS), body)
    assert found is None if reason is None else reason in found, found


def test_a_decision_cannot_be_changed_once_made():
    """Made for real, by this machine's administrator, in a namespace the agent doesn't watch."""
    admin = custom_as()
    me = client.AuthenticationV1Api(config.new_client_from_config(context=CONTEXT))
    name_of_admin = me.create_self_subject_review(client.V1SelfSubjectReview()).status.user_info.username
    made = admin.create_namespaced_custom_object(
        AI_SRE, decisions.VERSION, "default", "decisions", decision(name_of_admin)
    )
    name = made["metadata"]["name"]
    try:
        with pytest.raises(ApiException) as refused:
            admin.patch_namespaced_custom_object(
                AI_SRE, decisions.VERSION, "default", "decisions", name, {"spec": {"investigation": 8}}
            )
        assert "a decision can't be changed once it's made" in json.loads(refused.value.body)["message"]
    finally:
        admin.delete_namespaced_custom_object(AI_SRE, decisions.VERSION, "default", "decisions", name)
