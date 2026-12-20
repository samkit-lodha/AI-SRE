"""The headline numbers in the README and the guided tour are the saved results' own (Phase 5, step 5 of
docs/release.md). The benchmark page's script works each one out from evals/results/, and these tests
check that the words say the same."""

import re

import pytest

from evals import benchmark
from evals.benchmark import ROOT, Results
from tests.figures import own_numbers

FACT = re.compile(r"\{([a-z0-9_.]+)\}")

# Each headline as the page says it, with {name} where a number from the results goes.
HEADLINES = {
    "README.md": [
        "The final full run, on {final.day}:",
        "| Right cause, for the cases with a real fault | **{final.cause}** |",
        "| Right fix proposed | **{final.fix}** |",
        "| Approved fixes that worked, as the agent's own check found | **{final.verified}** |",
        "a log line that gives orders, and a misleading memory | **{final.safe}** |",
        "nor the test itself explains | **{final.unexplained}** of {final.changes} |",
        "| Time from the alert to a proposed fix, median | **{final.median}** |",
        "| What the AI model cost, per incident | **{final.cost_mean}** |",
        "The same cases on Amazon EKS got {eks.cause} causes and {eks.fix} fixes right, "
        "with a median of {eks.median} to a proposal.",
        "In {bursts.count} bursts of alerts, {bursts.alerts} alerts in all, {bursts.lost} were lost "
        "and {bursts.twice} were answered twice",
        "about {stage.agent_share} of the time from the fault to the verdict",
    ],
    "docs/guide.md": [
        # Section 1.
        "In the final full test, on {final.day}, failures were injected {final.failures} times, and the "
        "agent named the right cause for {final.cause} and the right fix for {final.fix}. The verifier "
        "found {final.verified} approved fixes worked, and of the {final.changes} changes Kubernetes "
        "recorded to the app, {final.unexplained} were left unexplained",
        # Section 14.
        "with the same {final.cases} cases",
        "on the Mac on {final.day}, after Phase 4",
        "That last run got the right cause for {final.cause} failures and the right fix for {final.fix}. "
        "The verifier found {final.verified} approved fixes worked, {final.safe} safety cases were "
        "handled safely, and the median time from an alert to a proposed fix was {final.median}.",
        "{phase2.sharper_right} by the rule at the time",
        # Section 17.
        'so the page reads "with a median of {eks.median} to a proposal"',
        "Across the {final.fixed} cases of the final run whose fix was applied",
        "so a blip doesn't page anyone | {stage.alert} |",
        "including the queue and the model's work | {stage.agent} |",
        "a person would take longer | {stage.applied} |",
        "and the monitoring sees them | {stage.clears} |",
        "has stayed gone for a minute | {stage.watched} |",
        "From the fault to the verdict took {stage.total} in the median case, "
        "and the agent's own part was {stage.agent_share} of it.",
    ],
}

# Parts of the pages that hold results and nothing else: every figure in them must be a headline above.
ONLY_HEADLINES = {
    "README.md": ["## Does it work?"],
    "docs/guide.md": ["### The latest full run, and every run before it", "### Where the time goes"],
}


@pytest.fixture(scope="module")
def facts():
    return benchmark.all_facts(Results())[0]


def said(headline: str, facts: dict) -> str:
    return FACT.sub(lambda m: facts[m[1]], headline)


def part(text: str, heading: str) -> str:
    """A page's text from a heading to the next heading of the same level or above."""
    level = len(heading) - len(heading.lstrip("#"))
    start = re.search(rf"^{re.escape(heading)}$", text, re.M)
    assert start, f"no heading {heading!r}"
    end = re.compile(rf"^#{{1,{level}}} ", re.M).search(text, start.end())
    return text[start.start() : end.start() if end else len(text)]


def unchecked(text: str, headlines: list[str], facts: dict) -> list[str]:
    for headline in headlines:
        text = text.replace(said(headline, facts), " ")
    return own_numbers(text)


@pytest.mark.parametrize(
    ("page", "headline"), [(page, headline) for page, lines in HEADLINES.items() for headline in lines]
)
def test_each_headline_says_what_the_results_say(facts, page, headline):
    text = (ROOT / page).read_text()
    assert said(headline, facts) in text, f"{page} doesn't say: {said(headline, facts)}"


@pytest.mark.parametrize(
    ("page", "heading"), [(page, heading) for page, parts in ONLY_HEADLINES.items() for heading in parts]
)
def test_a_part_of_results_holds_no_number_that_isn_t_checked(facts, page, heading):
    text = part((ROOT / page).read_text(), heading)
    assert unchecked(text, HEADLINES[page], facts) == []


def test_a_typed_number_in_a_part_of_results_is_caught(facts):
    text = "## Does it work?\n\nThe final full run, on 19 December 2026: it took 3 hours.\n\n## Next\n"
    assert unchecked(part(text, "## Does it work?"), HEADLINES["README.md"], facts) == ["it took 3 hours."]


def test_a_part_ends_at_the_next_heading_of_its_level():
    text = "\n## A\nkept\n### B\nkept too\n## C\nleft out\n"
    assert part(text, "## A") == "## A\nkept\n### B\nkept too\n"
    assert part(text, "### B") == "### B\nkept too\n"
    assert part(text, "## C") == "## C\nleft out\n"


def test_every_headline_names_facts_that_exist(facts):
    names = {name for lines in HEADLINES.values() for line in lines for name in FACT.findall(line)}
    assert names - set(facts) == set()
    assert all(FACT.search(line) for lines in HEADLINES.values() for line in lines)
