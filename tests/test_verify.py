"""Verifying applied fixes, against a fake Prometheus and Kubernetes. The tests of the watch itself use a
real database and are skipped if it isn't reachable."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import kubernetes.client as k8s
import pytest
from psycopg.types.json import Jsonb

from sre_agent import cli, store, verify
from sre_agent.agent import Investigation
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis
from sre_agent.tools import Sources

ERROR_RULE = "error ratio > 0.05"
OOM_RULE = "oom killed and restarted"
RATE = 'sum(rate(http_requests_total{namespace="shop",service="shop"}[1m]))'


class Cluster:
    """What Prometheus and Kubernetes report about shop. Healthy unless a test changes it."""

    def __init__(self):
        self.rules = {"HighErrorRate": [ERROR_RULE], "ContainerOOMKilled": [OOM_RULE]}
        self.results: dict[str, list[dict]] = {}  # by query; empty means the condition doesn't hold
        self.requests_per_second: float | None = 20.0
        self.prometheus_down = False
        self.deployment = k8s.V1Deployment(
            metadata=k8s.V1ObjectMeta(name="shop", generation=3),
            spec=k8s.V1DeploymentSpec(
                replicas=2, selector=k8s.V1LabelSelector(), template=k8s.V1PodTemplateSpec()
            ),
            status=k8s.V1DeploymentStatus(
                observed_generation=3, replicas=2, ready_replicas=2, updated_replicas=2
            ),
        )

    def prometheus(self, request: httpx.Request) -> httpx.Response:
        if self.prometheus_down:
            return httpx.Response(503)
        if request.url.path == "/api/v1/rules":
            rules = [{"name": name, "query": q} for name, queries in self.rules.items() for q in queries]
            return httpx.Response(200, json={"data": {"groups": [{"rules": rules}]}})
        query = request.url.params["query"]
        if query == RATE:
            rate = self.requests_per_second
            result = [] if rate is None else [{"metric": {}, "value": [0, str(rate)]}]
        else:
            result = self.results.get(query, [])
        return httpx.Response(200, json={"data": {"result": result}})

    def sources(self) -> Sources:
        apps = SimpleNamespace(
            list_namespaced_deployment=lambda namespace, field_selector: SimpleNamespace(
                items=[self.deployment] if field_selector == "metadata.name=shop" else []
            )
        )
        prometheus = httpx.Client(
            base_url="http://prometheus", transport=httpx.MockTransport(self.prometheus)
        )
        return Sources("shop", SimpleNamespace(apps=apps, core=None), prometheus)


def series(value: float, **labels) -> dict:
    return {"metric": {"namespace": "shop"} | labels, "value": [0, str(value)]}


@pytest.fixture
def cluster() -> Cluster:
    return Cluster()


def test_a_healthy_service_is_clear(cluster):
    assert verify.look(cluster.sources(), "HighErrorRate", "shop") == verify.Check(
        True,
        [
            "HighErrorRate's condition no longer holds",
            "all 2 pods ready on the latest version",
            "serving 20.0 requests per second",
        ],
    )


@pytest.mark.parametrize(
    ("alert", "result", "clear"),
    [
        ("HighErrorRate", series(0.249, service="shop"), False),
        ("HighErrorRate", series(0.4, service="cart"), True),  # another service's problem
        # Pod alerts name the service in `container`; `service` is the metrics collector.
        (
            "ContainerOOMKilled",
            series(1, pod="shop-5d-x", container="shop", service="kube-state-metrics"),
            False,
        ),
        (
            "ContainerOOMKilled",
            series(1, pod="cart-5d-x", container="cart", service="kube-state-metrics"),
            True,
        ),
    ],
)
def test_the_alerts_own_condition_is_checked_for_this_service_only(cluster, alert, result, clear):
    cluster.results = {ERROR_RULE: [result], OOM_RULE: [result]}
    check = verify.look(cluster.sources(), alert, "shop")
    assert check.clear is clear
    if not clear:
        assert check.seen[0].startswith(f"{alert}'s condition still holds, at ")


def test_every_kind_of_alert_in_the_incident_is_checked(cluster):
    names = ["ContainerOOMKilled", "HighErrorRate"]
    assert verify.look(cluster.sources(), names, "shop").seen[:2] == [
        "ContainerOOMKilled's condition no longer holds",
        "HighErrorRate's condition no longer holds",
    ]
    cluster.results = {OOM_RULE: [series(1, pod="shop-5d-x", container="shop", service="ksm")]}
    check = verify.look(cluster.sources(), names, "shop")
    assert not check.clear
    assert check.seen == ["ContainerOOMKilled's condition still holds, at 1"]


def _rollout_stuck(cluster):
    cluster.deployment.status.ready_replicas = 1


def _old_pods_left(cluster):
    cluster.deployment.status.replicas = 3


def _not_yet_seen(cluster):
    cluster.deployment.metadata.generation = 4


def _no_requests(cluster):
    cluster.requests_per_second = None


def _prometheus_down(cluster):
    cluster.prometheus_down = True


def _no_rule(cluster):
    cluster.rules = {}


@pytest.mark.parametrize(
    ("change", "seen"),
    [
        (_rollout_stuck, "the rollout isn't finished: 1 of 2 pods ready, 2 on the latest version, 2 in all"),
        (_old_pods_left, "the rollout isn't finished: 2 of 2 pods ready, 2 on the latest version, 3 in all"),
        (_not_yet_seen, "the rollout isn't finished"),
        (_no_requests, "no requests were measured in the last minute"),
        (_prometheus_down, "the check couldn't be completed: HTTPStatusError"),
        (_no_rule, "Prometheus has no alert rule named HighErrorRate"),
    ],
)
def test_no_measurement_or_an_unfinished_rollout_is_never_clear(cluster, change, seen):
    """A service that is down sends no error metrics, and old pods can hide a stuck rollout."""
    change(cluster)
    check = verify.look(cluster.sources(), "HighErrorRate", "shop")
    assert not check.clear
    assert any(line.startswith(seen) for line in check.seen)


@pytest.mark.parametrize(
    ("action", "before", "command"),
    [
        ("rollback", {"revision": 94}, "kubectl rollout undo deployment/shop -n shop --to-revision=94"),
        (
            "set_memory_limit",
            {"memory_limit": "96Mi"},
            "kubectl set resources deployment/shop -n shop -c shop --limits=memory=96Mi",
        ),
        ("scale", {"replicas": 2}, "kubectl scale deployment/shop -n shop --replicas=2"),
        ("set_memory_limit", {"memory_limit": None}, None),
    ],
)
def test_the_undo_command_puts_back_what_was_there(action, before, command):
    assert verify.undo_command({"service": "shop", "action": action, "before": before}, "shop") == command


# The watch, against the database.


def applied(connection, name="HighErrorRate", minutes_ago=0, status="applied", by_service=False) -> int:
    """An investigation of the alert `name`, whose rollback from revision 94 the fixer handled minutes_ago.
    By default each kind of alert is an incident of its own, so that shop can have several."""
    labels = {"alertname": name, "namespace": "shop", "service": "shop"}
    alert = Alert(f"fp-{name}", labels, {}, datetime.now(UTC))
    store.receive(connection, alert, by_service)
    job = store.take_job(connection, "m", 20)
    diagnosis = Diagnosis(outcome="diagnosed", root_cause="shop:1.1.0 fails", confidence="high", evidence=[])
    proposal = {
        "action": "rollback",
        "service": "shop",
        "change": "Roll shop back",
        "reason": "r",
        "expected": "e",
    }
    store.finish(
        connection, job.investigation_id, Investigation(diagnosis, [], [], 1, 1, 1, proposal=proposal)
    )
    store.decide(connection, job.investigation_id, approved=True, by="sam")
    connection.execute(
        "INSERT INTO fixes (investigation_id, service, action, status, before, fixer,"
        " started_at, finished_at) VALUES (%s, 'shop', %s, %s, %s, 'fixer',"
        " now() - make_interval(mins => %s), now() - make_interval(mins => %s))",
        (job.investigation_id, "rollback", status, Jsonb({"revision": 94}), minutes_ago, minutes_ago),
    )
    return job.investigation_id


def watched(connection, investigation) -> dict:
    return connection.execute(
        "SELECT w.status, w.clear_since IS NOT NULL AS clearing, jsonb_array_length(w.checks) AS checks,"
        " w.verdict, w.undo, v.status AS investigation"
        " FROM verifications w JOIN investigations v ON v.id = w.investigation_id"
        " WHERE w.investigation_id = %s",
        (investigation,),
    ).fetchone()


def check_now(connection, clear: bool, seen=("seen",)) -> str | None:
    fix = verify.due(connection)
    return verify.record(connection, fix, verify.Check(clear, list(seen)), "shop")


def test_only_fixes_just_applied_are_watched(connection):
    just = applied(connection)
    applied(connection, "HighLatency", minutes_ago=10)
    applied(connection, "PodCrashLooping", status="refused")
    assert verify.start(connection) == 1
    assert verify.due(connection)["investigation_id"] == just


def test_alerts_that_joined_the_incident_after_its_investigation_are_verified_too(connection):
    applied(connection, by_service=True)
    labels = {"alertname": "PodCrashLooping", "namespace": "shop", "pod": "shop-1", "container": "shop"}
    assert store.receive(connection, Alert("fp-crash", labels, {}, datetime.now(UTC))) is False
    verify.start(connection)
    assert verify.due(connection)["alerts"] == ["HighErrorRate", "PodCrashLooping"]


def test_a_fix_is_resolved_once_the_symptom_stays_gone_for_a_minute(connection):
    investigation = applied(connection)
    verify.start(connection)
    assert check_now(connection, clear=True) is None  # gone, but not for long enough
    assert watched(connection, investigation)[:3] == ("watching", True, 1)

    connection.execute(
        "UPDATE verifications SET checked_at = now() - interval '16 seconds',"
        " clear_since = now() - interval '61 seconds'"
    )
    assert check_now(connection, clear=True, seen=["all 2 pods ready"]) == "resolved"
    status, _, checks, verdict, undo, investigation_status = watched(connection, investigation)
    assert (status, checks, undo, investigation_status) == ("resolved", 2, None, "resolved")
    assert verdict.startswith("Resolved: the symptom has been gone since")
    assert verdict.endswith("stayed gone at every check for a minute: all 2 pods ready.")
    assert verify.due(connection) is None  # no more checks


def test_the_symptom_returning_starts_the_minute_again(connection):
    investigation = applied(connection)
    verify.start(connection)
    check_now(connection, clear=True)
    connection.execute("UPDATE verifications SET checked_at = now() - interval '16 seconds'")
    check_now(connection, clear=False)
    assert watched(connection, investigation)[:3] == ("watching", False, 2)


def test_checks_are_15_seconds_apart(connection):
    applied(connection)
    verify.start(connection)
    check_now(connection, clear=False)
    assert verify.due(connection) is None
    connection.execute("UPDATE verifications SET checked_at = now() - interval '16 seconds'")
    assert verify.due(connection) is not None


def test_after_5_minutes_a_person_takes_over_with_an_undo_command(connection, capsys):
    investigation = applied(connection)
    verify.start(connection)
    connection.execute("UPDATE verifications SET deadline = now()")
    assert (
        check_now(connection, clear=False, seen=["HighErrorRate's condition still holds, at 0.249"])
        == "unresolved"
    )
    status, _, _, verdict, undo, investigation_status = watched(connection, investigation)
    assert (status, investigation_status) == ("unresolved", "unresolved")
    assert verdict == (
        "Not resolved 5 minutes after the fix: HighErrorRate's condition still holds, at 0.249."
        " A person should take over. No second fix will be tried."
    )
    assert undo == "kubectl rollout undo deployment/shop -n shop --to-revision=94"

    cli.show_handed_over(connection)
    out = capsys.readouterr().out
    assert (
        f"NEEDS A PERSON. Investigation {investigation}, in cluster ai-sre:"
        " HighErrorRate still fires after a fix." in out
    )
    assert "If you decide to undo it, in cluster ai-sre: kubectl rollout undo" in out
    connection.execute("UPDATE incidents SET resolved_at = now()")  # the alert cleared later
    assert store.handed_over(connection) == []


def test_a_symptom_gone_only_just_before_the_end_is_not_enough(connection):
    investigation = applied(connection)
    verify.start(connection)
    connection.execute("UPDATE verifications SET deadline = now()")
    assert check_now(connection, clear=True) == "unresolved"
    assert "too briefly" in watched(connection, investigation)[3]


def test_verify_once_watches_a_new_fix_and_records_what_it_saw(connection, cluster, capsys):
    investigation = applied(connection)
    asked, dropped = [], []

    def get(name):
        asked.append(name)
        return SimpleNamespace(sources=lambda namespace: cluster.sources())

    connections = SimpleNamespace(get=get, drop=dropped.append)
    assert verify.verify_once(connection, connections, "shop")
    assert not verify.verify_once(connection, connections, "shop")  # the next check isn't due yet
    assert (asked, dropped) == (["ai-sre"], [])  # read in the fix's own cluster, which answered
    [[check]] = connection.execute("SELECT checks FROM verifications").fetchone()
    assert check["clear"] is True and check["seen"][-1] == "serving 20.0 requests per second"

    cli.show_checks(store.load(connection, investigation))
    assert "clear: HighErrorRate's condition no longer holds" in capsys.readouterr().out


def test_the_checks_are_kept_as_json(connection):
    applied(connection)
    verify.start(connection)
    check_now(connection, clear=False, seen=['quote " and \\ survive'])
    [checks] = connection.execute("SELECT checks FROM verifications").fetchone()
    assert json.loads(json.dumps(checks))[0]["seen"] == ['quote " and \\ survive']
