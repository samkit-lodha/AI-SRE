"""The load test's own logic: the copies of the app, the burst it sends, and how it scores the outcome.
No cluster, database or model is needed."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
import yaml
from botocore.exceptions import ClientError

from loadtest import copies, run
from loadtest.run import (
    KINDS,
    STOPPED_BEFORE_FINISHING,
    Takeover,
    busy_worker,
    critical_left_waiting,
    database_back,
    disrupt_now,
    percentile,
    plan,
    reconnect,
    restart_database,
    scaling_times,
    stop_active_copy,
    summarize,
    unfinished,
)
from sre_agent.alerts import parse
from sre_agent.settings import Settings

T0 = datetime(2026, 12, 18, 9, tzinfo=UTC)
PODS = {copies.name(n): {"pod": f"{copies.name(n)}-abc-{n}", "uid": f"uid-{n}"} for n in range(1, 11)}


def test_a_copy_is_the_shop_renamed_throughout():
    deployment, service, monitor, loadgen = copies.manifests(3)
    assert deployment["metadata"]["name"] == "shop-03" and deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["selector"] == {"matchLabels": {"app": "shop-03"}}
    pod = deployment["spec"]["template"]
    assert pod["metadata"]["labels"] == {"app": "shop-03"}
    # Alerts about a pod name the service by its container.
    assert pod["spec"]["containers"][0]["name"] == "shop-03"
    assert pod["spec"]["containers"][0]["image"] == "shop:1.0.0"
    assert pod["spec"]["containers"][0]["envFrom"] == [{"configMapRef": {"name": "shop-config-v1"}}]
    assert (service["metadata"]["name"], service["spec"]["selector"]) == ("shop-03", {"app": "shop-03"})
    assert monitor["spec"]["selector"] == {"matchLabels": {"app": "shop-03"}}
    assert loadgen["metadata"] == {"name": "loadgen-shop-03", "namespace": "traffic"}
    env = {e["name"]: e["value"] for e in loadgen["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env == {"TARGET_URL": "http://shop-03.shop.svc.cluster.local", "REQUESTS_PER_SECOND": "2"}


def test_the_burst_uses_the_real_alert_rules_and_severities():
    rules = yaml.safe_load(Path("deploy/local/alerts.yaml").read_text())["spec"]["groups"][0]["rules"]
    assert {(k.name, k.severity) for k in KINDS} == {(r["alert"], r["labels"]["severity"]) for r in rules}


def test_each_alert_is_named_and_grouped_as_the_agent_does_it():
    burst = plan(PODS, 60, seed=4)
    assert len(burst) == 40 and len({p.key for p in burst}) == 40
    assert all(0 <= p.at < 60 for p in burst)
    assert [p.key for p in burst] == [p.key for p in plan(PODS, 60, seed=4)]
    for planned in burst:
        payload = {
            "fingerprint": "f",
            "labels": planned.labels,
            "annotations": {},
            "startsAt": T0.isoformat(),
        }
        alert = parse(payload)
        assert alert.problem == planned.key
        assert alert.incident_key(by_service=False) == planned.incident_key(grouped=False) == planned.key
        assert alert.incident_key(by_service=True) == planned.incident_key(grouped=True)
    # Grouped by service, the 40 alerts are 10 incidents: one for each copy.
    assert {p.incident_key(grouped=True) for p in burst} == {f"shop/{copy}" for copy in PODS}
    oom = next(p for p in burst if p.key == "ContainerOOMKilled/shop/shop-07")
    assert oom.labels["pod"] == "shop-07-abc-7" and oom.labels["reason"] == "OOMKilled"
    assert oom.annotations == {"summary": "shop-07-abc-7 was killed for exceeding its memory limit"}


def test_percentile_by_nearest_rank():
    assert percentile([], 0.95) is None
    assert percentile([5.0], 0.95) == 5.0
    assert percentile(list(range(1, 21)), 0.95) == 19
    assert percentile(list(range(1, 41)), 0.5) == 20


def row(key, incident, investigation, status, severity="critical", queued=0, started=1, finished=9, **more):
    return {
        "incident": incident,
        "key": key,
        "severity": severity,
        "received_at": T0 + timedelta(seconds=queued),
        "investigation": investigation,
        "status": status,
        "created_at": T0 + timedelta(seconds=queued),
        "started_at": T0 + timedelta(seconds=started) if started is not None else None,
        "finished_at": T0 + timedelta(seconds=finished) if finished is not None else None,
        "error": None,
        "worker": None,
        "model_requests": 4,
        "throttled_requests": 0,
        "input_tokens": 6000,
        "output_tokens": 1000,
        "embedding_tokens": 100,
    } | more


def test_a_warning_may_not_start_while_a_critical_alert_queued_earlier_waits():
    rows = [
        row("A", 1, 1, "inconclusive", "critical", queued=0, started=1, finished=9),
        row("W", 2, 2, "inconclusive", "warning", queued=2, started=10, finished=19),
        row("B", 3, 3, "inconclusive", "critical", queued=5, started=20, finished=29),
    ]
    assert critical_left_waiting(rows) == [{"warning": "W", "critical": "B"}]
    rows[2] |= {"created_at": T0 + timedelta(seconds=10)}  # queued as the warning started: no fault
    assert critical_left_waiting(rows) == []


def test_the_report_finds_lost_doubled_and_retried_alerts():
    burst = plan({"shop-01": PODS["shop-01"]}, 4, seed=1)
    keys = [p.key for p in burst]
    sent = {key: T0 for key in keys}
    rows = [
        row(keys[0], 1, 1, "inconclusive"),
        # Failed once, then answered on the second try: one answer, not lost.
        row(keys[1], 2, 2, "failed", finished=5, error="ModelError: ThrottlingException"),
        row(keys[1], 2, 3, "inconclusive", queued=5, started=6, finished=12, throttled_requests=2),
        # Two incidents for one alert: investigated twice.
        row(keys[2], 3, 4, "inconclusive"),
        row(keys[2], 4, 5, "inconclusive"),
        # keys[3] never became an incident: lost.
    ]
    alerts, summary = summarize(burst, sent, rows, {}, [{"workers": {"sre-agent": 1}}], Settings())
    assert summary["lost"] == [keys[3]]
    assert summary["investigated_twice"] == [keys[2]]
    assert summary["failed_by_throttling"] == 1 and summary["throttled_requests"] == 2
    assert summary["most_workers"] == 1
    retried = next(a for a in alerts if a["key"] == keys[1])
    assert (retried["attempts"], retried["answers"], retried["lost"]) == (2, 1, False)
    assert retried["seconds_alert_to_outcome"] == 12 and retried["model_requests"] == 8
    targets = summary["targets"]
    assert not targets["no alert lost"] and not targets["no alert investigated twice"]
    assert targets["no change to any deployment (nothing was approved)"]
    assert targets["every alert answered within 2.5 minutes of the first"]
    assert summary["cost_per_alert"] < 0.01


def test_a_changed_deployment_fails_the_report():
    burst = plan({"shop-01": PODS["shop-01"]}, 4, seed=1)
    rows = [row(p.key, n, n, "inconclusive") for n, p in enumerate(burst, 1)]
    _, summary = summarize(burst, {p.key: T0 for p in burst}, rows, {"shop-01": [1, 2]}, [], Settings())
    assert summary["lost"] == [] and summary["investigated_twice"] == []
    assert not summary["targets"]["no change to any deployment (nothing was approved)"]


def test_an_alert_is_unfinished_until_its_incident_has_an_outcome():
    keys = ["A", "B", "C", "D"]
    rows = [
        row("A", 1, 1, "inconclusive"),
        row("B", 2, 2, "failed"),
        row("B", 2, 3, "queued", started=None, finished=None),  # tried again
        row("C", 3, None, None),  # an incident whose investigation isn't saved yet
        # D hasn't reached the agent yet: Alertmanager may hold it back for up to 30 s.
    ]
    assert unfinished(rows, keys) == 3
    assert unfinished(rows[:1], ["A"]) == 0


def test_work_turned_away_by_bedrock_is_neither_an_answer_nor_lost():
    burst = plan({"shop-01": PODS["shop-01"]}, 4, seed=1)
    keys = [p.key for p in burst]
    rows = [
        row(keys[0], 1, 1, "throttled", finished=3, error="ModelBusy: ThrottlingException"),
        row(keys[0], 1, 5, "inconclusive", queued=3, started=25, finished=30),
        *(row(key, n, n, "inconclusive") for n, key in enumerate(keys[1:], 2)),
    ]
    alerts, summary = summarize(burst, {key: T0 for key in keys}, rows, {}, [], Settings())
    first = next(a for a in alerts if a["key"] == keys[0])
    assert (first["attempts"], first["answers"], first["lost"]) == (2, 1, False)
    assert summary["queued_again_after_throttling"] == 1 and summary["failed_by_throttling"] == 0
    assert summary["lost"] == [] and summary["investigated_twice"] == []


def test_the_report_says_what_became_of_each_interrupted_investigation():
    burst = plan({"shop-01": PODS["shop-01"]}, 4, seed=1)
    keys = [p.key for p in burst]
    rows = [
        # Crashed: failed by another worker's clean-up, then answered on the second try.
        row(keys[0], 1, 1, "failed", worker="agent-a", error="The worker stopped before finishing"),
        row(keys[0], 1, 5, "inconclusive", worker="agent-b"),
        # Stopped: its worker finished it before going.
        row(keys[1], 2, 2, "inconclusive", worker="agent-c"),
        row(keys[2], 3, 3, "inconclusive", worker="agent-b"),
        row(keys[3], 4, 4, "inconclusive", worker="agent-b"),
    ]
    disruptions = [
        {"kind": "crash", "seconds": 20, "worker": "agent-a", "investigation": 1},
        {"kind": "stop", "seconds": 40, "worker": "agent-c", "investigation": 2},
    ]
    sent = {key: T0 for key in keys}
    _, summary = summarize(burst, sent, rows, {}, [], Settings(), disruptions, ["crash", "stop"])
    assert [(i["as_expected"], i["retried_as"]) for i in summary["interrupted"]] == [(True, [5]), (True, [])]
    assert summary["workers_seen"] == ["agent-a", "agent-b", "agent-c"]
    assert summary["targets"]["a crashed worker's investigation is failed and tried again"]
    assert summary["targets"]["a stopped worker finishes its investigation first"]
    assert not summary["lost"] and not summary["investigated_twice"]

    # A stopped worker that didn't finish its investigation, and a crash that never happened, both fail.
    rows[2] |= {"status": "failed", "error": "The worker stopped before finishing"}
    _, summary = summarize(burst, sent, rows, {}, [], Settings(), disruptions[1:], ["crash", "stop"])
    assert not summary["targets"]["a crashed worker's investigation is failed and tried again"]
    assert not summary["targets"]["a stopped worker finishes its investigation first"]


def test_a_disruption_picks_the_worker_whose_investigation_started_last():
    rows = [
        row("A", 1, 1, "running", started=1, finished=None, worker="agent-a"),
        row("B", 2, 2, "running", started=4, finished=None, worker="agent-b"),
        row("C", 3, 3, "inconclusive", started=6, worker="agent-c"),
    ]
    assert busy_worker(rows)["worker"] == "agent-b"
    assert busy_worker(rows[2:]) is None


def moment(seconds: float, count: int) -> dict:
    """What the burst notes every few seconds: here, only how many workers are ready."""
    return {"seconds": seconds, "at": T0 + timedelta(seconds=seconds), "workers": {"sre-worker": count}}


def test_the_scaling_is_timed_from_the_first_alert_and_from_the_work_running_out():
    timeline = [moment(0, 1), moment(20, 1), moment(41, 2), moment(55, 4), moment(90, 4), moment(400, 3)]
    timeline += [moment(420, 1), moment(430, 1)]
    last_done = T0 + timedelta(seconds=95)
    found = scaling_times(timeline, T0, last_done)
    assert found == {"seconds_to_second_worker": 41, "seconds_work_done_to_fewest_workers": 325}
    # Never scaled up, and never seen back to one: neither time is known.
    assert scaling_times(timeline[:2], T0, last_done)["seconds_to_second_worker"] is None
    assert scaling_times(timeline[:6], T0, last_done)["seconds_work_done_to_fewest_workers"] is None


def test_with_keda_the_report_checks_the_scaling_targets():
    burst = plan({"shop-01": PODS["shop-01"]}, 4, seed=1)
    rows = [row(p.key, n, n, "inconclusive", finished=30) for n, p in enumerate(burst, 1)]
    sent = {p.key: T0 for p in burst}
    on_time = [moment(0, 1), moment(50, 2), moment(60, 4), moment(500, 1)]
    _, summary = summarize(burst, sent, rows, {}, on_time, Settings(), scaled_by_keda=True)
    assert summary["seconds_to_second_worker"] == 50 and summary["most_workers"] == 4
    assert summary["targets"]["a second worker within 60 s of the first alert"]
    assert summary["targets"]["back to one worker within 10 minutes of the queue emptying"]

    late = [moment(0, 1), moment(75, 2), moment(700, 2), moment(800, 1)]
    _, summary = summarize(burst, sent, rows, {}, late, Settings(), scaled_by_keda=True)
    assert not summary["targets"]["a second worker within 60 s of the first alert"]
    assert not summary["targets"]["back to one worker within 10 minutes of the queue emptying"]

    # Without KEDA, as at steps 1 to 4, there are no scaling targets.
    _, summary = summarize(burst, sent, rows, {}, late, Settings())
    assert "a second worker within 60 s of the first alert" not in summary["targets"]


def test_a_burst_checks_for_changes_to_its_own_copies_and_shop_only():
    from loadtest.run import changed_deployments

    before = {"shop": 7, "shop-01": 1, "shop-07": 1, "shop-08": 1}
    after = {"shop": 8, "shop-01": 2, "shop-07": 1, "shop-08": 3}
    alerted = {f"shop-{n:02d}" for n in range(1, 8)}
    # shop-08 is broken and fixed by a test running alongside, which audits it itself.
    assert changed_deployments(before, after, alerted) == {"shop": [7, 8], "shop-01": [1, 2]}
    assert changed_deployments(before, after, alerted | {"shop-08"})["shop-08"] == [1, 3]


def arrival(planned, incident, seconds_after):
    return {"key": planned.key, "incident": incident, "received_at": T0 + timedelta(seconds=seconds_after)}


def test_grouped_alerts_share_their_incident_and_its_one_investigation():
    burst = plan({"shop-01": PODS["shop-01"], "shop-02": PODS["shop-02"]}, 8, seed=1)
    ones = [p for p in burst if p.copy == "shop-01"]
    twos = [p for p in burst if p.copy == "shop-02"]
    sent = {p.key: T0 for p in burst}
    rows = [
        row("shop/shop-01", 1, 1, "inconclusive", started=2, finished=20),
        row("shop/shop-02", 2, 2, "diagnosed", started=3, finished=25),
    ]
    # Three alerts about shop-01 joined before its investigation ended, and one 40 s after: it was
    # answered as it arrived, by the incident's outcome.
    arrived = [arrival(p, 1, n) for n, p in enumerate(ones[:3])] + [arrival(ones[3], 1, 40)]
    arrived += [arrival(p, 2, n) for n, p in enumerate(twos)]
    alerts, summary = summarize(burst, sent, rows, {}, [], Settings(), arrived=arrived, grouped=True)
    assert (summary["alerts"], summary["incidents"], summary["investigations"]) == (8, 2, 2)
    assert summary["alerts_per_incident"] == 4 and summary["grouped_by_service"]
    assert summary["lost"] == [] and summary["investigated_twice"] == []
    late = next(a for a in alerts if a["key"] == ones[3].key)
    assert (late["incident"], late["investigation"], late["seconds_alert_to_outcome"]) == (1, 1, 40)
    # The burst lasts until that alert's outcome, after every investigation had ended.
    assert summary["seconds_first_alert_to_last_outcome"] == 40
    assert next(a for a in alerts if a["key"] == ones[0].key)["seconds_alert_to_outcome"] == 20
    # Model requests and cost are counted once for each investigation, not once for each alert.
    assert summary["model_requests_per_investigation"]["median"] == 4
    one = 6000 * Settings().input_price + 1000 * Settings().output_price + 100 * Settings().embedding_price
    assert summary["cost"] == round(2 * one / 1_000_000, 4)
    assert summary["targets"]["one incident per service, answered once (2 services)"]


def test_a_service_investigated_twice_fails_the_grouped_target():
    burst = plan({"shop-01": PODS["shop-01"]}, 4, seed=1)
    rows = [
        row("shop/shop-01", 1, 1, "inconclusive"),
        row("shop/shop-01", 1, 2, "inconclusive", queued=10, started=11, finished=19),
    ]
    arrived = [arrival(p, 1, 0) for p in burst]
    _, summary = summarize(
        burst, {p.key: T0 for p in burst}, rows, {}, [], Settings(), arrived=arrived, grouped=True
    )
    assert summary["investigated_twice"] == [p.key for p in burst]
    assert not summary["targets"]["one incident per service, answered once (1 services)"]
    # Without grouping the target isn't set at all.
    _, ungrouped = summarize(burst, {p.key: T0 for p in burst}, rows, {}, [], Settings(), arrived=arrived)
    assert not any(check.startswith("one incident per service") for check in ungrouped["targets"])


def test_a_grouped_alert_is_unfinished_until_it_arrives_and_its_incident_has_an_outcome():
    burst = plan({"shop-01": PODS["shop-01"], "shop-02": PODS["shop-02"]}, 8, seed=1)
    keys = [p.key for p in burst]
    ones = [p for p in burst if p.copy == "shop-01"]
    twos = [p for p in burst if p.copy == "shop-02"]
    rows = [
        row("shop/shop-01", 1, 1, "inconclusive"),
        row("shop/shop-02", 2, 2, "running", finished=None),
    ]
    # One alert about shop-01 hasn't reached the agent yet; shop-02's investigation still runs.
    arrived = [arrival(p, 1, 0) for p in ones[:3]] + [arrival(p, 2, 0) for p in twos]
    assert unfinished(rows, keys, arrived) == 1 + 4
    rows[1] |= {"status": "diagnosed", "finished_at": T0 + timedelta(seconds=9)}
    assert unfinished(rows, keys, arrived + [arrival(ones[3], 1, 30)]) == 0


PARTS = ["decisions", "housekeeping", "verifier"]


def stopped_copy(taken: float | None) -> dict:
    return {
        "kind": "agent",
        "seconds": 20,
        "at": T0 + timedelta(seconds=20),
        "pod": "sre-agent-a",
        "parts": PARTS,
        "taken_over_by": ["sre-agent-b"] if taken is not None else [],
        "seconds_to_take_over": taken,
    }


@pytest.mark.parametrize(("taken", "met"), [(3.2, True), (30, True), (31, False), (None, False)])
def test_a_stopped_copy_of_the_agent_must_be_taken_over_within_30_seconds(taken, met):
    burst = plan({"shop-01": PODS["shop-01"]}, 4, seed=1)
    rows = [row(p.key, n, n, "inconclusive") for n, p in enumerate(burst, 1)]
    sent = {p.key: T0 for p in burst}
    _, summary = summarize(burst, sent, rows, {}, [], Settings(), [stopped_copy(taken)], ["agent"])
    assert summary["targets"]["the other copy of the agent takes over within 30 s"] is met
    # A copy that was never stopped fails the target too.
    _, summary = summarize(burst, sent, rows, {}, [], Settings(), [], ["agent"])
    assert not summary["targets"]["the other copy of the agent takes over within 30 s"]


def stopped_database(**more) -> dict:
    return {
        "kind": "database",
        "seconds": 10,
        "at": T0 + timedelta(seconds=10),
        "down_seconds": 60,
        "running": [1, 2],
        "queued": 1,
        "gone_at": T0 + timedelta(seconds=15),
        "back_at": T0 + timedelta(seconds=80),
    } | more


def test_after_the_database_comes_back_interrupted_work_is_tried_again_and_work_resumes():
    burst = plan({"shop-01": PODS["shop-01"]}, 4, seed=1)
    keys = [p.key for p in burst]
    rows = [
        # Running as the database went: failed by the housekeeping once it was back, then tried again.
        row(keys[0], 1, 1, "failed", started=5, finished=95, error=STOPPED_BEFORE_FINISHING),
        row(keys[0], 1, 5, "inconclusive", queued=95, started=101, finished=120),
        # Running when the stop was asked for, but finished before the database went.
        row(keys[1], 2, 2, "inconclusive", started=6, finished=12),
        row(keys[2], 3, 3, "inconclusive", queued=9, started=103, finished=125),
        row(keys[3], 4, 4, "inconclusive", queued=11, started=104, finished=130),
    ]
    sent = {key: T0 for key in keys}
    _, summary = summarize(burst, sent, rows, {}, [], Settings(), [stopped_database()], ["database"])
    outcome = summary["interrupted"][0]
    assert outcome["interrupted"] == {1: [5]} and outcome["as_expected"]
    assert (outcome["seconds_down"], outcome["seconds_back_to_work_resumed"]) == (65, 21)
    targets = summary["targets"]
    assert targets[
        "work resumes within 3 minutes of the database's return, and interrupted work is tried again"
    ]
    assert not summary["lost"] and not summary["investigated_twice"]
    # A stop of a minute or more can't meet the burst's time targets, so they are left out.
    assert "every alert answered within 2.5 minutes of the first" not in targets
    assert "median alert to outcome under 1 minute" not in targets
    assert summary["time_targets_left_out"]

    def met(rows, **more) -> bool:
        _, summary = summarize(
            burst, sent, rows, {}, [], Settings(), [stopped_database(**more)], ["database"]
        )
        return summary["interrupted"][0]["as_expected"]

    assert not met([r for r in rows if r["investigation"] != 5])  # never tried again
    back = T0 + timedelta(seconds=80)
    late = [
        r | {"started_at": r["started_at"] + timedelta(seconds=200)} if r["started_at"] > back else r
        for r in rows
    ]
    assert not met(late)  # work resumed over 3 minutes after the database came back
    assert not met(rows, back_at=None)  # never came back
    assert not met(rows, error="kubectl failed")


def test_the_active_copy_stopped_is_the_one_holding_the_part(monkeypatch):
    holding = {
        "housekeeping": "sre-agent-a/housekeeping",
        "decisions": "sre-agent-a/decisions",
        "verifier": "sre-agent-b/verifier",
    }
    monkeypatch.setattr(run.active, "holders", lambda connection: holding)
    deleted = []
    monkeypatch.setattr(run, "kubectl", lambda *args: deleted.append(args) or "")
    stopped = stop_active_copy(None)
    assert (stopped["pod"], stopped["parts"]) == ("sre-agent-a", ["decisions", "housekeeping"])
    assert deleted == [("delete", "pod", "sre-agent-a", "-n", "sre", "--wait=false")]
    assert stop_active_copy(None, "verifier")["parts"] == ["verifier"]
    assert stop_active_copy(None, "decisions")["pod"] == "sre-agent-a"
    monkeypatch.setattr(run.active, "holders", lambda connection: {})
    assert stop_active_copy(None) is None


class Connection:
    """Stands in for a connection to the database: each query answers the next of `answers`."""

    def __init__(self, *answers):
        self.answers, self.closed, self.autocommit = list(answers), False, False

    def execute(self, *args):
        answer = self.answers.pop(0)
        return type("Cursor", (), {"fetchone": lambda cursor: answer})()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True


def test_the_takeover_is_timed_once_another_pod_holds_every_part(monkeypatch):
    seen = iter(
        [
            {p: f"sre-agent-a/{p}" for p in PARTS},
            {"housekeeping": "sre-agent-b/housekeeping"},  # one part taken over, two not yet
            {p: f"sre-agent-b/{p}" for p in PARTS},
        ]
    )
    monkeypatch.setattr(run.db, "connect", lambda settings: Connection())
    monkeypatch.setattr(run.active, "holders", lambda connection: next(seen))
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    watcher = Takeover(Settings(), stopped_copy(None) | {"at": run.now()}, seconds=5)
    watcher.run()
    assert watcher.by == ["sre-agent-b"] and 0 <= watcher.outcome()["seconds_to_take_over"] < 5


def test_the_database_counts_as_back_once_it_started_after_the_stop():
    stopped = {"at": T0}
    database_back(Connection((T0 - timedelta(days=1),)), stopped)  # not stopped yet
    assert "back_at" not in stopped
    database_back(Connection((T0 + timedelta(seconds=70),)), stopped)
    assert stopped["back_at"] == T0 + timedelta(seconds=70)
    database_back(Connection(), stopped)  # known already: not asked again
    assert stopped["back_at"] == T0 + timedelta(seconds=70)


def test_the_burst_waits_out_the_database_and_connects_again(monkeypatch):
    working = Connection()
    assert reconnect(Settings(), working) is working

    def away(settings):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(run.db, "connect", away)
    working.closed = True
    assert reconnect(Settings(), working) is None
    monkeypatch.setattr(run.db, "connect", lambda settings: Connection())
    fresh = reconnect(Settings(), None)
    assert not fresh.closed and fresh.autocommit


def test_the_database_is_stopped_then_started_again(monkeypatch):
    calls, pods = [], [["pod/postgres-1"], []]
    monkeypatch.setattr(run, "kubectl", lambda *args: calls.append(args[:2]) or "")
    monkeypatch.setattr(run, "postgres_pods", lambda: pods.pop(0))
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    record = {}
    restart_database(record, 0)
    # Scaled to none, and started again only once its pod is gone: two servers never share the data.
    assert calls == [
        ("scale", "deployment/postgres"),
        ("scale", "deployment/postgres"),
        ("rollout", "status"),
    ]
    assert record["gone_at"] <= record["starting_at"] <= record["ready_at"]

    def fails(*args):
        raise SystemExit("kubectl failed")

    monkeypatch.setattr(run, "kubectl", fails)
    record = {}
    restart_database(record, 0)
    assert record == {"error": "kubectl failed"}


def test_the_database_is_stopped_only_while_an_investigation_runs(monkeypatch):
    started = []
    monkeypatch.setattr(run, "restart_database", lambda record, seconds: started.append(seconds))
    args = type("Args", (), {"database_down_seconds": 60})()
    restarts = []
    assert disrupt_now("database", None, [row("A", 1, 1, "queued")], 5, args, restarts) is None
    done = disrupt_now(
        "database", None, [row("A", 1, 1, "running"), row("B", 2, 2, "queued")], 9, args, restarts
    )
    for restart in restarts:
        restart.join()
    assert (done["seconds"], done["running"], done["queued"], started) == (9, [1], 1, [60])


# Step 11: on EKS, the drills empty a node, reboot RDS, and delete a crashed worker's pod.
NODE = "ip-192-0-2-7.ap-southeast-2.compute.internal"  # an address kept for documentation (RFC 5737)
INSTANCE = "i-0123456789abcdef0"


class Kubectl:
    """Stands in for kubectl on EKS: answers the questions about pods and nodes, and notes each call.
    With `failing`, a call starting with that command fails as kubectl does."""

    def __init__(self, failing: str | None = None, nodes: str = "sre-agent-a a\nsre-agent-b b\n"):
        self.calls, self.failing, self.nodes = [], failing, nodes

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == self.failing:
            raise SystemExit(f"kubectl {' '.join(args[:3])} failed: cannot evict")
        if args[:2] == ("get", "pod"):
            return NODE
        if args[:2] == ("get", "node"):
            return f"aws:///ap-southeast-2a/{INSTANCE}"
        if args[:2] == ("get", "pods"):
            return self.nodes
        if args[:2] == ("get", "deployment/sre-agent"):
            return "2"
        return ""


@pytest.fixture
def eks(monkeypatch):
    monkeypatch.setattr(run, "CONTEXT", "eks-ai-sre")
    monkeypatch.setattr(run, "emptying", [])
    found = Kubectl()
    monkeypatch.setattr(run, "kubectl", found)
    return found


def test_on_eks_the_active_copy_s_node_is_emptied_of_the_agent_s_pods_then_opened_again(monkeypatch, eks):
    monkeypatch.setattr(run.active, "holders", lambda connection: {p: f"sre-agent-a/{p}" for p in PARTS})
    stopped = stop_active_copy(None)
    run.wait_for_nodes()
    commands = [c[0] for c in eks.calls]
    assert commands == ["get", "get", "drain", "uncordon"]  # its pod isn't simply deleted
    drain = eks.calls[2]
    # Only the agent's own pods: Alertmanager and the database tunnel stay where they are.
    assert drain[1] == NODE and "--pod-selector=app in (sre-agent,sre-worker,sre-fixer)" in drain
    assert "--timeout=300s" in drain  # workers get 240 s to finish an investigation
    assert eks.calls[3] == ("uncordon", NODE)
    assert stopped["node"] == INSTANCE and stopped["parts"] == PARTS
    assert stopped["at"] <= stopped["emptied_at"] <= stopped["reopened_at"]
    # The report names the node by its instance: its name holds its address.
    assert NODE not in json.dumps(stopped, default=str)


def test_a_node_that_fails_to_empty_is_still_opened_again_and_the_error_kept(monkeypatch, eks):
    monkeypatch.setattr(run.active, "holders", lambda connection: {"decisions": "sre-agent-a/decisions"})
    eks.failing = "drain"
    stopped = stop_active_copy(None, "decisions")
    run.wait_for_nodes()
    assert eks.calls[-1] == ("uncordon", NODE) and "reopened_at" in stopped
    assert "emptied_at" not in stopped and "cannot evict" in stopped["error"]
    assert NODE not in stopped["error"] and INSTANCE in stopped["error"]


def test_on_eks_the_copies_must_run_on_two_nodes_before_one_is_emptied(monkeypatch, eks):
    monkeypatch.setattr(run.active, "holders", lambda connection: {p: f"sre-agent-a/{p}" for p in PARTS})
    run.check_copies(None)  # one copy on each node
    eks.nodes = "sre-agent-b b\nsre-agent-a b\n"  # as after the node of one was emptied
    with pytest.raises(SystemExit, match="one node.*kubectl delete pod sre-agent-a -n sre"):
        run.check_copies(None)
    monkeypatch.setattr(run, "CONTEXT", "kind-ai-sre")  # one node on the Mac: both copies share it
    run.check_copies(None)


def test_on_eks_a_crash_deletes_the_worker_s_pod_with_no_time_to_finish(eks):
    run.crash("sre-worker-1")
    assert eks.calls == [
        ("delete", "pod", "sre-worker-1", "-n", "sre", "--grace-period=0", "--force", "--wait=false")
    ]


def test_the_database_is_rebooted_on_rds_only_when_the_url_names_an_rds_instance():
    on_rds = "postgresql://sre_agent@ai-sre.example123.ap-southeast-2.rds.amazonaws.com:5432/sre"
    assert run.rds_instance(Settings(database_url=on_rds)) == "ai-sre"
    assert run.rds_instance(Settings()) is None  # the Mac's own database, in the cluster


class Rds:
    """Stands in for RDS: each read of the database's state gives the next of `states`."""

    def __init__(self, *states, refuse: Exception | None = None):
        self.states, self.refuse, self.rebooted = list(states), refuse, []

    def reboot_db_instance(self, DBInstanceIdentifier):
        if self.refuse:
            raise self.refuse
        self.rebooted.append(DBInstanceIdentifier)
        return {"DBInstance": {"DBInstanceStatus": "rebooting"}}

    def describe_db_instances(self, DBInstanceIdentifier):
        return {"DBInstances": [{"DBInstanceStatus": self.states.pop(0)}]}


