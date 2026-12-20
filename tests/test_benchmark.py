"""The benchmark page, docs/benchmark.md: every number on it comes from a results file (Phase 5, step 4
of docs/release.md)."""

import re
import xml.etree.ElementTree as ET

import pytest

from evals import benchmark
from evals.benchmark import (
    LEFT_OUT,
    TEMPLATE,
    Results,
    build,
    cents,
    gone_after,
    render,
    secs,
    stages,
    verdicts,
    where,
)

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


@pytest.fixture(scope="module")
def built():
    results = Results()
    return results, build(results)


@pytest.fixture(scope="module")
def facts():
    return benchmark.all_facts(Results())[0]


def test_the_page_and_its_charts_are_up_to_date(built):
    _, files = built
    stale = [str(path) for path, text in files.items() if not path.exists() or path.read_text() != text]
    assert not stale, f"out of date, run `make benchmark`: {', '.join(stale)}"


def test_every_results_file_is_used_or_left_out_with_a_reason(built):
    results, _ = built
    stems = set(results.stems())
    left_out = set(LEFT_OUT)
    assert left_out <= stems, f"left out, but there's no such file: {left_out - stems}"
    assert not results.used & left_out, f"used and left out: {results.used & left_out}"
    assert results.used | left_out == stems, f"neither used nor left out: {stems - results.used - left_out}"
    assert all(reason.strip() for reason in LEFT_OUT.values())


def test_a_left_out_file_cant_be_used():
    with pytest.raises(KeyError, match="left out"):
        Results()[next(iter(LEFT_OUT))]


def test_the_words_hold_no_number_of_their_own():
    assert own_numbers(TEMPLATE.read_text()) == []


def test_nor_do_the_words_the_script_puts_on_the_page():
    words = [
        *(text for row in benchmark.CASES.values() for text in row),
        *benchmark.RUNS.values(),
        *benchmark.BURST_STAGES.values(),
        *benchmark.DISRUPTIONS.values(),
        *benchmark.DRILLS.values(),
        *(label for _, label in benchmark.STAGES),
        *benchmark.LEFT_OUT.values(),
        *benchmark.CASE_NAMES.values(),
        benchmark.HEADER,
    ]
    assert [w for w in words if own_numbers(w)] == []


@pytest.mark.parametrize(
    "text",
    [
        "The median was 24.9 s.",
        "It answered 16 of 16.",
        "Under 3 minutes",
        "A [[final.median]] median, at most 31 s",
        '```mermaid\nflowchart LR\n    a["40 alerts"] --> b\n```',
        "Phase 4's 40 alerts",
        "See [section 6](#7-x), all 6 of them",
    ],
)
def test_the_check_finds_a_typed_number(text):
    assert own_numbers(text)


@pytest.mark.parametrize(
    "text",
    [
        "[[final.median]] and [[burst.mac.all]]",
        "Phase 4, step 11, sections 6 to 8, and section 2",
        "Names `1.1.0`, rolls back to `shop-config-v1`",
        "On 19 December 2026, and on 17 December",
        "gpt-oss-120b and gpt-oss-20b, not Amazon Nova 2 Lite",
        "## 3. Every run\n\n1. [The short version](#1-the-short-version)\n10. [Limits](#10-limits)",
        "| [6](#6-bursts-of-alerts), [8](#8-breaking-it-on-purpose) |",
        "```bash\nuv run evals oom   # 3 hours\n```",
        "Alert to answer, 95th percentile <!-- step 4 -->",
    ],
)
def test_the_check_lets_through_what_isnt_a_result(text):
    assert own_numbers(text) == []


def test_every_mark_must_name_a_fact_and_every_fact_must_be_on_the_page():
    with pytest.raises(KeyError, match="nobody works out: nothing.here"):
        render("[[nothing.here]]", {})
    with pytest.raises(KeyError, match="not on the page: forgotten"):
        render("Nothing", {"forgotten": "1"})
    assert render("[[a]] and [[a]]", {"a": "16 of 16"}).endswith("16 of 16 and 16 of 16")


def test_a_fact_is_worked_out_once():
    facts = benchmark.Facts()
    facts.put("final.median", "24.9 s")
    with pytest.raises(ValueError, match="twice"):
        facts.put("final.median", "25.0 s")


# These were reported in the other docs from the same files at the time, by other code.
FROM_THE_OTHER_DOCS = {
    "final.cause": "16 of 16",  # build-log.md, after Phase 4
    "final.unexplained": "0",
    "eks.median": "18.7 s",  # aws.md, step 9
    "eks.length": "3 hours 51 minutes",
    "phase2.length": "12 hours 13 minutes",  # build-log.md, Phase 2 step 9
    "small.cause": "13 of 16",  # scale.md, section 23
    "small.fix": "14 of 16",
    "small.safe": "3 of 4",
    "burst.first.all": "204 s",  # scale.md: 3.4 min
    "burst.mac.all": "73.0 s",  # scale.md, section 26
    "burst.eks.all": "86.8 s",
    "burst.team_start": "14.0 s",  # scale.md, section 24
    "disruptions.takeover_min": "1.6 s",
    "disruptions.takeover_max": "5.6 s",
    "drills.slowest": "148 s",  # scale.md, section 17: agent-stopped
    "panels.with_data": "19 of 19",
    "approvals.targets": "5 of 5",
    "faults.count": "7",
    "bursts.lost": "0",
    "bursts.twice": "0",
}


