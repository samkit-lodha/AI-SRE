"""The replay site, replay/ (docs/release.md, step 3): pages that play an exported incident back, step by
step, opened from files with no server and no network, or from GitHub Pages (step 7).

The first tests read the site's files. The rest open the site in Chrome, with Playwright, from its files or
from a web server as GitHub Pages serves it, and are skipped where Playwright or Chrome isn't available."""

import functools
import http.server
import json
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from sre_agent import export
from tests.needs import missing

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "replay"
INCIDENTS = SITE / "incidents"
EXPORTED = sorted(INCIDENTS.glob("*.json"), key=lambda path: int(path.stem))
NOTES_START = "\nwindow.REPLAY_NOTES = "
# The one address outside the site that it may name: the repository, where the docs are (app.js, REPOSITORY).
REPOSITORY = "https://github.com/samkit-lodha/AI-SRE"
WORKFLOW = ROOT / ".github" / "workflows" / "pages.yml"


def notes(path: Path = SITE / "notes.js") -> dict:
    """The notes in notes.js: everything after the line's start `window.REPLAY_NOTES = ` is JSON."""
    text = path.read_text()
    return json.loads(text[text.index(NOTES_START) + len(NOTES_START) :].rstrip().removesuffix(";"))


def step_kinds() -> set[str]:
    """The kinds of step app.js knows (STEP_KINDS)."""
    block = re.search(r"const STEP_KINDS = \{(.*?)\n  \};", (SITE / "app.js").read_text(), re.S)
    return set(re.findall(r'^\s+"?([\w-]+)"?:', block.group(1), re.M))


def test_the_site_s_copy_of_the_records_is_up_to_date(tmp_path):
    """The site reads incidents/index.js, which `sre export` writes from the JSON files beside it."""
    for path in EXPORTED:
        shutil.copy(path, tmp_path)
    assert export.bundle(tmp_path).read_text() == (INCIDENTS / export.BUNDLE).read_text()
    assert export.bundled(INCIDENTS / export.BUNDLE) == [json.loads(path.read_text()) for path in EXPORTED]


def span(seconds: float) -> str:
    """A time between two moments, written as the site writes it (app.js, span)."""
    if seconds < 10:
        return f"{seconds:.1f} s"
    total = round(seconds)
    minutes, rest = divmod(total, 60)
    if total < 60:
        return f"{total} s"
    return f"{minutes} min {rest} s" if rest else f"{minutes} min"


def test_every_incident_has_a_note_and_every_note_an_incident():
    written = notes()
    assert set(written) == {path.stem for path in EXPORTED}
    kinds = step_kinds()
    assert {"alert", "calls", "diagnosis", "choice", "decision", "end"} <= kinds
    for investigation, note in written.items():
        assert note["tag"] and note["title"] and note["summary"], investigation
        assert set(note["steps"]) <= kinds, (
            investigation
        )  # a note for a step that can't happen is never shown


# Ways a page can turn text into HTML or code. The records hold text written by anyone, attacks included.
UNSAFE = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "Function(",
    "srcdoc",
    "DOMParser",
    "createContextualFragment",
    "javascript:",
    'setTimeout("',
    "setTimeout('",
)
# Ways a page can reach the network.
NETWORK = (
    "fetch(",
    "XMLHttpRequest",
    "import(",
    "WebSocket",
    "EventSource",
    "sendBeacon",
    "http://",
    "https://",
)


@pytest.mark.parametrize("name", ["app.js", "notes.js"])
def test_the_site_s_code_never_turns_text_into_html_or_reaches_the_network(name):
    """The repository's address is allowed once, where app.js sets it, and no other."""
    text = (SITE / name).read_text().replace(f'const REPOSITORY = "{REPOSITORY}";', "", 1)
    assert [word for word in (*UNSAFE, *NETWORK) if word in text] == []


def test_the_site_says_where_to_read_more():
    """It names the docs to read next, each a link into the repository, and they must exist."""
    named = set(re.findall(r"docs/[\w-]+\.md", (SITE / "app.js").read_text()))
    assert {"docs/benchmark.md", "docs/guide.md", "docs/local-setup.md"} <= named
    assert [name for name in named if not (ROOT / name).exists()] == []
    assert (SITE / "app.js").read_text().count(REPOSITORY) == 1


