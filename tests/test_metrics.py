"""The agent's numbers for Prometheus (sre_agent/metrics.py), worked out from a real database, and the
alerts and dashboard built on them (docs/scale.md, step 4). Skipped where the database isn't reachable."""

import json
import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from sre_agent import metrics, server, store
from sre_agent.agent import Investigation
from sre_agent.alerts import parse
from tests.test_queue import DIAGNOSED, FIX, INCONCLUSIVE, payload

DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "local"
SAMPLE = re.compile(r"^([a-z_]+)(\{[^}]*\})? (\S+)$")


def numbers(text: str) -> dict[str, float]:
    """Each sample in Prometheus' text format, by its name and labels. Fails on a line it can't read, or a
    sample whose metric has no description and type."""
    described, values = set(), {}
    for line in text.splitlines():
        if line.startswith("# HELP "):
            described.add(line.split()[2])
            continue
        if line.startswith("# TYPE "):
            assert line.split()[2] in described
            continue
        name, labels, value = SAMPLE.match(line).groups()
        assert re.sub(r"_(bucket|sum|count)$", "", name) in described or name in described, name
        values[name + (labels or "")] = float(value)
    return values


def render(connection, settings, **changes) -> dict[str, float]:
    return numbers(metrics.render(connection, settings.model_copy(update=changes)))


def queue(connection, count: int) -> None:
    for number in range(count):
        store.receive(connection, parse(payload(f"f{number}", service=f"service-{number}")))


def done(connection, job, outcome=INCONCLUSIVE, **counts) -> None:
    result = Investigation(outcome, [], [], 5, 1, 0.1, proposal=FIX if outcome is DIAGNOSED else None)
    requests, throttled = counts.get("requests", 1), counts.get("throttled", 0)
    store.record_requests(connection, job.investigation_id, requests, throttled)
    store.finish(connection, job.investigation_id, result)
    store.release(connection, job.investigation_id)


def test_with_nothing_to_do_every_number_is_there_and_zero(connection, settings):
    found = render(connection, settings)
    assert found["sre_work_ready"] == 0
    assert found['sre_investigations{status="queued"}'] == 0
    assert found["sre_oldest_waiting_seconds"] == 0
    assert found['sre_alert_to_outcome_seconds_bucket{le="+Inf"}'] == 0
    assert found["sre_hourly_cap"] == settings.max_investigations_per_hour
    assert "sre_oldest_unsent_seconds" not in found  # there is no relay without SQS


def test_work_ready_counts_what_a_worker_could_start_now(connection, settings):
    queue(connection, 4)
    running = store.take_job(connection, "m", 100)
    finished = store.take_job(connection, "m", 100)
    done(connection, finished, DIAGNOSED)
    store.decide(connection, finished.investigation_id, approved=True, by="sam")
    connection.execute(
        "UPDATE investigations SET created_at = now() - interval '30 seconds' WHERE status = 'queued'"
    )
    found = render(connection, settings)
    # 2 waiting, 1 running, 1 decision to carry on.
    assert found["sre_work_ready"] == 4
    assert found['sre_investigations{status="queued"}'] == 2
    assert found['sre_investigations{status="running"}'] == 1
    assert found["sre_decisions_waiting"] == 1
    assert 30 <= found["sre_oldest_waiting_seconds"] < 40
    store.release(connection, running.investigation_id)


def test_work_held_back_by_the_hourly_cap_is_waiting_but_not_ready(connection, settings):
    queue(connection, 5)
    job = store.take_job(connection, "m", 3)
    done(connection, job)
    found = render(connection, settings, max_investigations_per_hour=3)
    # 1 started this hour, so 2 more may start: of the 4 waiting, 2 are held back.
    assert found["sre_held_back"] == 2
    assert found["sre_work_ready"] == 2


def test_times_are_counted_into_their_buckets(connection, settings):
    queue(connection, 1)
    job = store.take_job(connection, "m", 100)
    connection.execute(
        "UPDATE investigations SET created_at = started_at - interval '40 seconds' WHERE id = %s",
        (job.investigation_id,),
    )
    connection.execute("UPDATE incidents SET started_at = now() - interval '100 seconds'")
    done(connection, job)
    found = render(connection, settings)
    assert found['sre_wait_seconds_bucket{le="30"}'] == 0
    assert found['sre_wait_seconds_bucket{le="45"}'] == 1
    assert found["sre_wait_seconds_count"] == 1
    assert 40 <= found["sre_wait_seconds_sum"] < 41
    assert found['sre_alert_to_outcome_seconds_bucket{le="90"}'] == 0
    assert found['sre_alert_to_outcome_seconds_bucket{le="120"}'] == 1
    assert found['sre_investigations_finished_total{result="answered"}'] == 1


