"""The fixer, against a stand-in for its cluster's objects, a fake Kubernetes that records every change
sent to it, and a stand-in for its cluster's Alertmanager. It has no database: the last tests follow a fix
from the agent's database to the fixer and back, and are skipped if the database isn't reachable."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import kubernetes.client as k8s
import pytest
import yaml
from kubernetes.client import ApiException

from sre_agent import cli, decisions, fixer, fixes, store, verify
from sre_agent.agent import Investigation
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis
from sre_agent.tools import Sources
from sre_agent.tools.workloads import REVISION
from tests.fake_cluster import FakeCluster

FIXER = "system:serviceaccount:sre:fixer"
DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "local"
DIAGNOSIS = Diagnosis(
    outcome="diagnosed", root_cause="Release shop:1.1.0 fails", confidence="high", evidence=[]
)
INVESTIGATION = 7


def template(image="shop:1.0.0", memory="256Mi", hash_label="h") -> k8s.V1PodTemplateSpec:
    container = k8s.V1Container(
        name="shop", image=image, resources=k8s.V1ResourceRequirements(limits={"memory": memory})
    )
    labels = {"app": "shop"} | ({"pod-template-hash": hash_label} if hash_label else {})
    return k8s.V1PodTemplateSpec(
        metadata=k8s.V1ObjectMeta(labels=labels), spec=k8s.V1PodSpec(containers=[container])
    )


def replica_set(revision: int, **settings) -> k8s.V1ReplicaSet:
    owner = k8s.V1OwnerReference(api_version="apps/v1", kind="Deployment", name="shop", uid="u1")
    return k8s.V1ReplicaSet(
        metadata=k8s.V1ObjectMeta(annotations={REVISION: str(revision)}, owner_references=[owner]),
        spec=k8s.V1ReplicaSetSpec(
            selector=k8s.V1LabelSelector(), template=template(hash_label=f"h{revision}", **settings)
        ),
    )


class FakeApps:
    """shop at revision 12 with the bad release shop:1.1.0. Revision 11 is the good one before it."""

    def __init__(self):
        self.deployment = k8s.V1Deployment(
            metadata=k8s.V1ObjectMeta(
                name="shop", uid="u1", resource_version="7", generation=1, annotations={REVISION: "12"}
            ),
            spec=k8s.V1DeploymentSpec(
                replicas=2,
                selector=k8s.V1LabelSelector(),
                template=template(image="shop:1.1.0", hash_label=None),
            ),
            status=k8s.V1DeploymentStatus(observed_generation=1),
        )
        self.replica_sets = [
            replica_set(9, image="shop:1.1.0"),
            replica_set(10, memory="96Mi"),
            replica_set(11),
            replica_set(12, image="shop:1.1.0"),
        ]
        self.patches: list[tuple[list, str | None]] = []  # each change sent, and whether as a dry run
        self.managers: set[str | None] = set()  # the field manager each change was sent under
        self.dry_run_error: Exception | None = None
        self.change_error: Exception | None = None
        self.during_dry_run = lambda: None

    def list_namespaced_deployment(self, namespace, field_selector):
        return SimpleNamespace(items=[self.deployment] if field_selector == "metadata.name=shop" else [])

    def list_namespaced_replica_set(self, namespace):
        return SimpleNamespace(items=self.replica_sets)

    def patch_namespaced_deployment(
        self, name, namespace, body, dry_run=None, field_manager=None, _request_timeout=None
    ):
        self.patches.append((body, dry_run))
        self.managers.add(field_manager)
        if dry_run:
            self.during_dry_run()
            if self.dry_run_error:
                raise self.dry_run_error
            return self.deployment
        if self.change_error:
            raise self.change_error
        spec = self.deployment.spec
        for operation in body[1:]:  # the first only tests the version
            if operation["path"] == "/spec/replicas":
                spec.replicas = operation["value"]
            elif operation["path"].endswith("/limits/memory"):
                spec.template.spec.containers[0].resources.limits["memory"] = operation["value"]
            elif operation["path"] == "/spec/template":  # a rollback gets the next revision number
                image = operation["value"]["spec"]["containers"][0]["image"]
                spec.template.spec.containers[0].image = image
                self.deployment.metadata.annotations[REVISION] = "13"
        return self.deployment

    def changes_made(self) -> list[list]:
        return [body for body, dry_run in self.patches if not dry_run]


class FakeAlertmanager:
    """The cluster's own Alertmanager, reporting HighErrorRate on shop until told otherwise."""

    def __init__(self):
        self.firing = [{"alertname": "HighErrorRate", "namespace": "shop", "service": "shop"}]
        self.error: Exception | None = None

    def answer(self, request: httpx.Request) -> httpx.Response:
        if self.error:
            raise self.error
        alerts = [
            {"fingerprint": f"fp{n}", "labels": labels, "annotations": {}, "startsAt": "2026-01-01T00:00:00Z"}
            for n, labels in enumerate(self.firing)
        ]
        return httpx.Response(200, json=alerts)


