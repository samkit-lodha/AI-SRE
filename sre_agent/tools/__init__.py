"""The investigation tools. All of them are read-only."""

import httpx

from sre_agent import kube
from sre_agent.settings import Settings
from sre_agent.tools import logs, metrics, workloads
from sre_agent.tools.base import Sources, Tool, ToolError

TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in (metrics.TOOL, workloads.DEPLOYMENT, workloads.ROLLOUTS, workloads.PODS, logs.TOOL)
}


def open_sources(settings: Settings) -> Sources:
    return Sources(
        namespace=settings.namespace,
        kube=kube.connect(settings),
        prometheus=httpx.Client(base_url=settings.prometheus_url, timeout=10),
    )


__all__ = ["TOOLS", "Sources", "Tool", "ToolError", "open_sources"]