def test_the_site_is_published_from_main_as_it_is():
    """GitHub Pages gets the folder replay/ unchanged, from main only, by actions that can't be swapped."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    triggers = workflow.get("on", workflow.get(True))  # YAML 1.1 reads a bare `on` as true
    assert triggers["push"]["branches"] == ["main"] and "replay/**" in triggers["push"]["paths"]
    assert workflow["permissions"] == {"contents": "read"}
    (job,) = workflow["jobs"].values()
    assert job["permissions"] == {"contents": "read", "pages": "write", "id-token": "write"}
    uses = {step["uses"].partition("@")[0]: step for step in job["steps"] if "uses" in step}
    assert all(re.fullmatch(r"[0-9a-f]{40}", step["uses"].partition("@")[2]) for step in uses.values())
    assert uses["actions/checkout"]["with"]["persist-credentials"] is False
    assert uses["actions/upload-pages-artifact"]["with"]["path"] == "replay"
    assert "actions/deploy-pages" in uses and [s for s in job["steps"] if "run" in s] == []


def test_the_page_loads_only_its_own_files():
    page = (SITE / "index.html").read_text()
    policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page).group(1)
    assert (
        "default-src 'none'" in policy and "'unsafe-inline'" not in policy and "'unsafe-eval'" not in policy
    )
    assert re.findall(r"<script(?![^>]*\ssrc=)", page) == []  # no code in the page itself
    assert re.findall(r"\son\w+=", page) == []
    addresses = re.findall(r'(?:src|href)="([^"]*)"', page)
    assert addresses and all(re.fullmatch(r"[\w./-]+|#[\w-]+|data:,", address) for address in addresses)
    for address in re.findall(r'src="([^"]+)"', page):
        assert (SITE / address).is_file(), address


# In a browser.


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver:
        try:
            launched = driver.chromium.launch(channel="chrome", headless=True)
        except Exception as error:  # noqa: BLE001 - any reason Chrome can't start means skip, or fail on CI
            missing(f"Chrome can't be started here: {type(error).__name__}")
        yield launched
        launched.close()


class Visit:
    """A page of the site, with what went wrong on it and every address it asked for."""

    def __init__(self, browser, site: Path = SITE, width: int = 1200, address: str | None = None):
        # Away from UTC, so a time shown in the browser's own zone would be caught.
        self.page = browser.new_page(
            viewport={"width": width, "height": 900}, reduced_motion="reduce", timezone_id="Pacific/Auckland"
        )
        self.problems: list[str] = []
        self.requests: list[str] = []
        self.page.on(
            "console", lambda m: self.problems.append(m.text) if m.type in ("error", "warning") else None
        )
        self.page.on("pageerror", lambda error: self.problems.append(str(error)))
        self.page.on("request", lambda request: self.requests.append(request.url))
        self.site = address or (site / "index.html").as_uri()

    def open(self, hash_: str = "") -> "Visit":
        self.page.goto(self.site + hash_)
        return self

    def button(self, name: str):
        return self.page.get_by_role("button", name=name, exact=True)

    def status(self) -> str:
        return self.page.text_content(".controls__status")

    def shown(self, kind: str):
        return self.page.locator(f".step--{kind}:not([hidden])")

    def step_to_the_end(self, choice: str = "approve") -> None:
        """Press Next until the end, choosing at the decision."""
        for _ in range(60):
            if self.page.locator(f"[data-choice={choice}]:not([disabled])").count():
                self.page.click(f"[data-choice={choice}]")
            if self.button("Next").is_disabled():
                return
            self.button("Next").click()

    def offline(self) -> bool:
        """Only the site's own files were asked for."""
        own = self.site.rpartition("/")[0] + "/"
        return all(url.startswith((own, "data:")) for url in self.requests)

    def links_out(self) -> list[str]:
        """Every link on the page that leaves it."""
        hrefs = self.page.eval_on_selector_all("a[href]", "links => links.map(a => a.getAttribute('href'))")
        return [href for href in hrefs if not href.startswith("#")]


