"""Read-only Kubernetes clients."""

import os
from dataclasses import dataclass

from kubernetes import client, config

from sre_agent.settings import Settings


@dataclass(frozen=True)
class Kube:
    core: client.CoreV1Api
    apps: client.AppsV1Api


def connect(settings: Settings) -> Kube:
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        configuration = client.Configuration()
        config.load_incluster_config(configuration)
        api = client.ApiClient(configuration)
    else:
        api = config.new_client_from_config(context=settings.kube_context)
        api.set_default_header("Impersonate-User", settings.service_account)
    return Kube(client.CoreV1Api(api), client.AppsV1Api(api))
