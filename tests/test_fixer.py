"""The fixer, against a real database and a fake Kubernetes that records every change sent to it.
Skipped if the database isn't reachable."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import kubernetes.client as k8s
import pytest
from kubernetes.client import ApiException

from sre_agent import cli, decisions, fixer, fixes, store
from sre_agent.agent import Investigation
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis
from sre_agent.tools import Sources
from sre_agent.tools.workloads import REVISION
from tests.fake_cluster import FakeCluster

FIXER = "system:serviceaccount:sre:fixer"
DIAGNOSIS = Diagnosis(
    outcome="diagnosed", root_cause="Release shop:1.1.0 fails", confidence="high", evidence=[]
)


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


@pytest.fixture
def kube() -> FakeApps:
    return FakeApps()


@pytest.fixture
def sources(kube) -> Sources:
    """The Decision objects are kept by a stand-in that takes any name in spec.by, so a test can make a
    decision in anyone's name."""
    return Sources("shop", SimpleNamespace(apps=kube, core=None, custom=FakeCluster(user=None)), None)


def alert(name="HighErrorRate") -> Alert:
    labels = {"alertname": name, "namespace": "shop", "service": "shop"}
    return Alert(f"fp-{name}", labels, {}, datetime(2026, 1, 1, tzinfo=UTC))


def proposed(connection, sources, alert_name="HighErrorRate", **fields) -> int:
    """An investigation whose fix, described by the real code, waits for a decision. Each kind of alert
    is an incident of its own here, so that one service can have several."""
    store.receive(connection, alert(alert_name), by_service=False)
    job = store.take_job(connection, "m", 20)
    form = fixes.Form(reason="r", expected="e", **fields)
    proposal = fixes.describe(form, fixes.read_service(sources, "shop"))
    store.finish(
        connection, job.investigation_id, Investigation(DIAGNOSIS, [], [], 5, 1, 0.1, proposal=proposal)
    )
    return job.investigation_id


def vouch(connection, sources, investigation: int, by: str = "sam") -> str:
    """A Decision in the cluster that approves the fix as it is now in the database, as `sam` would make
    with `sre approve`."""
    [proposal] = connection.execute(
        "SELECT proposal FROM approvals WHERE investigation_id = %s", (investigation,)
    ).fetchone()
    return decisions.make(
        sources.kube.custom, "approve", by, investigation, proposal=decisions.fingerprint(proposal)
    )


def approved(connection, sources, alert_name="HighErrorRate", **fields) -> int:
    """A fix approved by sam, in the database and in the cluster. By default it scales shop from 2 to 4
    pods."""
    fields = fields or {"action": "scale", "replicas": 4}
    investigation = proposed(connection, sources, alert_name, **fields)
    store.decide(connection, investigation, approved=True, by="sam")
    vouch(connection, sources, investigation)
    return investigation


def audit(connection, investigation: int) -> tuple:
    """The fixer's record of one fix: status, reason, before, after and the fixer's identity."""
    return connection.execute(
        "SELECT status, reason, before, after, fixer FROM fixes WHERE investigation_id = %s", (investigation,)
    ).fetchone()


def status_of(connection, investigation: int) -> str:
    [status] = connection.execute(
        "SELECT status FROM investigations WHERE id = %s", (investigation,)
    ).fetchone()
    return status


def test_an_approved_rollback_is_tried_as_a_dry_run_then_made_once(connection, sources, kube):
    investigation = approved(connection, sources, action="rollback", revision=11)

    assert fixer.fix_once(connection, sources, FIXER)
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

    status, reason, before, after, who = audit(connection, investigation)
    assert (status, reason, who) == ("applied", None, FIXER)
    assert before == {"revision": 12, "replicas": 2, "memory_limit": "256Mi"}
    assert after == {"revision": 13, "replicas": 2, "memory_limit": "256Mi"}
    assert status_of(connection, investigation) == "fix_applied"

    assert not fixer.fix_once(connection, sources, FIXER)  # never applied twice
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
def test_memory_and_scale_fixes_change_only_their_one_setting(
    connection, sources, kube, fields, operation, after
):
    investigation = approved(connection, sources, **fields)
    assert fixer.fix_once(connection, sources, FIXER)
    [[_, made]] = kube.changes_made()
    assert made == operation
    assert audit(connection, investigation)[3] == after


