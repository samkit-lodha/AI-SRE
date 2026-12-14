"""The agent's answer, and the check that its evidence is real."""

import re
from typing import Literal

from pydantic import BaseModel, Field

MIN_QUOTE_CHARS = 4
MIN_SOURCES = 2


class Evidence(BaseModel):
    id: str = Field(description="ID of the tool result the quote comes from, such as E2")
    quote: str = Field(
        description="The few words that matter, copied exactly from that tool result. Under 150 characters"
    )
    shows: str = Field(description="What the quote proves, in one sentence")


class Diagnosis(BaseModel):
    outcome: Literal["diagnosed", "inconclusive"] = Field(
        description="Use inconclusive when the evidence doesn't establish one cause"
    )
    root_cause: str = Field(
        description=(
            "The specific cause in one or two sentences: what changed or ran out, and how that "
            "produces the symptom. If inconclusive, what is known and what is missing"
        )
    )
    confidence: Literal["low", "medium", "high"]
    evidence: list[Evidence] = Field(description="Two to four quotes that support the root cause")


def _plain(text: str) -> str:
    """Ignore differences in spacing, quotation marks and escaping."""
    return re.sub(r"""\\n|[\s\\"'`]""", "", text).lower()


def problem_with(item: Evidence, results: dict[str, str]) -> str | None:
    """Compare a quote with the tool result it cites. None means the quote is real."""
    if item.id not in results:
        return f"{item.id} is not a tool result. Use one of: {', '.join(results)}."
    source = _plain(results[item.id])
    parts = [_plain(part) for part in re.split(r"\.{3,}|…", item.quote) if _plain(part)]
    if sum(map(len, parts)) < MIN_QUOTE_CHARS:
        return f"The quote for {item.id} is too short to prove anything."
    if not all(part in source for part in parts):
        return f"This quote is not in {item.id}: {item.quote!r}. Copy the text exactly."
    return None


def verify(diagnosis: Diagnosis, results: dict[str, str]) -> tuple[Diagnosis | None, list[str]]:
    """Remove quotes that aren't real, and say why. A diagnosis needs two sources that hold up.

    Returns None in place of the diagnosis if too little real evidence is left.
    """
    checked = [(item, problem_with(item, results)) for item in diagnosis.evidence]
    real = [item for item, problem in checked if problem is None]
    problems = [problem for _, problem in checked if problem]
    if diagnosis.outcome == "diagnosed" and len({item.id for item in real}) < MIN_SOURCES:
        problems.append(f"A diagnosis needs exact quotes from at least {MIN_SOURCES} different tool results.")
        return None, problems
    return diagnosis.model_copy(update={"evidence": real}), problems