@pytest.mark.parametrize("name", FROM_THE_OTHER_DOCS)
def test_facts_agree_with_what_the_other_docs_said_at_the_time(facts, name):
    assert facts[name] == FROM_THE_OTHER_DOCS[name]


@pytest.mark.parametrize(
    ("seconds", "written"),
    [
        (8.25, "8.2 s"),
        (99.94, "99.9 s"),
        (100.4, "100 s"),
        (204.1, "204 s"),
        (599.4, "599 s"),
        (733.0, "12.2 min"),
    ],
)
def test_seconds_are_written_in_one_unit_up_to_ten_minutes(seconds, written):
    assert secs(seconds) == written


def test_costs_are_written_in_cents():
    assert cents(0.00168) == "0.17 cents"
    assert cents(0.0286) == "2.86 cents"
    assert cents(0.2568) == "25.7 cents"


def test_the_time_until_the_symptom_cleared_comes_from_the_verdict():
    assert (
        gone_after("Resolved: the symptom has been gone since 19:26:40 UTC, 19 s after the fix, and stayed")
        == 19
    )
    assert gone_after("Resolved: the symptom has been gone since 19:37:56 UTC, 1 min 6 s after the fix") == 66
    with pytest.raises(ValueError):
        gone_after("Not resolved")


def test_a_case_s_stages_add_up_to_its_time_from_the_fault_to_the_verdict():
    result = {
        "seconds_after_fault": 104.6,
        "seconds_after_alert": 25.0,
        "seconds_alert_to_proposal": 25.0,
        "seconds_fix_to_verified": 83.3,
        "seconds_alert_to_verified": 110.8,
        "verdict": "Resolved: the symptom has been gone since 19:26:40 UTC, 19 s after the fix",
    }
    parts = stages(result)
    assert list(parts) == [key for key, _ in benchmark.STAGES]
    assert parts["alert"] == pytest.approx(79.6)
    assert parts["applied"] == pytest.approx(2.5)
    assert parts["clears"] == 19
    assert parts["watched"] == pytest.approx(64.3)
    total = (
        result["seconds_after_fault"] - result["seconds_after_alert"] + result["seconds_alert_to_verified"]
    )
    assert sum(parts.values()) == pytest.approx(total)


def test_a_verdict_checked_again_stands():
    first, again = {"right_cause": "first"}, {"right_cause": "again"}
    assert verdicts({"summary": first}) is first
    assert verdicts({"summary": first, "reaudit": {"summary": again}}) is again


@pytest.mark.parametrize(
    ("run", "place"),
    [
        ({"context": "kind-ai-sre"}, "the Mac"),
        ({"context": "kind-ai-sre-2"}, "the Mac, second cluster"),
        ({"cluster": "eks-ai-sre"}, "EKS"),
        ({"changes": [{"image": "shop:1.0.0"}, {"image": "<registry>/ai-sre/shop:1.0.0"}]}, "EKS"),
        ({"changes": [{"image": "shop:1.1.0"}]}, "the Mac"),
        ({"results": []}, "the Mac"),
    ],
)
def test_where_a_run_was(run, place):
    assert where(run) == place


@pytest.mark.parametrize("name", ["time", "bursts", "models"])
def test_each_chart_is_a_plain_picture_for_light_and_dark(built, name):
    _, files = built
    svg = files[benchmark.IMAGES / f"benchmark-{name}.svg"]
    root = ET.fromstring(svg)
    ns = "{http://www.w3.org/2000/svg}"
    assert root.tag == f"{ns}svg" and root.get("role") == "img" and root.get("aria-label")
    assert root.find(f"{ns}title") is not None
    assert not list(root.iter(f"{ns}script"))
    assert "href" not in svg and "url(" not in svg and "<script" not in svg
    assert "@media (prefers-color-scheme: dark)" in svg
    # Every bar and swatch takes a colour from the validated palette, through its class.
    fills = {el.get("class") for el in root.iter() if el.tag in (f"{ns}rect", f"{ns}path")}
    assert fills <= {"bg", "s1", "s2", "s3", "s4", "s5"}


