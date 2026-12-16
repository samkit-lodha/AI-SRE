"""Kubernetes clients. Each program acts as its own service account, which decides what it may do."""

import os
from dataclasses import dataclass

from kubernetes import client, config

from sre_agent.settings import Settings


@dataclass(frozen=True)
class Kube:
    core: client.CoreV1Api
    apps: client.AppsV1Api
    authentication: client.AuthenticationV1Api
    custom: client.CustomObjectsApi


def _clients(api: client.ApiClient) -> Kube:
    return Kube(
        client.CoreV1Api(api),
        client.AppsV1Api(api),
        client.AuthenticationV1Api(api),
        client.CustomObjectsApi(api),
    )


def connect(settings: Settings, account: str | None = None) -> Kube:
    """In the cluster, act as the pod's own service account. Outside it, act as `account` (by default
    the investigator's), so the same permissions apply as in the cluster, instead of the developer's
    admin rights."""
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        configuration = client.Configuration()
        config.load_incluster_config(configuration)
        api = client.ApiClient(configuration)
    else:
        api = config.new_client_from_config(context=settings.kube_context)
        api.set_default_header("Impersonate-User", account or settings.service_account)
    return _clients(api)


def as_person(settings: Settings, user: str | None = None, group: str | None = None) -> Kube:
    """Act as the person running the command, with their own kubectl sign-in for `kube_context`, so
    Kubernetes decides what they may do. The test suite acts as `user` in `group` instead, which an
    administrator may do (impersonation), so its decisions are its own."""
    api = config.new_client_from_config(context=settings.kube_context)
    if user:
        api.set_default_header("Impersonate-User", user)
    if group:
        api.set_default_header("Impersonate-Group", group)
    return _clients(api)


def whoami(kube: Kube) -> str:
    """The identity Kubernetes sees for these clients."""
    review = kube.authentication.create_self_subject_review(client.V1SelfSubjectReview())
    return review.status.user_info.username