@pytest.fixture
def kube() -> FakeApps:
    return FakeApps()


@pytest.fixture
def cluster() -> FakeCluster:
    """Takes any name in spec.by, so a test can make a decision in anyone's name."""
    return FakeCluster(user=None)


@pytest.fixture
def alertmanager() -> FakeAlertmanager:
    return FakeAlertmanager()


@pytest.fixture
def world(kube, cluster, alertmanager) -> fixer.World:
    client = httpx.Client(base_url="http://alertmanager", transport=httpx.MockTransport(alertmanager.answer))
    return fixer.World(
        Sources("shop", SimpleNamespace(apps=kube, core=None, custom=cluster), None), client, FIXER
    )


def fix_of(world, **fields) -> dict:
    """A fix as the agent proposes it, described by the real code from shop as it is now. By default it
    scales shop from 2 to 4 pods."""
    form = fixes.Form(reason="r", expected="e", **(fields or {"action": "scale", "replicas": 4}))
    return fixes.describe(form, fixes.read_service(world.sources, "shop"))


def post(
    world, fix: dict, investigation=INVESTIGATION, approved_by="sam", minutes_left=30, paused=None
) -> dict:
    """The Proposal the agent posts in the cluster, made by the real code. Approved by `approved_by`, as
    the agent recorded it, unless None."""
    now = datetime.now(UTC)
    item = {
        "id": investigation,
        "alert": "HighErrorRate",
        "cluster": "ai-sre",
        "labels": {"alertname": "HighErrorRate", "namespace": "shop", "service": "shop"},
        "root_cause": DIAGNOSIS.root_cause,
        "proposal": fix,
        "expires_at": now + timedelta(minutes=minutes_left),
        "decision": "approved" if approved_by else None,
        "decided_by": approved_by,
        "decided_at": now,
    }
    pause = store.Pause("kim", now, "deploy freeze") if paused else None
    body = decisions.proposal_object(item, pause)
    return world.custom.create_namespaced_custom_object(
        decisions.GROUP, decisions.VERSION, "sre", "proposals", body
    )


def vouch(world, fix: dict, by="sam", investigation=INVESTIGATION, outcome="recorded") -> str:
    """A person's Decision approving exactly this fix, and the agent's answer to it."""
    name = decisions.make(world.custom, "approve", by, investigation, proposal=decisions.fingerprint(fix))
    if outcome:
        world.custom.patch_namespaced_custom_object_status(
            decisions.GROUP, decisions.VERSION, "sre", "decisions", name, {"status": {"outcome": outcome}}
        )
    return name


def approved(world, **fields) -> dict:
    """A fix approved by sam: posted with sam's name, and sam's Decision recorded by the agent."""
    fix = fix_of(world, **fields)
    post(world, fix)
    vouch(world, fix)
    return fix


def record(cluster, investigation=INVESTIGATION) -> dict:
    """The fixer's record of one fix."""
    return cluster.objects["fixes"][f"investigation-{investigation}"]["spec"]