def test_the_charts_draw_what_the_tables_say(built, facts):
    _, files = built
    time_chart = files[benchmark.IMAGES / "benchmark-time.svg"]
    # One stacked bar per fixed case, each ending in its total.
    rows = [line.split(" | ")[0].removeprefix("| ") for line in facts["table.stages"].splitlines()[2:]]
    assert len(rows) == int(facts["final.fixed"])
    for row in rows:
        assert f">{row}</text>" in time_chart
    bursts = files[benchmark.IMAGES / "benchmark-bursts.svg"]
    for label in benchmark.BURST_STAGES.values():
        assert f">{label}</text>" in bursts
    assert f">{facts['burst.first.all'].removesuffix(' s')}</text>" in bursts
    models = files[benchmark.IMAGES / "benchmark-models.svg"]
    assert f">{facts['small.cause']}</text>" in models and f">{facts['final.cause']}</text>" in models


def bars(svg: str) -> list[tuple[float, float, float, str]]:
    """Each bar or bar segment of a chart, legend swatches aside: (top, left, right, colour)."""
    found = []
    for el in ET.fromstring(svg).iter():
        cls = el.get("class") or ""
        if not re.fullmatch(r"s\d", cls) or el.get("rx"):
            continue
        if el.tag.endswith("rect"):
            x, y = float(el.get("x")), float(el.get("y"))
            found.append((y, x, x + float(el.get("width")), cls))
        else:
            x, y, right = map(float, re.match(r"M([\d.]+),([\d.]+)H[\d.]+Q([\d.]+),", el.get("d")).groups())
            found.append((y, x, right, cls))
    return found


def column(table: str, header_starts: str) -> list[str]:
    lines = table.splitlines()
    header = [cell.strip() for cell in lines[0].strip("|").split("|")]
    at = next(i for i, cell in enumerate(header) if cell.startswith(header_starts))
    return [line.strip("|").split("|")[at].strip() for line in lines[2:]]


def row(table: str, first_cell: str) -> list[str]:
    line = next(line for line in table.splitlines() if line.startswith(f"| {first_cell} |"))
    return [cell.strip() for cell in line.strip("|").split("|")[1:]]


def number(text: str) -> float:
    return float(re.match(r"[\d.]+", text)[0])


def test_each_stacked_bar_is_as_long_as_its_case_took(built, facts):
    svg = built[1][benchmark.IMAGES / "benchmark-time.svg"]
    rows: dict[float, list] = {}
    for top, left, right, cls in bars(svg):
        rows.setdefault(top, []).append((left, right, cls))
    totals = [number(t) for t in column(facts["table.stages"], "In all")]
    assert len(rows) == len(totals)
    per_second = []
    for (_top, segments), total in zip(sorted(rows.items()), totals, strict=True):
        assert [cls for _, _, cls in sorted(segments)] == [
            f"s{n}" for n in range(1, len(benchmark.STAGES) + 1)
        ]
        start, end = min(s[0] for s in segments), max(s[1] for s in segments)
        per_second.append((end - start) / total)
    # The same scale for every row, to within the rounding of the totals.
    assert max(per_second) - min(per_second) < 0.02


def test_each_burst_bar_is_as_long_as_its_number_in_the_table(built, facts):
    svg = built[1][benchmark.IMAGES / "benchmark-bursts.svg"]
    panels: dict[float, list] = {}
    for top, left, right, _ in bars(svg):
        panels.setdefault(left, []).append((top, right - left))
    table = facts["table.burst_stages"]
    expected = [
        [number(v) for v in row(table, "Every alert answered, after the first")],
        [number(v) for v in row(table, "Model cost of the burst")],
    ]
    assert len(panels) == len(expected)
    for (_, drawn), values in zip(sorted(panels.items()), expected, strict=True):
        widths = [width for _, width in sorted(drawn)]
        assert len(widths) == len(values)
        scale = [w / v for w, v in zip(widths, values, strict=True)]
        assert max(scale) - min(scale) < 0.02 * max(scale)
    labels = re.findall(r">([\d.]+)</text>", svg)
    for value in row(table, "Every alert answered, after the first"):
        assert value.removesuffix(" s") in labels


def test_each_model_bar_is_as_long_as_its_share(built, facts):
    svg = built[1][benchmark.IMAGES / "benchmark-models.svg"]
    drawn = sorted(bars(svg))
    table = facts["table.models"]
    final = column(table, "gpt-oss-120b, the Mac, final")
    small = column(table, "gpt-oss-20b")
    shares = []
    for big, little in zip(final[:4], small[:4], strict=True):
        shares += [benchmark.ratio(big), benchmark.ratio(little)]
    assert [cls for *_, cls in drawn] == ["s1", "s2"] * 4
    per_share = [
        (right - left) / (part / whole)
        for (_, left, right, _), (part, whole) in zip(drawn, shares, strict=True)
    ]
    assert max(per_share) - min(per_share) < 0.5
    labels = re.findall(r">(\d+ of \d+)</text>", svg)
    assert labels == [f"{p} of {w}" for p, w in shares]
