"""What each of the two identities may do, asked of the local cluster itself after `make agent`.
Skipped if the cluster isn't reachable."""

import pytest
from kubernetes import client, config

CONTEXT = "kind-ai-sre"
FIXER = "fixer"
INVESTIGATOR = "investigator"
RBAC = "rbac.authorization.k8s.io"


def allowed(account: str, verb: str, resource: str, namespace: str = "shop", group: str = "") -> bool:
    """Ask Kubernetes whether the service account sre/<account> may do this, with the groups every
    service account has. Uses this machine's admin rights to ask, as `kubectl auth can-i --as` does."""
    resource, _, subresource = resource.partition("/")
    review = client.V1SubjectAccessReview(
        spec=client.V1SubjectAccessReviewSpec(
            user=f"system:serviceaccount:sre:{account}",
            groups=["system:serviceaccounts", "system:serviceaccounts:sre", "system:authenticated"],
            resource_attributes=client.V1ResourceAttributes(
                namespace=namespace, verb=verb, group=group, resource=resource, subresource=subresource
            ),
        )
    )
    api = client.AuthorizationV1Api(config.new_client_from_config(context=CONTEXT))
    return api.create_subject_access_review(review).status.allowed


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