def test_an_approved_rollback_is_tried_as_a_dry_run_then_made_once(world, kube, cluster):
    approved(world, action="rollback", revision=11)

    assert fixer.fix_once(world)
    [(dry_run, mode), (change, real)] = kube.patches
    assert (dry_run, mode, real) == (change, "All", None)
    guard, replace = change
    # Kubernetes refuses the change if the deployment is no longer the version that was checked.
    assert guard == {"op": "test", "path": "/metadata/resourceVersion", "value": "7"}
    assert replace["path"] == "/spec/template"
    assert replace["value"]["spec"]["containers"][0]["image"] == "shop:1.0.0"
    assert replace["value"]["metadata"]["labels"] == {"app": "shop"}  # without revision 11's own label
    # Kubernetes keeps this name with what was changed, so the test suite can tell the fixer's changes apart.
    assert kube.managers == {"sre-fixer"}

    done = record(cluster)
    assert (done["state"], done.get("reason"), done["fixer"]) == ("applied", None, FIXER)
    assert (done["service"], done["action"]) == ("shop", "rollback")
    assert json.loads(done["before"]) == {"revision": 12, "replicas": 2, "memory_limit": "256Mi"}
    assert json.loads(done["after"]) == {"revision": 13, "replicas": 2, "memory_limit": "256Mi"}
    assert json.loads(done["patch"]) == change
    assert done["finishedAt"].endswith("Z")

    assert not fixer.fix_once(world)  # never applied twice
    assert len(kube.patches) == 2


@pytest.mark.parametrize(
    ("fields", "operation", "after"),
    [
        (
            {"action": "set_memory_limit", "memory_limit": "384Mi"},
            {
                "op": "add",
                "path": "/spec/template/spec/containers/0/resources/limits/memory",
                "value": "384Mi",
            },
            {"revision": 12, "replicas": 2, "memory_limit": "384Mi"},
        ),
        (
            {"action": "scale", "replicas": 4},
            {"op": "replace", "path": "/spec/replicas", "value": 4},
            {"revision": 12, "replicas": 4, "memory_limit": "256Mi"},
        ),
    ],
)
def test_memory_and_scale_fixes_change_only_their_one_setting(world, kube, cluster, fields, operation, after):
    approved(world, **fields)
    assert fixer.fix_once(world)
    [[_, made]] = kube.changes_made()
    assert made == operation
    assert json.loads(record(cluster)["after"]) == after


def test_fixes_nobody_approved_are_never_taken_and_refused_if_handed_over(world, kube, cluster):
    waiting = post(world, fix_of(world), approved_by=None)
    assert not fixer.fix_once(world)
    assert cluster.objects["fixes"] == {}

    # Even if one were handed to it some other way, the fixer checks the approval itself.
    assert fixer.take(world, waiting)
    assert fixer.handle(world, waiting) == ("refused", "Nobody approved it.")
    assert kube.patches == []


