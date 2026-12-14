"""What every investigation tool has in common: checked arguments, size limits and redaction."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
from kubernetes.client import ApiException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from urllib3.exceptions import HTTPError

from sre_agent.kube import Kube

# Results go to a language model, so they must stay small.
MAX_RESULT_CHARS = 12_000

# The pattern also keeps model-written text out of queries. A service shares its Deployment's name.
ServiceName = Annotated[
    str,
    Field(
        pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$",
        description="Service name, as in the alert's service label",
    ),
]

SENSITIVE_NAME = re.compile(r"passw|secret|token|credential|api_?key|access_?key|private_?key", re.I)
_SECRETS = (
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}"), r"\1 [redacted]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[redacted]"),
    (re.compile(r"(://[^\s:/@]+):[^\s@/]+@"), r"\1:[redacted]@"),
    (
        re.compile(
            r"(?i)([\w-]*(?:passw(?:or)?d|secret|token|api[_-]?key|access[_-]?key)[\w-]*[\"']?\s*[=:]\s*[\"']?)"
            r"[^\s\"',&]+"
        ),
        r"\1[redacted]",
    ),
)


class ToolError(Exception):
    """A failure the model should see, such as a name that doesn't exist."""


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class Sources:
    """Everything the tools are allowed to read from."""

    namespace: str
    kube: Kube
    prometheus: httpx.Client


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    arguments: type[Arguments]
    function: Callable[[Sources, Any], dict]

    def run(self, sources: Sources, arguments: dict) -> str:
        """Run the tool and return JSON text. Raises ToolError for any expected failure."""
        try:
            checked = self.arguments.model_validate(arguments)
        except ValidationError as error:
            problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
            raise ToolError(f"Invalid arguments. {problems}") from error
        try:
            result = self.function(sources, checked)
        except ApiException as error:
            raise ToolError(f"Kubernetes refused the request: {error.status} {error.reason}") from error
        except (HTTPError, httpx.HTTPError) as error:
            raise ToolError(f"The data source could not be reached: {type(error).__name__}") from error
        text = json.dumps(result, separators=(",", ":"), ensure_ascii=False)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "... [cut short: result too long]"
        return text


def redact(text: str) -> str:
    """Remove values that look like credentials. A safety net, not a guarantee."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def timestamp(moment: datetime | None) -> str | None:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None