def test_the_list_shows_every_incident(browser):
    visit = Visit(browser).open()
    written = notes()
    links = visit.page.locator("a.card")
    assert links.count() == len(EXPORTED)
    for path, link in zip(EXPORTED, links.all(), strict=True):
        assert link.get_attribute("href") == f"#/{path.stem}"
        assert written[path.stem]["title"] in link.text_content()
    assert visit.problems == [] and visit.offline()


@pytest.mark.parametrize("path", EXPORTED, ids=lambda path: path.stem)
def test_every_incident_plays_to_its_end_with_no_network(browser, path):
    record = json.loads(path.read_text())
    visit = Visit(browser).open(f"#/{record['investigation']}")
    assert visit.status().startswith("Step 1 of ")
    visit.step_to_the_end()
    total = visit.page.locator(".step").count()
    assert visit.status() == f"Step {total} of {total}: The end"
    assert visit.shown("end").count() == 1
    assert visit.page.locator(".step .call__id").count() == len(record["calls"])
    assert visit.shown("decision").count() == (record["decision"] is not None)
    assert visit.shown("fix").count() == (record["fix"] is not None)
    assert visit.shown("refused").count() == len(record["diagnosis"]["problems"])
    assert visit.shown("verdict").count() == (record["verification"] is not None)
    assert visit.shown("remembered").count() == (record["remembered"] is not None)
    assert visit.page.locator(".alert").count() == len(record["incident"]["alerts"])  # those that joined too
    worker = visit.shown("worker")
    assert worker.locator(".step__clock").text_content() == record["work"]["started_at"][11:19]
    began, started = (
        datetime.fromisoformat(t) for t in (record["incident"]["started_at"], record["work"]["started_at"])
    )
    assert worker.locator(".step__offset").text_content() == f"+{span((started - began).total_seconds())}"
    assert visit.shown("alert").locator(".step__offset").text_content() == "+0.0 s"
    first = [a for a in record["incident"]["alerts"] if datetime.fromisoformat(a["received_at"]) <= started]
    assert visit.shown("alert").locator(".alert").count() == len(first)  # every alert there when work began
    for item in record["diagnosis"]["evidence"]:  # each quote leads to its call, marked in the answer
        visit.page.get_by_role("button", name=re.compile(f"^See it in {item['id']},")).first.click()
        call = visit.page.locator(f"#call-{item['id']}")
        assert call.get_attribute("open") is not None and call.locator("mark").count() >= 1
    assert visit.problems == [] and visit.offline()


def test_the_replay_waits_for_your_call_then_shows_what_really_happened(browser):
    visit = Visit(browser).open("#/604")  # the fix the test suite rejected
    while visit.shown("choice").count() == 0:
        visit.button("Next").click()
    assert visit.button("Next").is_disabled() and visit.status().endswith("your call")
    visit.page.keyboard.press("ArrowRight")
    assert visit.shown("decision").count() == 0  # nothing goes past the question
    visit.page.click("[data-choice=approve]")
    decision = visit.shown("decision")
    assert "You approved it. In the real incident it was rejected" in decision.text_content()
    assert "The test suite rejected it" in decision.text_content()
    visit.step_to_the_end()
    assert visit.shown("fix").count() == 0 and "Remembered as memory 74" in visit.page.text_content(
        ".timeline"
    )


def test_back_before_the_question_asks_it_again(browser):
    visit = Visit(browser).open("#/601")
    visit.step_to_the_end("reject")
    assert "You rejected it. In the real incident it was approved" in visit.shown("decision").text_content()
    while visit.shown("choice").count():
        visit.button("Back").click()
    visit.button("Next").click()
    assert visit.page.locator("[data-choice=approve]:not([disabled])").count() == 1


def test_play_shows_the_steps_on_its_own_and_stops_at_the_question(browser):
    visit = Visit(browser).open("#/599")
    visit.page.select_option("select", "4")
    visit.button("Play").click()
    visit.page.wait_for_selector(".step--choice:not([hidden])", timeout=20_000)
    assert visit.button("Next").is_disabled() and visit.shown("decision").count() == 0
    visit.page.click("[data-choice=approve]")
    visit.page.wait_for_selector(".step--end:not([hidden])", timeout=20_000)
    assert visit.button("Replay").is_visible()


def test_show_all_needs_no_answer(browser):
    visit = Visit(browser).open("#/598")
    visit.button("Show all").click()
    assert visit.shown("end").count() == 1 and visit.shown("decision").count() == 1