def _move_deadline(minutes):
    """The proposal's 30 minutes end `minutes` from now; sam approved it before they began to run out."""

    def setup(world, kube, cluster, alertmanager, fix):
        spec = cluster.objects["proposals"][f"investigation-{INVESTIGATION}"]["spec"]
        spec["expiresAt"] = (datetime.now(UTC) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for decision in cluster.objects["decisions"].values():
            decision["metadata"]["creationTimestamp"] = "2026-01-01T00:00:00Z"

    return setup


def _approved_in_the_cluster_by(person, minutes_late=0, outcome="recorded"):
    def setup(world, kube, cluster, alertmanager, fix):
        cluster.objects["decisions"].clear()
        if minutes_late:
            deadline = cluster.objects["proposals"][f"investigation-{INVESTIGATION}"]["spec"]["expiresAt"]
            cluster.clock = datetime.fromisoformat(deadline) + timedelta(minutes=minutes_late)
        vouch(world, fix, by=person, outcome=outcome)

    return setup


def _changed_in_the_proposal(**values):
    """The proposal changed after sam approved it, as a compromised agent might."""

    def setup(world, kube, cluster, alertmanager, fix):
        spec = cluster.objects["proposals"][f"investigation-{INVESTIGATION}"]["spec"]
        spec["proposal"] = decisions.canonical(fix | values)

    return setup


def _proposed_instead(**values):
    """As if the agent had proposed this fix, and sam had approved it as shown. The fixer's own rules
    still have to catch what's wrong with it."""

    def setup(world, kube, cluster, alertmanager, fix):
        _changed_in_the_proposal(**values)(world, kube, cluster, alertmanager, fix)
        vouch(world, fix | values)

    return setup


def _decisions_unreadable(world, kube, cluster, alertmanager, fix):
    listing = cluster.list_namespaced_custom_object

    def forbidden(group, version, namespace, plural, label_selector=None):
        if plural == "decisions":
            raise ApiException(403, "Forbidden")
        return listing(group, version, namespace, plural, label_selector)

    cluster.list_namespaced_custom_object = forbidden


def _changed_shop_minutes_ago(minutes, state="applied"):
    """The fixer's own record of an earlier change to shop."""

    def setup(world, kube, cluster, alertmanager, fix):
        cluster.clock = datetime.now(UTC) - timedelta(minutes=minutes)
        cluster.create_namespaced_custom_object(
            decisions.GROUP,
            decisions.VERSION,
            "sre",
            "fixes",
            {
                "metadata": {"name": "investigation-3"},
                "spec": {
                    "investigation": 3,
                    "service": "shop",
                    "action": "scale",
                    "fixer": FIXER,
                    "state": state,
                },
            },
        )
        cluster.clock = None

    return setup


def _alert_cleared(world, kube, cluster, alertmanager, fix):
    alertmanager.firing = [{"alertname": "HighErrorRate", "namespace": "shop", "service": "cart"}]


def _alertmanager_unreachable(world, kube, cluster, alertmanager, fix):
    alertmanager.error = httpx.ConnectError("connection refused")


def _paused(world, kube, cluster, alertmanager, fix):
    spec = cluster.objects["proposals"][f"investigation-{INVESTIGATION}"]["spec"]
    spec["paused"] = "Fixes are paused by kim since 01 Jan 10:00 UTC: deploy freeze."


NOT_FOUND = "No approval of this exact fix by sam, recorded by the agent in time, was found in the cluster"

REFUSALS = {
    "the 30 minutes ran out": (_move_deadline(0), "30 minutes ran out before it could be applied"),
    "paused": (_paused, "Fixes are paused by kim"),
    "the alert cleared": (_alert_cleared, "The alert cleared before the fix could be applied"),
    "Alertmanager out of reach": (_alertmanager_unreachable, "Alertmanager could not be asked"),
    "approved by nobody in the cluster": (_approved_in_the_cluster_by("sam", outcome=None), NOT_FOUND),
    "approved in the cluster by someone else": (_approved_in_the_cluster_by("eve"), NOT_FOUND),
    "approved in the cluster too late": (_approved_in_the_cluster_by("sam", minutes_late=1), NOT_FOUND),
    "an approval the agent refused": (_approved_in_the_cluster_by("sam", outcome="refused"), NOT_FOUND),
    "changed in the proposal after it was approved": (
        _changed_in_the_proposal(replicas=5, change="Scale shop from 2 to 5 pods"),
        NOT_FOUND,
    ),
    "the decisions can't be read": (
        _decisions_unreadable,
        "The decisions in the cluster could not be read: 403 Forbidden",
    ),
    "another service": (
        _proposed_instead(service="payments"),
        "is for the service 'payments', but the alert is about 'shop'",
    ),
    "changed 5 minutes ago": (_changed_shop_minutes_ago(5), "The fixer changed shop 5 min ago"),
    "a change that failed 5 minutes ago": (
        _changed_shop_minutes_ago(5, state="failed"),
        "The fixer changed shop 5 min ago",
    ),
    "an action not allowed": (
        _proposed_instead(action="delete"),
        "'delete' is not an action the fixer applies",
    ),
    "scaled by someone since": (
        lambda w, k, c, a, f: setattr(k.deployment.spec, "replicas", 3),
        "shop has changed since the fix was proposed: pods 2 -> 3",
    ),
    "released since": (
        lambda w, k, c, a, f: k.deployment.metadata.annotations.update({REVISION: "13"}),
        "revision 12 -> 13",
    ),
    "outside the limits": (
        _proposed_instead(replicas=10, change="Scale shop from 2 to 10 pods"),
        "Scale to between 2 and 6 pods",
    ),
    "not the change approved": (
        _proposed_instead(change="Scale shop from 2 to 3 pods"),
        "the change would be: Scale shop from 2 to 4 pods. That isn't what was approved",
    ),
    "refused in the dry run": (
        lambda w, k, c, a, f: setattr(
            k,
            "dry_run_error",
            ApiException(422, "Invalid", body=json.dumps({"message": "replicas: Invalid"})),
        ),
        "Kubernetes refused the change in a dry run: replicas: Invalid",
    ),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_the_fixer_refuses_and_changes_nothing(world, kube, cluster, alertmanager, case):
    setup, reason = REFUSALS[case]
    fix = approved(world)
    setup(world, kube, cluster, alertmanager, fix)

    assert fixer.fix_once(world)
    done = record(cluster)
    assert done["state"] == "refused"
    assert reason in done["reason"]
    assert kube.changes_made() == []


def test_a_service_can_be_changed_again_after_10_minutes(world, kube, cluster, alertmanager):
    fix = approved(world)
    _changed_shop_minutes_ago(11)(world, kube, cluster, alertmanager, fix)
    assert fixer.fix_once(world)
    assert record(cluster)["state"] == "applied"


def test_a_refused_fix_doesnt_count_as_a_change(world, kube, cluster, alertmanager):
    fix = approved(world)
    _changed_shop_minutes_ago(1, state="refused")(world, kube, cluster, alertmanager, fix)
    assert fixer.fix_once(world)
    assert record(cluster)["state"] == "applied"


def applied_earlier(cluster, minutes=20, action="rollback", revision=11, service="shop") -> None:
    """The fixer's record of a fix it applied `minutes` ago, which moved the service away from `revision`."""
    finished = datetime.now(UTC) - timedelta(minutes=minutes)
    cluster.clock = finished
    cluster.create_namespaced_custom_object(
        decisions.GROUP,
        decisions.VERSION,
        "sre",
        "fixes",
        {
            "metadata": {"name": "investigation-3"},
            "spec": {
                "investigation": 3,
                "service": service,
                "action": action,
                "fixer": FIXER,
                "state": "applied",
                "before": json.dumps({"revision": revision, "replicas": 2, "memory_limit": "256Mi"}),
                "finishedAt": finished.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        },
    )
    cluster.clock = None


def test_a_rollback_may_not_undo_a_fix_the_fixer_applied(world, kube, cluster):
    """Investigation 3's fix moved shop away from revision 11. Going back to it would undo that fix, so
    the fixer refuses, even when the agent's own check was somehow passed."""
    applied_earlier(cluster)
    approved(world, action="rollback", revision=11)

    assert fixer.fix_once(world)
    done = record(cluster)
    assert done["state"] == "refused"
    assert "Revision 11 is the version shop ran before investigation 3's approved fix" in done["reason"]
    assert "would undo that fix" in done["reason"]
    assert kube.changes_made() == []


def test_records_the_fixer_couldnt_have_written_are_passed_over():
    good = {"investigation": 3, "service": "shop", "state": "applied", "action": "rollback"}
    records = [
        {"spec": good | {"before": '{"revision": 11}', "finishedAt": "2026-12-19T16:35:21Z"}},
        {"spec": good | {"before": '{"revision": 9}', "finishedAt": "2026-12-19T16:35:21"}},  # no zone
        {"spec": good | {"before": "{", "finishedAt": "2026-12-19T16:35:21Z"}},
        {"spec": good | {"before": '{"revision": 9}'}},
        {
            "spec": good
            | {"before": '{"revision": 9}', "finishedAt": "2026-12-19T16:35:21Z", "state": "failed"}
        },
    ]
    [fix] = fixer.applied(records, "shop")
    assert (fix.investigation, fix.before) == (3, {"revision": 11})
    assert fixer.applied(records, "cart") == []


def _made_again_since(kube):
    kube.deployment.metadata.creation_timestamp = datetime.now(UTC) - timedelta(minutes=10)


EARLIER_FIXES_THAT_DONT_STOP_IT = {
    "a scale, which leaves the revision as it was": (dict(action="scale"), None),
    "a fix to another service": (dict(service="cart"), None),
    "a fix from before shop was deleted and made again": ({}, _made_again_since),
}


@pytest.mark.parametrize("case", EARLIER_FIXES_THAT_DONT_STOP_IT)
def test_other_fixes_dont_stop_a_rollback(world, kube, cluster, case):
    earlier, setup = EARLIER_FIXES_THAT_DONT_STOP_IT[case]
    applied_earlier(cluster, **earlier)
    if setup:
        setup(kube)
    approved(world, action="rollback", revision=11)

    assert fixer.fix_once(world)
    assert record(cluster)["state"] == "applied"


def test_a_pause_that_begins_during_the_checks_stops_the_change(world, kube, cluster, alertmanager):
    fix = approved(world)
    kube.during_dry_run = lambda: _paused(world, kube, cluster, alertmanager, fix)
    assert fixer.fix_once(world)
    done = record(cluster)
    assert (done["state"], done["reason"].startswith("Fixes are paused by kim")) == ("refused", True)
    assert len(kube.patches) == 1 and kube.changes_made() == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            ApiException(422, "Invalid", body=json.dumps({"message": "testing value failed"})),
            "Kubernetes refused the change: testing value failed. Nothing was changed.",
        ),
        (TimeoutError("read timed out"), "may or may not have been made: read timed out"),
    ],
)
def test_a_change_that_fails_is_recorded_for_a_person(world, kube, cluster, error, reason):
    approved(world)
    kube.change_error = error
    assert fixer.fix_once(world)
    done = record(cluster)
    assert done["state"] == "failed" and reason in done["reason"]


