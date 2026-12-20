"""The docs must match what was built: every link and anchor they use resolves, every `make` target they
name exists, every file of the repository they name is there, and every results file they cite was saved.
Phase 4, step 12 of docs/scale.md."""

import re
import tomllib
from functools import cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = sorted([ROOT / "README.md", ROOT / "replay" / "README.md", *(ROOT / "docs").glob("*.md")])
# The build log records what existed on each day, so files it names may have been renamed since.
CURRENT = [d for d in DOCS if d.name != "build-log.md"]
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
FENCE = re.compile(r"^```.*?^```", re.S | re.M)
CODE = re.compile(r"`([^`\n]+)`")
TOP = ("deploy/", "sre_agent/", "evals/", "loadtest/", "tests/", "docs/", "faults/", "replay/")
# Where GitHub Pages publishes the replay site (docs/release.md, step 7).
SITE_ADDRESS = "https://samkit-lodha.github.io/AI-SRE/"
RESULTS = re.compile(r"\b((?:loadtest|faults|approvals|drill-[a-z-]+)-20\d\d-\d\d-\d\d-\d{4})\b")


def name(doc: Path) -> str:
    return str(doc.relative_to(ROOT))


def without_code_blocks(text: str) -> str:
    return FENCE.sub("", text)


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces as hyphens."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading.strip().lower())
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


@cache
def anchors(doc: Path) -> frozenset[str]:
    found, seen = set(), {}
    for line in without_code_blocks(doc.read_text()).splitlines():
        if match := re.match(r"#{1,6} (.+)", line):
            base = slug(match.group(1))
            n = seen.get(base, 0)
            seen[base] = n + 1
            found.add(base if n == 0 else f"{base}-{n}")
    return frozenset(found)


def links(doc: Path) -> list[str]:
    return [t for t in LINK.findall(without_code_blocks(doc.read_text())) if not re.match(r"[a-z]+:", t)]


@pytest.mark.parametrize("doc", DOCS, ids=name)
def test_every_link_and_anchor_resolves(doc):
    broken = []
    for target in links(doc):
        path, _, anchor = target.partition("#")
        file = (doc.parent / path).resolve() if path else doc
        if not file.exists():
            broken.append(f"{target}: no such file")
        elif anchor and file.suffix == ".md" and anchor not in anchors(file):
            broken.append(f"{target}: no such heading in {file.name}")
    assert not broken, "\n".join(broken)


# A newcomer's way through the docs (docs/release.md, section 1): from the README to the replay site, then
# the benchmark or the guided tour, then local setup. Each page on the way links to the next ones.
NEWCOMER = {
    "README.md": ["replay/", "docs/benchmark.md", "docs/guide.md", "docs/local-setup.md"],
    "replay/README.md": ["../docs/benchmark.md", "../docs/guide.md", "../README.md"],
    "docs/benchmark.md": ["../replay/", "guide.md", "local-setup.md"],
    "docs/guide.md": ["../replay/", "benchmark.md", "local-setup.md"],
}


@pytest.mark.parametrize("page", NEWCOMER)
def test_a_newcomer_can_follow_the_way_through_the_docs(page):
    targets = {link.partition("#")[0] for link in links(ROOT / page)}
    assert set(NEWCOMER[page]) - targets == set()


def test_the_replay_site_has_one_address_everywhere():
    """The address GitHub Pages gives the repository the site links to (app.js, REPOSITORY), on each page
    of the way through, and no other site on github.io."""
    owner, repository = re.search(
        r'const REPOSITORY = "https://github\.com/([\w-]+)/([\w.-]+)";',
        (ROOT / "replay" / "app.js").read_text(),
    ).groups()
    assert f"https://{owner.lower()}.github.io/{repository}/" == SITE_ADDRESS
    for page in NEWCOMER:
        assert SITE_ADDRESS in LINK.findall((ROOT / page).read_text()), page
    named = {
        a for doc in DOCS for a in re.findall(r"https?://[\w.-]+\.github\.io/[^\s)>`\]]*", doc.read_text())
    }
    assert named <= {SITE_ADDRESS}