def test_work_turned_away_by_bedrock_is_counted_but_isnt_an_outcome(connection, settings):
    queue(connection, 1)
    job = store.take_job(connection, "m", 100)
    store.record_requests(connection, job.investigation_id, 3, 3)
    store.fail(connection, job.investigation_id, "ModelBusy: too many requests", throttled=True)
    store.release(connection, job.investigation_id)
    found = render(connection, settings)
    assert found["sre_model_requests_total"] == 3
    assert found["sre_model_throttled_requests_total"] == 3
    assert found['sre_investigations{status="throttled"}'] == 1
    assert found['sre_investigations{status="queued"}'] == 1  # queued again
    assert found['sre_investigations_finished_total{result="throttled"}'] == 1
    assert found['sre_investigations_finished_total{result="answered"}'] == 0
    assert found['sre_alert_to_outcome_seconds_bucket{le="+Inf"}'] == 0


def test_only_answers_are_outcomes_and_skipped_work_has_no_time(connection, settings):
    """Found in the drills: skipped work, which never started, was counted only in the +Inf bucket of the
    investigating time, and its median showed an hour."""
    queue(connection, 3)
    failed = store.take_job(connection, "m", 100)
    store.fail(connection, failed.investigation_id, "RuntimeError: broken")
    store.release(connection, failed.investigation_id)
    answered = store.take_job(connection, "m", 100)
    done(connection, answered, DIAGNOSED)
    # The third alert clears before any worker gets to it, so its work is skipped.
    cleared = connection.execute(
        "SELECT incident_id FROM investigations WHERE status = 'queued'"
        " AND incident_id <> (SELECT incident_id FROM investigations WHERE id = %s)",
        (failed.investigation_id,),
    ).fetchone()[0]
    connection.execute("UPDATE incidents SET resolved_at = now() WHERE id = %s", (cleared,))
    retried = store.take_job(connection, "m", 100)  # skips the cleared one, takes the failed one's retry
    found = render(connection, settings)
    store.release(connection, retried.investigation_id)
    assert found['sre_investigations_finished_total{result="answered"}'] == 1
    assert found['sre_investigations_finished_total{result="failed"}'] == 1
    assert found['sre_investigations_finished_total{result="skipped"}'] == 1
    assert found["sre_investigation_seconds_count"] == 2  # the failed one and the answer: they ran
    assert found["sre_alert_to_outcome_seconds_count"] == 1  # the answer only
    # An answer stays one as people decide on it, so the count never goes down.
    store.decide(connection, answered.investigation_id, approved=True, by="sam")
    assert render(connection, settings)['sre_investigations_finished_total{result="answered"}'] == 1


def test_model_use_and_its_cost(connection, settings):
    queue(connection, 1)
    job = store.take_job(connection, "m", 100)
    done(connection, job, requests=2)
    connection.execute(
        "UPDATE investigations SET input_tokens = 1000000, output_tokens = 100000, embedding_tokens = 50000"
    )
    found = render(connection, settings)
    assert found["sre_model_requests_total"] == 2
    assert found['sre_model_tokens_total{kind="output"}'] == 100000
    expected = settings.input_price + 0.1 * settings.output_price + 0.05 * settings.embedding_price
    assert found["sre_model_cost_dollars_total"] == pytest.approx(expected, abs=1e-6)


def test_each_model_s_tokens_cost_that_model_s_prices(connection, settings):
    large = settings.model_copy(
        update={"model_id": "openai.gpt-oss-120b-1:0", "input_price": 0.1545, "output_price": 0.618}
    )
    queue(connection, 2)
    for model in ("openai.gpt-oss-120b-1:0", "openai.gpt-oss-20b-1:0"):
        done(connection, store.take_job(connection, model, 100))
    connection.execute(
        "UPDATE investigations SET input_tokens = 1000000, output_tokens = 1000000, embedding_tokens = 0"
    )
    found = render(connection, large)
    assert found["sre_model_requests_total"] == 2
    assert found['sre_model_tokens_total{kind="input"}'] == 2000000
    expected = (0.1545 + 0.618) + (0.0721 + 0.309)
    assert found["sre_model_cost_dollars_total"] == pytest.approx(expected, abs=1e-6)


def test_manual_investigations_are_not_counted(connection, settings):
    queue(connection, 1)
    incident = connection.execute("SELECT id FROM incidents").fetchone()[0]
    store.start_manual(connection, incident, "m")
    assert render(connection, settings)['sre_investigations{status="running"}'] == 0


def test_with_sqs_the_relay_s_delay_is_shown(connection, settings):
    queue(connection, 2)
    connection.execute("UPDATE investigations SET created_at = now() - interval '90 seconds'")
    url = "https://sqs.ap-southeast-2.amazonaws.com/111122223333/q"  # AWS's example account number
    assert render(connection, settings, queue_url=url)["sre_oldest_unsent_seconds"] >= 90
    connection.execute("UPDATE investigations SET sent_at = now()")
    assert render(connection, settings, queue_url=url)["sre_oldest_unsent_seconds"] == 0


def stubbed(monkeypatch) -> None:
    monkeypatch.setattr(server.verify, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server.decisions, "watch", lambda settings, stopping: stopping.wait())
    monkeypatch.setattr(server, "keep_house", lambda settings, stopping: stopping.wait())


def test_the_agent_serves_its_numbers_to_prometheus(connection, settings, monkeypatch):
    stubbed(monkeypatch)
    queue(connection, 1)
    with TestClient(server.create_app(settings)) as client:
        page = client.get("/metrics")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert numbers(page.text)["sre_work_ready"] == 1