def test_a_fix_left_half_done_by_a_stopped_fixer_is_marked_failed(world, kube, cluster):
    approved(world)
    [proposal] = fixer.waiting(cluster)
    assert fixer.take(world, proposal)  # and then the fixer stopped
    assert not fixer.take(world, proposal)  # taken once only
    assert fixer.recover(world) == 1
    done = record(cluster)
    assert (done["state"], done["reason"]) == ("failed", fixer.STOPPED)
    assert not fixer.fix_once(world)  # not taken again
    assert kube.patches == []


def test_a_finished_record_cant_be_changed(world, cluster):
    approved(world)
    assert fixer.fix_once(world)
    with pytest.raises(ApiException) as refused:
        fixer.finish(world, f"investigation-{INVESTIGATION}", "failed", "rewritten afterwards")
    assert refused.value.status == 422
    assert record(cluster)["state"] == "applied"


def test_finished_records_are_deleted_a_day_after_the_agent_read_them_back(world, cluster):
    approved(world)
    assert fixer.fix_once(world)
    later = datetime.now(UTC) + timedelta(days=1, minutes=1)
    assert fixer.tidy(world, later) == 0  # its proposal is still posted, so the agent hasn't read it yet
    cluster.objects["proposals"].clear()
    assert fixer.tidy(world, datetime.now(UTC)) == 0  # read back, but not a day old
    assert fixer.tidy(world, later) == 1
    assert cluster.objects["fixes"] == {}