def test_rds_counts_as_ready_only_once_it_has_shown_the_reboot(monkeypatch):
    # The first read can still show the state before the reboot.
    found = Rds("available", "rebooting", "rebooting", "available")
    monkeypatch.setattr(run, "rds", lambda: found)
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    record = {}
    run.reboot_rds(record, "ai-sre")
    assert found.rebooted == ["ai-sre"] and found.states == []
    assert record["gone_at"] <= record["ready_at"] and "error" not in record

    stuck = Rds(*["rebooting"] * 5)
    monkeypatch.setattr(run, "rds", lambda: stuck)
    monkeypatch.setattr(run, "REBOOT_WITHIN", 0)
    record = {}
    run.reboot_rds(record, "ai-sre")
    assert "ready_at" not in record and "after 0 minutes" in record["error"]


def test_a_refused_reboot_is_noted_without_the_account_number(monkeypatch):
    refused = ClientError(
        {
            "Error": {
                "Code": "AccessDenied",
                "Message": "arn:aws:sts::111122223333:assumed-role/x is not authorized",
            }
        },
        "RebootDBInstance",
    )
    monkeypatch.setattr(run, "rds", lambda: Rds(refuse=refused))
    record = {}
    run.reboot_rds(record, "ai-sre")
    assert "AccessDenied" in record["error"] and "111122223333" not in record["error"]
    assert "ready_at" not in record


def test_on_rds_the_database_drill_reboots_it_rather_than_stopping_a_pod(monkeypatch):
    rebooted, stopped = [], []
    monkeypatch.setattr(run, "reboot_rds", lambda record, instance: rebooted.append(instance))
    monkeypatch.setattr(run, "restart_database", lambda record, seconds: stopped.append(seconds))
    args = type("Args", (), {"database_down_seconds": 60})()
    restarts = []
    done = disrupt_now("database", None, [row("A", 1, 1, "running")], 9, args, restarts, "ai-sre")
    for restart in restarts:
        restart.join()
    assert (rebooted, stopped) == (["ai-sre"], [])
    assert done["rds_instance"] == "ai-sre" and "down_seconds" not in done
    assert "rebooting the database, RDS instance ai-sre" in run.described(done)