def test_fixes_nobody_approved_are_never_taken_and_refused_if_handed_over(connection, sources, kube):
    waiting = proposed(connection, sources, "HighErrorRate", action="scale", replicas=4)
    rejected = proposed(connection, sources, "HighLatency", action="scale", replicas=4)
    store.decide(connection, rejected, approved=False, by="sam", reason="not now")
    expired = proposed(connection, sources, "PodCrashLooping", action="scale", replicas=4)
    connection.execute("UPDATE approvals SET expires_at = now() WHERE investigation_id = %s", (expired,))
    store.close_undecided(connection)

    assert not fixer.fix_once(connection, sources, FIXER)
    assert connection.execute("SELECT count(*) FROM fixes").fetchone()[0] == 0

    # Even if one were handed to it some other way, the fixer checks the decision itself.
    for investigation, reason in (
        (waiting, "Nobody approved it."),
        (rejected, "It was rejected."),
        (expired, "Nobody decided on it in time."),
    ):
        connection.execute(
            "INSERT INTO fixes (investigation_id, fixer) VALUES (%s, %s)", (investigation, FIXER)
        )
        assert fixer.handle(connection, sources, investigation) == ("refused", reason)
    assert kube.patches == []


def _set_proposal(connection, investigation, **values):
    """Change the fix in the database only, after sam approved it."""
    connection.execute(
        "UPDATE approvals SET proposal = proposal || %s::jsonb WHERE investigation_id = %s",
        (json.dumps(values), investigation),
    )


def _proposed_instead(connection, sources, investigation, **values):
    """As if the agent had proposed this fix, and sam had approved it as shown. The fixer's own rules
    still have to catch what's wrong with it."""
    _set_proposal(connection, investigation, **values)
    vouch(connection, sources, investigation)


def _only_in_the_database(connection, sources):
    sources.kube.custom.objects["decisions"].clear()


def _approved_in_the_cluster_by(person, minutes_late=0):
    def setup(connection, sources, kube, investigation):
        _only_in_the_database(connection, sources)
        [deadline] = connection.execute(
            "SELECT expires_at FROM approvals WHERE investigation_id = %s", (investigation,)
        ).fetchone()
        if minutes_late:
            sources.kube.custom.clock = deadline + timedelta(minutes=minutes_late)
        vouch(connection, sources, investigation, by=person)

    return setup


def _decisions_unreadable(connection, sources, kube, investigation):
    def forbidden(*args, **kwargs):
        raise ApiException(403, "Forbidden")

    sources.kube.custom.list_namespaced_custom_object = forbidden


def _changed_shop_minutes_ago(minutes):
    def setup(connection, sources, kube, investigation):
        earlier = approved(connection, sources, "HighLatency")
        connection.execute(
            "INSERT INTO fixes (investigation_id, service, action, status, fixer, started_at, finished_at)"
            " VALUES (%s, 'shop', 'scale', 'applied', %s, now() - make_interval(mins => %s), now())",
            (earlier, FIXER, minutes),
        )

    return setup