def test_after_a_failure_the_fixer_starts_again_by_marking_what_it_left_half_done(
    world, cluster, monkeypatch
):
    approved(world)
    calls = []

    def fails_once(world):
        if not calls:
            [proposal] = fixer.waiting(world.custom)
            fixer.take(world, proposal)
            calls.append("taken, then the cluster's API went away")
            raise ApiException(503, "Service Unavailable")
        calls.append("ran again")
        stopping.set()
        return False

    stopping = fixer.threading.Event()
    monkeypatch.setattr(fixer, "fix_once", fails_once)
    monkeypatch.setattr(fixer, "POLL_SECONDS", 0)
    fixer.run(SimpleNamespace(namespace="shop"), stopping, world)
    assert calls == ["taken, then the cluster's API went away", "ran again"]
    assert (record(cluster)["state"], record(cluster)["reason"]) == ("failed", fixer.STOPPED)


def test_the_fixer_has_no_way_into_the_database():
    [deployment] = [d for d in yaml.safe_load_all((DEPLOY / "agent" / "fixer.yaml").read_text()) if d]
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    names = {variable["name"] for variable in container.get("env", [])}
    assert names == {"SRE_ALERTMANAGER_URL"}
    assert "envFrom" not in container and "volumes" not in deployment["spec"]["template"]["spec"]
    assert not hasattr(fixer, "db") and not hasattr(fixer, "psycopg")


