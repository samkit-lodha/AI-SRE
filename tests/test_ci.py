"""The workflow that runs the tests on GitHub, .github/workflows/tests.yml: what starts it, what it may do,
that it runs what `make test` runs, and the database it gives the tests. Then the rule in tests/needs.py: a
test missing what the workflow provides skips on the Mac and fails on GitHub."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from sre_agent.settings import Settings
from tests.needs import missing

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"
LOCAL_DATABASE = ROOT / "deploy" / "local" / "agent" / "postgres.yaml"


def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def job() -> dict:
    return workflow()["jobs"]["test"]


def test_it_runs_on_every_push_and_pull_request():
    triggers = workflow()[True]  # YAML 1.1 reads the key `on` as true
    assert set(triggers) == {"push", "pull_request", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["**"]}
    assert "pull_request_target" not in WORKFLOW.read_text()


def test_it_may_only_read_the_repository_and_holds_no_secrets():
    assert workflow()["permissions"] == {"contents": "read"}
    assert "permissions" not in job()
    assert "secrets." not in WORKFLOW.read_text()


def test_it_runs_what_make_test_runs():
    make_test = re.search(r"^test:.*\n((?:\t.*\n)+)", (ROOT / "Makefile").read_text(), re.M)[1]
    commands = [line.strip() for line in make_test.splitlines()]
    runs = [step["run"] for step in job()["steps"] if "run" in step]
    assert runs[0] == "uv sync --locked"
    assert [run.removesuffix(" -rs") for run in runs[1:]] == commands  # -rs: say why each test was skipped


def test_each_action_is_pinned_to_a_commit_and_the_checkout_keeps_no_token():
    steps = [step for step in job()["steps"] if "uses" in step]
    assert steps and all(re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]) for step in steps)
    checkout = next(step for step in steps if step["uses"].startswith("actions/checkout@"))
    assert checkout["with"] == {"persist-credentials": False, "fetch-depth": 0}


def test_the_database_is_the_agents_own_image_pinned_and_signed_in_to_as_on_the_mac():
    service = job()["services"]["postgres"]
    agents = re.search(r"image: (\S+)", LOCAL_DATABASE.read_text())[1]
    assert re.fullmatch(rf"{re.escape(agents)}@sha256:[0-9a-f]{{64}}", service["image"])
    address = urlsplit(job()["env"]["SRE_DATABASE_URL"])
    host_port = service["ports"][0].split(":")[0]
    assert (address.hostname, str(address.port)) == ("localhost", host_port)
    assert (address.username, address.password) == (
        service["env"]["POSTGRES_USER"],
        service["env"]["POSTGRES_PASSWORD"],
    )
    mac = urlsplit(Settings.model_fields["database_url"].default)
    assert (address.username, address.password, address.path) == (mac.username, mac.password, mac.path)


def test_a_missing_service_skips_on_the_mac_and_fails_on_github(monkeypatch):
    # Caught as any outcome: a skip that escaped would skip this test, not fail it.
    monkeypatch.delenv("CI", raising=False)
    with pytest.raises(BaseException) as outcome:
        missing("no database")
    assert outcome.type is pytest.skip.Exception and "no database" in str(outcome.value)
    monkeypatch.setenv("CI", "true")  # as GitHub sets it on every run
    with pytest.raises(BaseException) as outcome:
        missing("no database")
    assert outcome.type is pytest.fail.Exception
    assert "no database, though the workflow provides it" in str(outcome.value)