# A video GitHub plays in a page: one uploaded to GitHub, its link alone on a line (docs/release.md, step 8).
UPLOADED_VIDEO = re.compile(
    r"^https://github\.com/user-attachments/assets/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.M
)
LENGTH = re.compile(r"(\d+) minutes? (\d+) seconds")


def test_the_readme_plays_the_video_before_anything_else():
    """The video, once, at the top of the README, said to be as long as the guide says it is."""
    readme = (ROOT / "README.md").read_text()
    top = readme.split("\n## ")[0]
    assert len(UPLOADED_VIDEO.findall(readme)) == 1 and UPLOADED_VIDEO.search(top)
    guide = (ROOT / "docs" / "guide.md").read_text().split("### The video", 1)[1]
    assert LENGTH.search(top) and LENGTH.search(top).groups() == LENGTH.search(guide).groups()


def test_the_licence_is_mit_and_said_so_where_it_applies():
    assert (ROOT / "LICENSE").read_text().startswith("MIT License\n\nCopyright (c) ")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["license"] == "MIT" and project["license-files"] == ["LICENSE"]
    assert "LICENSE" in links(ROOT / "README.md")


@cache
def make_targets() -> frozenset[str]:
    return frozenset(re.findall(r"^([a-z][\w-]*):", (ROOT / "Makefile").read_text(), re.M))


def code(doc: Path) -> list[str]:
    """Inline code, and each line of the code blocks other than diagrams."""
    text = doc.read_text()
    blocks = [
        line
        for block in FENCE.findall(text)
        if not block.startswith("```mermaid")
        for line in block.splitlines()[1:-1]
    ]
    return CODE.findall(without_code_blocks(text)) + blocks


@pytest.mark.parametrize("doc", DOCS, ids=name)
def test_every_make_target_named_exists(doc):
    named = {t for snippet in code(doc) for t in re.findall(r"(?:^|[\s;&|(])make ([a-z][\w-]*)", snippet)}
    assert named <= make_targets(), sorted(named - make_targets())


def looks_like_a_file(token: str) -> bool:
    """`deploy/aws/connect.sh` or `evals/results/` is a file or folder; `deploy/sre-agent` is a Kubernetes
    object, as kubectl names it."""
    return token.endswith("/") or token.count("/") >= 2 or "." in token.rsplit("/", 1)[-1]


def paths(doc: Path) -> set[str]:
    found = set()
    for snippet in code(doc):
        for token in re.split(r"[\s,;()='\"]+", snippet):
            token = token.rstrip(".:")
            if token.startswith(TOP) and looks_like_a_file(token) and not re.search(r"[<>*{}$…]", token):
                found.add(token.split("#")[0].split(":")[0])
    return found


@pytest.mark.parametrize("doc", CURRENT, ids=name)
def test_every_file_of_the_repository_named_exists(doc):
    missing = sorted(p for p in paths(doc) if not (ROOT / p).exists())
    assert not missing, missing


@pytest.mark.parametrize("doc", DOCS, ids=name)
def test_every_results_file_cited_was_saved(doc):
    cited = set(RESULTS.findall(doc.read_text()))
    missing = sorted(c for c in cited if not (ROOT / "evals" / "results" / f"{c}.json").exists())
    assert not missing, missing


def test_files_are_told_apart_from_kubernetes_objects():
    assert looks_like_a_file("deploy/aws/connect.sh")
    assert looks_like_a_file("evals/results/")
    assert looks_like_a_file("sre_agent/memory.py")
    assert not looks_like_a_file("deploy/sre-agent")


def test_the_anchors_follow_githubs_rules():
    assert slug("8. The steps") == "8-the-steps"
    assert slug("### The tool: `uv run loadtest`".lstrip("# ")) == "the-tool-uv-run-loadtest"
    assert slug("16. Many alerts at once (Phase 4)") == "16-many-alerts-at-once-phase-4"
    assert slug("What it can't do yet") == "what-it-cant-do-yet"