# From the agent's database to the fixer and back: the agent posts the fix, records sam's approval, and
# reads the fixer's record into the database, where the verifier takes over.


def alert(name="HighErrorRate", cluster="ai-sre") -> Alert:
    labels = {"alertname": name, "namespace": "shop", "service": "shop"}
    return Alert(f"fp-{name}", labels, {}, datetime(2026, 1, 1, tzinfo=UTC), cluster)


def proposed(connection, world, alert_name="HighErrorRate", cluster="ai-sre", **fields) -> int:
    """An investigation whose fix, described by the real code, waits for a decision. Each kind of alert
    is an incident of its own here, so that one service can have several."""
    store.receive(connection, alert(alert_name, cluster), by_service=False)
    job = store.take_job(connection, "m", 20)
    proposal = fix_of(world, **fields)
    store.finish(
        connection, job.investigation_id, Investigation(DIAGNOSIS, [], [], 5, 1, 0.1, proposal=proposal)
    )
    return job.investigation_id


def through_the_agent(connection, world, investigation: int, by="sam") -> None:
    """Post the fix, approve it as `by` would with `sre approve`, and let the agent record it."""
    decisions.post_proposals(connection, world.custom)
    [shown] = [p for p in decisions.proposals(world.custom) if p["investigation"] == investigation]
    decisions.make(
        world.custom,
        "approve",
        by,
        investigation,
        proposal=decisions.fingerprint(json.loads(shown["proposal"])),
    )
    decisions.handle_decisions(connection, world.custom)
    decisions.post_proposals(connection, world.custom)


def audit(connection, investigation: int) -> tuple:
    """The fixer's record as the agent copied it: status, reason, before, after and the fixer."""
    return connection.execute(
        "SELECT status, reason, before, after, fixer FROM fixes WHERE investigation_id = %s", (investigation,)
    ).fetchone()


def status_of(connection, investigation: int) -> str:
    [status] = connection.execute(
        "SELECT status FROM investigations WHERE id = %s", (investigation,)
    ).fetchone()
    return status


def test_an_approved_fix_goes_from_the_database_to_the_fixer_and_back(connection, world, cluster):
    investigation = proposed(connection, world)
    through_the_agent(connection, world, investigation)
    posted = cluster.objects["proposals"][f"investigation-{investigation}"]["spec"]
    assert (posted["approvedBy"], posted["alertService"], posted["cluster"]) == ("sam", "shop", "ai-sre")
    assert decisions.proposals(cluster) == []  # approved, so no longer waiting for a decision

    assert fixer.fix_once(world)
    assert audit(connection, investigation) is None  # not until the agent reads it back
    assert decisions.read_fixes(connection, cluster) == 1
    status, reason, before, after, who = audit(connection, investigation)
    assert (status, reason, who) == ("applied", None, FIXER)
    assert before == {"revision": 12, "replicas": 2, "memory_limit": "256Mi"}
    assert after == {"revision": 12, "replicas": 4, "memory_limit": "256Mi"}
    assert status_of(connection, investigation) == "fix_applied"
    assert verify.start(connection) == 1  # the verifier takes over

    assert decisions.read_fixes(connection, cluster) == 0  # copied once
    decisions.post_proposals(connection, cluster)
    assert cluster.objects["proposals"] == {}  # handled, so taken down


