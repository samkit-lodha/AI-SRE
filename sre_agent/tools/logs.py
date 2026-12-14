"""Container logs, with repeated entries grouped so thousands of lines fit in one short result."""

import re
from typing import Literal

from kubernetes.client import ApiException
from pydantic import Field

from sre_agent.tools.base import Sources, Tool, ToolError, redact
from sre_agent.tools.workloads import ServiceArguments, list_pods, read_deployment

MAX_PODS = 5
MAX_LINES = 5_000
MAX_BYTES = 2_000_000
MAX_GROUPS = 8
HEAD_CHARS = 300
TAIL_CHARS = 900

# Where a new log entry starts. Other lines, such as a stack trace, belong to the entry above them.
_START = re.compile(r"^(\d{4}-\d\d-\d\d[ T]|(DEBUG|INFO|WARNING|ERROR|CRITICAL):)")
_ERROR = re.compile(r"\b(ERROR|CRITICAL|FATAL|PANIC)\b|^Traceback ", re.I)
_VARIABLE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f-]{27}\b|\b(?=[a-f]*\d)[0-9a-f]{8,}\b|\d+")


class LogArguments(ServiceArguments):
    level: Literal["errors", "all"] = Field(
        default="errors", description="Only errors and crashes, or every entry"
    )
    previous: bool = Field(
        default=False, description="Read the container before its last restart, to see why it exited"
    )
    minutes: int = Field(default=15, ge=1, le=360, description="How far back to look")


def split_entries(text: str) -> list[tuple[str, str]]:
    """Split raw log text into (time, entry) pairs. Every line starts with a Kubernetes timestamp."""
    entries: list[tuple[str, list[str]]] = []
    for raw in text.splitlines():
        at, _, line = raw.partition(" ")
        crash = line.startswith("Traceback ") and not (entries and _ERROR.search(entries[-1][1][0]))
        if not entries or _START.match(line) or crash:
            entries.append((at[:19] + "Z", [line]))
        else:
            entries[-1][1].append(line)
    return [(at, "\n".join(lines)) for at, lines in entries]


def shorten(entry: str) -> str:
    """Keep the start and the end: the last lines of a stack trace name the actual error."""
    if len(entry) <= HEAD_CHARS + TAIL_CHARS:
        return entry
    return f"{entry[:HEAD_CHARS]}\n... [cut] ...\n{entry[-TAIL_CHARS:]}"


def group(entries: list[tuple[str, str, str]]) -> list[dict]:
    """Merge (time, pod, entry) items that differ only in numbers and IDs, most frequent first."""
    groups: dict[str, dict] = {}
    for at, pod, entry in sorted(entries):
        lines = entry.splitlines() or [""]
        key = _VARIABLE.sub("#", f"{lines[0]}\n{lines[-1]}")
        found = groups.setdefault(key, {"count": 0, "first": at, "last": at, "pods": set(), "latest": ""})
        found["count"] += 1
        found["last"] = at
        found["pods"].add(pod)
        found["latest"] = entry
    ordered = sorted(groups.values(), key=lambda g: g["count"], reverse=True)
    return [g | {"pods": sorted(g["pods"]), "latest": shorten(redact(g["latest"]))} for g in ordered]


def get_logs(sources: Sources, arguments: LogArguments) -> dict:
    pods = list_pods(sources, read_deployment(sources, arguments.service))
    if not pods:
        raise ToolError(f"'{arguments.service}' has no pods, so there are no logs")
    pods.sort(key=lambda pod: pod.metadata.creation_timestamp, reverse=True)

    entries, skipped, partial = [], [], []
    for pod in pods[:MAX_PODS]:
        name = pod.metadata.name
        try:
            response = sources.kube.core.read_namespaced_pod_log(
                name,
                sources.namespace,
                container=arguments.service,
                previous=arguments.previous,
                since_seconds=arguments.minutes * 60,
                tail_lines=MAX_LINES,
                limit_bytes=MAX_BYTES,
                timestamps=True,
                _preload_content=False,
            )
        except ApiException as error:
            # Normal for a pod that hasn't restarted, or whose container hasn't started yet.
            if error.status not in (400, 404):
                raise
            skipped.append(name)
            continue
        text = response.data.decode("utf-8", "replace")
        if text.count("\n") >= MAX_LINES or len(response.data) >= MAX_BYTES:
            partial.append(name)
        entries += [(at, name, entry) for at, entry in split_entries(text)]

    read = len(entries)
    if arguments.level == "errors":
        entries = [e for e in entries if _ERROR.search(e[2].partition("\n")[0])]
    groups = group(entries)
    result = {
        "entries_read": read,
        "entries_matching": len(entries),
        "groups_most_frequent_first": groups[:MAX_GROUPS],
        "groups_not_shown": max(0, len(groups) - MAX_GROUPS),
    }
    if skipped:
        result["pods_without_logs"] = skipped
    if partial:
        result["warning"] = (
            f"Only the newest lines were read for {', '.join(partial)}, so counts are too low and "
            "the first times are too late"
        )
    if len(pods) > MAX_PODS:
        result["pods_not_read"] = len(pods) - MAX_PODS
    return result


TOOL = Tool(
    name="get_logs",
    description=(
        "Get a service's logs. Similar entries are grouped with a count, first and last time, and the "
        "latest example. Set previous=true for pods that are restarting. Logs of deleted pods are lost."
    ),
    arguments=LogArguments,
    function=get_logs,
)