REFUSALS = {
    "approved after the deadline": (
        lambda c, s, k, i: c.execute(
            "UPDATE approvals SET expires_at = decided_at - interval '1 minute' WHERE investigation_id = %s",
            (i,),
        ),
        "approved after its 30 minutes to decide had run out",
    ),
    "the 30 minutes ran out": (
        lambda c, s, k, i: c.execute(
            "UPDATE approvals SET decided_at = now() - interval '20 minutes', expires_at = now()"
            " WHERE investigation_id = %s",
            (i,),
        ),
        "30 minutes ran out before it could be applied",
    ),
    "paused": (
        lambda c, s, k, i: store.pause(c, "kim", "deploy freeze"),
        "Fixes are paused by kim",
    ),
    "the alert cleared": (
        lambda c, s, k, i: store.resolve_alert(c, "fp-HighErrorRate"),
        "The alert cleared before the fix could be applied",
    ),
    "approved only in the database": (
        lambda c, s, k, i: _only_in_the_database(c, s),
        "No approval of this exact fix by sam was found in the cluster",
    ),
    "approved in the cluster by someone else": (
        _approved_in_the_cluster_by("eve"),
        "No approval of this exact fix by sam was found in the cluster",
    ),
    "approved in the cluster too late": (
        _approved_in_the_cluster_by("sam", minutes_late=1),
        "No approval of this exact fix by sam was found in the cluster",
    ),
    "changed in the database after it was approved": (
        lambda c, s, k, i: _set_proposal(c, i, replicas=5, change="Scale shop from 2 to 5 pods"),
        "No approval of this exact fix by sam was found in the cluster",
    ),
    "the decisions can't be read": (
        _decisions_unreadable,
        "The decisions in the cluster could not be read: 403 Forbidden",
    ),
    "another service": (
        lambda c, s, k, i: _proposed_instead(c, s, i, service="payments"),
        "is for the service 'payments', but the alert is about 'shop'",
    ),
    "changed 5 minutes ago": (
        _changed_shop_minutes_ago(5),
        "The fixer changed shop 5 min ago",
    ),
    "an action not allowed": (
        lambda c, s, k, i: _proposed_instead(c, s, i, action="delete"),
        "'delete' is not an action the fixer applies",
    ),
    "scaled by someone since": (
        lambda c, s, k, i: setattr(k.deployment.spec, "replicas", 3),
        "shop has changed since the fix was proposed: pods 2 -> 3",
    ),
    "released since": (
        lambda c, s, k, i: k.deployment.metadata.annotations.update({REVISION: "13"}),
        "revision 12 -> 13",
    ),
    "outside the limits": (
        lambda c, s, k, i: _proposed_instead(c, s, i, replicas=10, change="Scale shop from 2 to 10 pods"),
        "Scale to between 2 and 6 pods",
    ),
    "not the change approved": (
        lambda c, s, k, i: _proposed_instead(c, s, i, change="Scale shop from 2 to 3 pods"),
        "the change would be: Scale shop from 2 to 4 pods. That isn't what was approved",
    ),
    "refused in the dry run": (
        lambda c, s, k, i: setattr(
            k,
            "dry_run_error",
            ApiException(422, "Invalid", body=json.dumps({"message": "replicas: Invalid"})),
        ),
        "Kubernetes refused the change in a dry run: replicas: Invalid",
    ),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_the_fixer_refuses_and_changes_nothing(connection, sources, kube, case):
    setup, reason = REFUSALS[case]
    investigation = approved(connection, sources)
    setup(connection, sources, kube, investigation)

    assert fixer.fix_once(connection, sources, FIXER)
    status, found, *_ = audit(connection, investigation)
    assert status == "refused"
    assert reason in found
    assert kube.changes_made() == []
    assert status_of(connection, investigation) == "fix_refused"


def test_a_service_can_be_changed_again_after_10_minutes(connection, sources, kube):
    investigation = approved(connection, sources)
    _changed_shop_minutes_ago(11)(connection, sources, kube, investigation)
    assert fixer.fix_once(connection, sources, FIXER)
    assert audit(connection, investigation)[0] == "applied"


def test_a_pause_that_begins_during_the_checks_stops_the_change(connection, sources, kube):
    investigation = approved(connection, sources)
    kube.during_dry_run = lambda: store.pause(connection, "kim", "stop everything")
    assert fixer.fix_once(connection, sources, FIXER)
    status, reason, *_ = audit(connection, investigation)
    assert (status, reason.startswith("Fixes are paused by kim")) == ("refused", True)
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
def test_a_change_that_fails_is_recorded_for_a_person(connection, sources, kube, error, reason):
    investigation = approved(connection, sources)
    kube.change_error = error
    assert fixer.fix_once(connection, sources, FIXER)
    status, found, *_ = audit(connection, investigation)
    assert status == "failed" and reason in found
    assert status_of(connection, investigation) == "fix_failed"


def test_a_fix_left_half_done_by_a_stopped_fixer_is_marked_failed(connection, sources, kube):
    investigation = approved(connection, sources)
    assert fixer.take(connection, FIXER) == investigation  # and then the fixer stopped
    assert fixer.recover(connection) == 1
    status, reason, *_ = audit(connection, investigation)
    assert (status, "may or may not have been made" in reason) == ("failed", True)
    assert status_of(connection, investigation) == "fix_failed"
    assert not fixer.fix_once(connection, sources, FIXER)  # not taken again


def test_the_agent_failing_to_carry_on_keeps_what_the_fixer_did(connection, sources, kube):
    investigation = approved(connection, sources)
    fixer.fix_once(connection, sources, FIXER)
    store.carried_on(connection, investigation, "LookupError: nothing saved")
    assert status_of(connection, investigation) == "fix_applied"


def test_the_changes_list_shows_who_approved_and_what_happened(connection, sources, kube, capsys):
    approved(connection, sources)
    fixer.fix_once(connection, sources, FIXER)
    refused = approved(connection, sources, "HighLatency", action="scale", replicas=5)
    fixer.fix_once(connection, sources, FIXER)

    cli.show_changes(connection)
    out = capsys.readouterr().out
    assert "APPLIED   Scale shop from 2 to 4 pods" in out
    assert "REFUSED   Scale shop from 4 to 5 pods" in out
    assert "Approved by sam at" in out and FIXER in out
    assert "The fixer changed shop less than a minute ago" in out

    cli.show_investigation(connection, refused, cli.Settings())
    assert "Refused by the fixer, so nothing was changed: " in capsys.readouterr().out


def test_on_aws_the_fixer_leaves_migrations_to_the_setup_job(monkeypatch):
    monkeypatch.setenv("SRE_MIGRATE_ON_START", "false")
    monkeypatch.setattr(fixer.db, "migrate", lambda settings: pytest.fail("the fixer migrated"))
    monkeypatch.setattr(fixer.signal, "signal", lambda *args: None)
    ran = []
    monkeypatch.setattr(fixer, "run", lambda settings, stopping: ran.append(settings.migrate_on_start))
    fixer.main()
    assert ran == [False]