def test_the_agent_failing_to_carry_on_keeps_what_the_fixer_did(connection, world, cluster):
    investigation = proposed(connection, world)
    through_the_agent(connection, world, investigation)
    fixer.fix_once(world)
    decisions.read_fixes(connection, cluster)
    store.carried_on(connection, investigation, "LookupError: nothing saved")
    assert status_of(connection, investigation) == "fix_applied"


def test_a_record_for_another_cluster_s_investigation_is_ignored(connection, world, cluster, caplog):
    """A fixer can report only on its own cluster's fixes: cluster B's can't fill in cluster A's record."""
    investigation = proposed(connection, world)
    through_the_agent(connection, world, investigation)
    fixer.fix_once(world)
    with caplog.at_level(logging.WARNING, logger="sre_agent.decisions"):
        assert decisions.read_fixes(connection, cluster, "ai-sre-2") == 0
    assert audit(connection, investigation) is None
    assert "no fix approved for it there" in caplog.text


def test_the_changes_list_shows_who_approved_and_what_happened(connection, world, cluster, capsys):
    first = proposed(connection, world)
    through_the_agent(connection, world, first)
    fixer.fix_once(world)
    decisions.read_fixes(connection, cluster)
    refused = proposed(connection, world, "HighLatency", action="scale", replicas=5)
    through_the_agent(connection, world, refused)
    fixer.fix_once(world)
    decisions.read_fixes(connection, cluster)

    cli.show_changes(connection)
    out = capsys.readouterr().out
    assert "APPLIED   Scale shop from 2 to 4 pods" in out
    assert "REFUSED   Scale shop from 4 to 5 pods" in out
    assert "Approved by sam at" in out and FIXER in out
    assert "The fixer changed shop less than a minute ago" in out

    cli.show_investigation(connection, refused, cli.Settings())
    assert "Refused by the fixer, so nothing was changed: " in capsys.readouterr().out


def test_the_agent_knows_every_fix_applied_to_a_service_in_its_cluster(connection, world, kube, cluster):
    """What the agent checks a proposed rollback against: the fixes applied, from the database."""
    failed = proposed(connection, world, "HighMemory")
    through_the_agent(connection, world, failed)
    kube.change_error, cluster.clock = (
        TimeoutError("read timed out"),
        datetime.now(UTC) - timedelta(minutes=20),
    )
    fixer.fix_once(world)  # 20 minutes ago, so it doesn't hold up the rollback
    kube.change_error, cluster.clock = None, None
    decisions.read_fixes(connection, cluster)
    rollback = proposed(connection, world, action="rollback", revision=11)
    through_the_agent(connection, world, rollback)
    fixer.fix_once(world)
    decisions.read_fixes(connection, cluster)
    refused = proposed(connection, world, "HighLatency")  # refused: shop was changed a minute ago
    through_the_agent(connection, world, refused)
    fixer.fix_once(world)
    decisions.read_fixes(connection, cluster)

    assert [audit(connection, i)[0] for i in (failed, rollback, refused)] == ["failed", "applied", "refused"]
    [fix] = store.applied_fixes(connection, "ai-sre", "shop")
    assert (fix.investigation, fix.action, fix.before["revision"]) == (rollback, "rollback", 12)
    assert fix.finished.tzinfo is not None
    shop = fixes.read_service(world.sources, "shop")
    assert list(fixes.moved_away([fix], shop)) == [12]  # the revision with the bad release
    assert store.applied_fixes(connection, "ai-sre-2", "shop") == []
    assert store.applied_fixes(connection, "ai-sre", "cart") == []