def test_without_its_database_the_page_says_so(settings, monkeypatch):
    """Prometheus then records the page as down, which sets off AgentNotReporting."""
    stubbed(monkeypatch)
    unreachable = settings.model_copy(
        update={"database_url": "postgresql://sre:x@127.0.0.1:1/sre", "migrate_on_start": False}
    )
    with TestClient(server.create_app(unreachable)) as client:
        assert client.get("/metrics").status_code == 503


# The alerts about the agent, and where they go.


def rules() -> list[dict]:
    rule = yaml.safe_load((DEPLOY / "agent" / "agent-alerts.yaml").read_text())
    return [r for group in rule["spec"]["groups"] for r in group["rules"]]


def receiver_for(labels: dict) -> str:
    """Where Alertmanager sends an alert with these labels: the first route whose matchers all match."""
    config = yaml.safe_load((DEPLOY / "monitoring-values.yaml").read_text())["alertmanager"]["config"]
    for route in config["route"]["routes"]:
        matchers = [re.fullmatch(r'(\w+) = "([^"]*)"', m).groups() for m in route["matchers"]]
        if all(labels.get(name) == value for name, value in matchers):
            return route["receiver"]
    return config["route"]["receiver"]


def test_alerts_about_the_agent_go_to_people_never_to_the_agent():
    found = rules()
    assert {r["alert"] for r in found} == {
        "AgentWorkWaiting", "AgentNoWorker", "AgentModelThrottled", "AgentRelayBehind", "AgentFixerDown",
        "AgentFixWaiting", "AgentNotReporting",
    }  # fmt: skip
    for rule in found:
        assert rule["labels"]["namespace"] == "sre", rule["alert"]
        assert receiver_for({"alertname": rule["alert"], **rule["labels"]}) == "people", rule["alert"]
    assert receiver_for({"alertname": "HighErrorRate", "namespace": "shop"}) == "sre-agent"


def test_the_people_receiver_is_not_the_agent():
    config = yaml.safe_load((DEPLOY / "monitoring-values.yaml").read_text())["alertmanager"]["config"]
    people = next(r for r in config["receivers"] if r["name"] == "people")
    assert all("sre-agent" not in hook["url"] for hook in people["webhook_configs"])


def test_the_agent_ignores_alerts_about_itself_even_if_sent_to_it(connection, settings, monkeypatch):
    stubbed(monkeypatch)
    about_the_agent = payload("f9", namespace="sre", alertname="AgentNoWorker", service="sre-worker")
    with TestClient(server.create_app(settings)) as client:
        response = client.post(
            "/alerts",
            json={"alerts": [about_the_agent]},
            headers={"Authorization": f"Bearer {settings.webhook_token.get_secret_value()}"},
        )
    assert response.json() == {"opened": 0}
    assert connection.execute("SELECT count(*) FROM incidents").fetchone()[0] == 0


def test_every_number_the_alerts_the_dashboard_and_keda_use_exists(connection, settings):
    """A misspelt metric would leave an alert silent, a panel empty, or the workers unscaled, without any
    error."""
    url = "https://sqs.ap-southeast-2.amazonaws.com/111122223333/q"  # AWS's example account number
    ours = {re.sub(r"\{.*", "", name) for name in render(connection, settings, queue_url=url)}
    ours |= {re.sub(r"_(bucket|sum|count)$", "", name) for name in ours}
    others = {"kube_deployment_status_replicas_available", "up", "ALERTS"}
    dashboard = yaml.safe_load((DEPLOY / "agent" / "dashboard.yaml").read_text())
    panels = json.loads(dashboard["data"]["ai-sre-bursts.json"])["panels"]
    queries = [rule["expr"] for rule in rules()]
    queries += [target["expr"] for panel in panels for target in panel["targets"]]
    scaling = yaml.safe_load((DEPLOY / "agent" / "scaling.yaml").read_text())
    queries += [trigger["metadata"]["query"] for trigger in scaling["spec"]["triggers"]]
    for query in queries:
        for name in re.findall(r"\b(sre_[a-z_]+|kube_[a-z_]+|up|ALERTS)\b", query):
            assert name in ours or name in others, (name, query)


def test_the_dashboard_never_adds_up_the_agent_s_copies():
    """Every copy of the agent reports the same totals, read from the database. Added up, they'd count
    everything twice once there are two copies (step 8), so the panels take the largest instead. And the
    cost of the last hour mustn't look only at the newest pod: a restart starts a new series."""
    dashboard = yaml.safe_load((DEPLOY / "agent" / "dashboard.yaml").read_text())
    queries = [
        target["expr"]
        for panel in json.loads(dashboard["data"]["ai-sre-bursts.json"])["panels"]
        for target in panel["targets"]
    ]
    for query in queries:
        assert not re.search(r"\bsum\b(?: by \([a-z]+\))? ?\((?:rate|increase)\(sre_", query), query
    assert (
        "max(sre_model_cost_dollars_total) - min_over_time(max(sre_model_cost_dollars_total)[1h:1m])"
        in queries
    )
