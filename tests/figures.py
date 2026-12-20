"""Finding figures typed into a page by hand, for the tests of pages whose numbers must come from the saved
results: the benchmark page (tests/test_benchmark.py) and the headlines (tests/test_headlines.py)."""

import re

FENCE = re.compile(r"^```(\w*)\n.*?^```$", re.M | re.S)

# What may hold a figure without being a result. Everything else must be a [[mark]].
NOT_RESULTS = [
    r"\[\[[a-z0-9_.]+\]\]",  # a mark, filled in from the results
    r"`[^`\n]*`",  # code: commands, files, settings, versions
    r"\[\d+\]\(#\d+-[^)\s]*\)",  # a link to a numbered section, by its number
    r"\]\([^)\s]*\)",  # where a link goes
    r"<!--.*?-->",
    r"\b(?:[Pp]hase|[Ss]tep|[Ss]ections?) \d+(?: to \d+)?",
    r"gpt-oss-(?:120|20)b",
    r"Nova 2 Lite",
    r"\b\d{1,2} December(?: \d{4})?",
    r"(?m)^#{1,6} \d+\.",  # numbered headings
    r"(?m)^ *\d+\. ",  # numbered lists
    r"95th percentile",
]


def own_numbers(text: str) -> list[str]:
    """The figures in some page text that aren't marks, outside the few kinds that aren't results.
    Code blocks are skipped, but not diagrams, which are text a reader sees."""
    text = FENCE.sub(lambda m: m[0] if m[1] == "mermaid" else "", text)
    for pattern in NOT_RESULTS:
        text = re.sub(pattern, " ", text, flags=re.S)
    return [line.strip() for line in text.splitlines() if re.search(r"\d", line)]