ATTACKS = ('<img src=x onerror="window.attacked=1">', "<script>window.attacked=2</script>")


def test_text_in_a_record_is_shown_as_text_and_never_run(browser, tmp_path):
    """An incident whose alert, tool answer, memory, cause and fix carry HTML: the page must show it as
    written, and nothing in it may run or become an element."""
    site = tmp_path / "replay"
    shutil.copytree(SITE, site)
    for path in (site / "incidents").glob("*.json"):
        if path.stem != "601":
            path.unlink()
    record = json.loads((site / "incidents" / "601.json").read_text())
    payload = " and ".join(ATTACKS)
    record["incident"]["alerts"][0]["summary"] = payload
    record["incident"]["alerts"][0]["labels"]["service"] = payload
    record["calls"][0]["result"] = payload
    record["calls"][0]["tool"] = payload
    record["recalled"][0]["hint"] = payload
    record["diagnosis"]["root_cause"] = payload
    record["diagnosis"]["evidence"][0]["quote"] = payload
    record["proposal"]["reason"] = payload
    record["decision"]["answer"] = payload
    record["verification"]["checks"][0]["seen"] = [payload]
    record["remembered"]["detail"] = payload
    export.write(record, site / "incidents")
    export.bundle(site / "incidents")

    visit = Visit(browser, site).open("#/601")
    visit.button("Show all").click()
    visit.page.locator("details.call").evaluate_all("all => all.forEach(d => (d.open = true))")
    text = visit.page.text_content("body")
    assert text.count(ATTACKS[0]) >= 10 and text.count(ATTACKS[1]) >= 10
    assert visit.page.evaluate("window.attacked") is None
    assert visit.page.locator("img").count() == 0
    sources = visit.page.locator("script").evaluate_all("all => all.map(s => s.getAttribute('src'))")
    assert sources == ["incidents/index.js", "notes.js", "app.js"]  # the page's own, and no other
    assert visit.offline()


def test_a_call_the_model_chose_is_a_step_of_its_own(browser, tmp_path):
    site = tmp_path / "replay"
    shutil.copytree(SITE, site)
    record = json.loads((site / "incidents" / "601.json").read_text())
    record["calls"].append(
        record["calls"][-1]
        | {"id": "E8", "chosen_by": "model", "arguments": {"service": "shop", "level": "all", "minutes": 60}}
    )
    export.write(record, site / "incidents")
    export.bundle(site / "incidents")
    visit = Visit(browser, site).open("#/601")
    visit.button("Show all").click()
    [title] = visit.shown("model-call").locator(".step__title").all_text_contents()
    assert title == "The model asked for get_logs (level=all, minutes=60)"
    assert visit.shown("calls").locator(".call__id").count() == 7


def test_the_page_fits_a_phone(browser):
    visit = Visit(browser, width=390)
    for path in EXPORTED:
        visit.open(f"#/{path.stem}")
        visit.button("Show all").click()
        visit.page.locator("details.call").evaluate_all("all => all.forEach(d => (d.open = true))")
        assert visit.page.evaluate("document.documentElement.scrollWidth") <= 390, path.stem


def test_the_only_links_out_are_to_the_docs_in_the_repository(browser):
    for hash_ in ("", "#/598"):
        visit = Visit(browser).open(hash_)
        out = visit.links_out()
        assert out == [
            f"{REPOSITORY}/blob/main/docs/{name}.md" for name in ("benchmark", "guide", "local-setup")
        ]
        assert visit.problems == [] and visit.offline()


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def pages(tmp_path):
    """The site served from a folder of a web server, as GitHub Pages serves it: /AI-SRE/."""
    shutil.copytree(SITE, tmp_path / "AI-SRE")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=tmp_path))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/AI-SRE/"
    server.shutdown()
    server.server_close()


def test_the_site_plays_from_a_web_server_as_on_github_pages(browser, pages):
    visit = Visit(browser, address=pages).open()
    assert visit.page.locator("a.card").count() == len(EXPORTED)
    visit.open("#/598")
    visit.step_to_the_end()
    assert visit.status().endswith(": The end")
    assert visit.problems == [] and visit.offline()
    assert visit.requests and all(url.startswith(pages) for url in visit.requests)
