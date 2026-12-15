"""Metrics from Prometheus. The model picks from a fixed list and never writes a query."""

import math
from datetime import UTC, datetime
from typing import Literal

from pydantic import Field

from sre_agent.tools.base import Arguments, ServiceName, Sources, Tool, ToolError, timestamp

POINTS = 20

_HTTP = 'namespace="{namespace}",service="{service}"'
_PODS = 'namespace="{namespace}",container="{service}",pod=~"{service}-[a-z0-9]+-[a-z0-9]+"'
_DEPLOYMENT = 'namespace="{namespace}",deployment="{service}"'

# name: (unit, query)
METRICS = {
    "request_rate": ("requests per second", f"sum(rate(http_requests_total{{{_HTTP}}}[1m]))"),
    "error_ratio": (
        "share of requests failing with a 5xx status, from 0 to 1",
        f'(sum(rate(http_requests_total{{{_HTTP},status=~"5.."}}[1m])) or vector(0))'
        f" / sum(rate(http_requests_total{{{_HTTP}}}[1m]))",
    ),
    "latency_p95": (
        "seconds, 95th percentile",
        f"histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{{_HTTP}}}[1m])))",
    ),
    "memory": (
        "MiB used by the largest pod",
        f"max(container_memory_working_set_bytes{{{_PODS}}}) / 1048576",
    ),
    "cpu": ("CPU cores used by all pods", f"sum(rate(container_cpu_usage_seconds_total{{{_PODS}}}[1m]))"),
    "ready_replicas": ("pods", f"sum(kube_deployment_status_replicas_ready{{{_DEPLOYMENT}}})"),
    "connection_pool_use": (
        "share of the service's database connections in use, from 0 to 1, across all pods",
        f"sum(rate(db_pool_busy_seconds_total{{{_HTTP}}}[1m])) / sum(db_pool_connections{{{_HTTP}}})",
    ),
    "connection_wait": (
        "average seconds a request waits for a free database connection",
        f"sum(rate(db_pool_wait_seconds_total{{{_HTTP}}}[1m]))"
        f" / sum(rate(http_requests_total{{{_HTTP}}}[1m]))",
    ),
}


class MetricArguments(Arguments):
    service: ServiceName
    metric: Literal[tuple(METRICS)]
    minutes: int = Field(default=30, ge=5, le=360, description="How far back to look")


def build_query(metric: str, namespace: str, service: str) -> str:
    query = METRICS[metric][1]
    return query.replace("{namespace}", namespace).replace("{service}", service)


def get_metric(sources: Sources, arguments: MetricArguments) -> dict:
    end = datetime.now(UTC).timestamp()
    step = arguments.minutes * 60 / POINTS
    response = sources.prometheus.get(
        "/api/v1/query_range",
        params={
            "query": build_query(arguments.metric, sources.namespace, arguments.service),
            "start": end - arguments.minutes * 60,
            "end": end,
            "step": step,
        },
    )
    response.raise_for_status()
    series = response.json()["data"]["result"]
    points = [(float(at), float(value)) for at, value in series[0]["values"]] if series else []
    points = [(at, round(value, 4)) for at, value in points if math.isfinite(value)]
    if not points:
        raise ToolError(
            f"No {arguments.metric} data for '{arguments.service}' in the last {arguments.minutes} minutes"
        )

    def at(point: tuple[float, float]) -> dict:
        return {"time": timestamp(datetime.fromtimestamp(point[0], UTC)), "value": point[1]}

    return {
        "metric": arguments.metric,
        "unit": METRICS[arguments.metric][0],
        "lowest": at(min(points, key=lambda p: p[1])),
        "highest": at(max(points, key=lambda p: p[1])),
        "latest": at(points[-1]),
        "points": [[timestamp(datetime.fromtimestamp(t, UTC))[11:19], value] for t, value in points],
    }


TOOL = Tool(
    name="get_metric",
    description=(
        "Get one metric for a service over time, with its lowest, highest and latest values. "
        "Use it to see when a problem started and how bad it is. Times are UTC."
    ),
    arguments=MetricArguments,
    function=get_metric,
)
