"""Two clusters, run by two teams, served by one central agent (docs/scale.md, step 10). Cluster ai-sre,
where the agent runs, is team payments' (SRE_TEAM's default); ai-sre-2 is team search's. Against a real
database, and skipped if it isn't reachable, except where a test says otherwise."""

import shutil
from datetime import UTC, datetime
from pathlib import Path

import certifi
import pytest
import yaml
from fastapi.testclient import TestClient

from sre_agent import clusters, decisions, memory, metrics, server, store
from sre_agent.agent import Investigation
from sre_agent.alerts import parse
from sre_agent.diagnosis import Diagnosis
from tests.fake_cluster import FakeCluster
from tests.test_metrics import numbers, stubbed
from tests.test_queue import payload

B = "ai-sre-2"
B_TOKEN = "b" * 40  # what cluster B's Alertmanager sends; only its SHA-256 is kept
DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "local"
FIX = {
    "action": "scale",
    "service": "shop",
    "replicas": 4,
    "change": "Scale shop from 2 to 4 pods",
    "reason": "two pods are full",
    "expected": "latency under 1 s",
}


@pytest.fixture
def listed(connection, settings):
    """Both clusters listed: this one as the agent lists itself, and B as `sre add-cluster` would."""
    clusters.register_home(connection, settings)
    clusters.add(connection, B, "search", 50, B_TOKEN)
    return connection


def queue(connection, cluster: str, fingerprint: str, minutes: int = 0, **labels) -> None:
    """An alert from `cluster`, each one an incident of its own."""
    alert = parse(payload(fingerprint, minutes=minutes, **labels), cluster)
    assert store.receive(connection, alert, by_service=False)


def waiting(connection, cluster: str, fingerprint: str = "f1") -> int:
    """An investigation of an alert from `cluster`, whose proposed fix, FIX, waits for a decision."""
    queue(connection, cluster, fingerprint, alertname=f"Alert{fingerprint}")
    job = store.take_job(connection, "m", 100)
    assert job.cluster == cluster
    diagnosis = Diagnosis(outcome="diagnosed", root_cause="Traffic tripled", confidence="high", evidence=[])
    store.finish(connection, job.investigation_id, Investigation(diagnosis, [], [], 5, 1, 0.1, proposal=FIX))
    return job.investigation_id


# Listing clusters


def test_a_cluster_is_listed_with_its_team_cap_and_only_its_token_s_hash(listed, settings):
    assert [(c.name, c.team, c.max_per_hour) for c in clusters.registered(listed)] == [
        ("ai-sre", "payments", settings.max_investigations_per_hour),
        (B, "search", 50),
    ]
    [(kept,)] = listed.execute("SELECT token_sha256 FROM clusters WHERE name = %s", (B,)).fetchall()
    assert kept == clusters.token_sha256(B_TOKEN) and B_TOKEN not in kept
    assert clusters.by_token(listed, B_TOKEN) == B
    assert clusters.by_token(listed, "c" * 40) is None
    assert clusters.team_of(listed, B) == "search" and clusters.team_of(listed, "elsewhere") is None


def test_listing_again_changes_the_team_and_token_and_the_home_cap_stays_as_set(listed, settings):
    listed.execute("UPDATE clusters SET max_per_hour = 7 WHERE name = 'ai-sre'")
    clusters.register_home(listed, settings.model_copy(update={"team": "checkout"}))
    clusters.add(listed, B, "search-2", 20, "d" * 40)
    found = {c.name: (c.team, c.max_per_hour) for c in clusters.registered(listed)}
    assert found == {"ai-sre": ("checkout", 7), B: ("search-2", 20)}
    assert clusters.by_token(listed, B_TOKEN) is None and clusters.by_token(listed, "d" * 40) == B


@pytest.mark.parametrize(
    ("name", "token", "refused"),
    [
        (B, "short", "too short"),
        ("../etc", "e" * 40, "isn't a cluster name"),
        ("Ai-Sre-2", "e" * 40, "isn't a cluster name"),
    ],
)
def test_a_cluster_without_a_good_name_or_token_is_not_listed(connection, name, token, refused):
    with pytest.raises(ValueError, match=refused):
        clusters.add(connection, name, "search", 5, token)
    assert clusters.registered(connection) == []


def test_two_clusters_can_t_share_a_token(listed):
    with pytest.raises(Exception, match="token_sha256"):
        clusters.add(listed, "ai-sre-3", "search", 5, B_TOKEN)


def test_this_cluster_is_always_worked_for_even_before_it_is_listed(connection, settings):
    assert clusters.names(connection, settings) == ["ai-sre"]
    clusters.add(connection, B, "search", 5, B_TOKEN)
    assert clusters.names(connection, settings) == ["ai-sre", B]


# Reaching another cluster. No database needed.


def test_another_cluster_is_read_through_its_own_api_with_the_token_mounted_for_it(settings, tmp_path):
    (tmp_path / f"{B}.server").write_text("https://ai-sre-2-control-plane:6443\n")
    (tmp_path / f"{B}.token").write_text("token-of-a-reader\n")
    shutil.copy(certifi.where(), tmp_path / f"{B}.ca.crt")  # any certificate will do here
    here = settings.model_copy(update={"clusters_dir": str(tmp_path)})

    found = clusters.connect(here, B)
    api = found.kube.custom.api_client.configuration
    assert api.host == "https://ai-sre-2-control-plane:6443"
    assert api.api_key == {"authorization": "token-of-a-reader"} and api.ssl_ca_cert.endswith(".ca.crt")
    proxied = "https://ai-sre-2-control-plane:6443/api/v1/namespaces/monitoring/services"
    assert (
        str(found.prometheus.base_url) == f"{proxied}/http:monitoring-kube-prometheus-prometheus:9090/proxy/"
    )
    assert str(found.alertmanager.base_url) == (
        f"{proxied}/http:monitoring-kube-prometheus-alertmanager:9093/proxy/"
    )
    assert found.prometheus.headers["Authorization"] == "Bearer token-of-a-reader"
    assert found.sources("shop").prometheus is found.prometheus


def test_a_cluster_with_no_way_in_is_unreachable_and_tried_again_after_a_drop(settings, tmp_path):
    here = settings.model_copy(update={"clusters_dir": str(tmp_path)})
    connections = clusters.Connections(here)
    with pytest.raises(clusters.Unreachable, match=f"There is no way into cluster {B} from here"):
        connections.get(B)
    with pytest.raises(ValueError, match="isn't a cluster name"):
        clusters.connect(here, "../../etc/passwd")


def test_each_program_reads_another_cluster_with_its_own_account_there():
    """The agent's pods and the workers' pods mount different Secrets, holding different accounts."""
    mounts = {}
    for name in ("agent", "worker"):
        found = yaml.safe_load_all((DEPLOY / "agent" / f"{name}.yaml").read_text())
        [deployment] = [d for d in found if d and d["kind"] == "Deployment"]
        pod = deployment["spec"]["template"]["spec"]
        [volume] = [v for v in pod["volumes"] if v["name"] == "clusters"]
        mounts[name] = volume["secret"]["secretName"]
        [container] = [
            c for c in pod["containers"] if any(m["name"] == "clusters" for m in c["volumeMounts"])
        ]
        [mount] = [m for m in container["volumeMounts"] if m["name"] == "clusters"]
        assert mount["mountPath"] == "/etc/sre/clusters" and mount.get("readOnly") is True
    assert mounts == {"agent": "sre-clusters-investigator", "worker": "sre-clusters-worker"}


def test_in_cluster_b_the_central_accounts_may_read_only_prometheus_and_alertmanager():
    objects = [
        d for d in yaml.safe_load_all((DEPLOY / "second-cluster" / "central-access.yaml").read_text()) if d
    ]
    roles = {o["metadata"]["name"]: o["rules"] for o in objects if o["kind"] == "Role"}
    assert roles == {
        "read-prometheus": [
            {
                "apiGroups": [""],
                "resources": ["services/proxy"],
                "resourceNames": ["http:monitoring-kube-prometheus-prometheus:9090"],
                "verbs": ["get"],
            }
        ],
        "read-alerts": [
            {
                "apiGroups": [""],
                "resources": ["services/proxy"],
                "resourceNames": ["http:monitoring-kube-prometheus-alertmanager:9093"],
                "verbs": ["get"],
            }
        ],
    }
    bound = {(o["roleRef"]["name"], o["subjects"][0]["name"]) for o in objects if o["kind"] == "RoleBinding"}
    assert bound == {
        ("read-prometheus", "investigator"),
        ("read-alerts", "investigator"),
        ("read-prometheus", "worker"),
    }


# Alerts from two clusters


def post(client, token: str, *alerts: dict):
    return client.post("/alerts", json={"alerts": list(alerts)}, headers={"Authorization": f"Bearer {token}"})


def incidents(connection) -> list[tuple[str, str]]:
    return connection.execute("SELECT cluster, labels ->> 'service' FROM incidents ORDER BY id").fetchall()


def test_the_token_says_which_cluster_an_alert_came_from(connection, settings, monkeypatch):
    stubbed(monkeypatch)
    home = settings.webhook_token.get_secret_value()
    with TestClient(server.create_app(settings)) as client:  # lists this cluster as it starts
        clusters.add(connection, B, "search", 50, B_TOKEN)
        assert post(client, B_TOKEN, payload("f1")).json() == {"opened": 1}
        # The same alert from this cluster is another incident, in another cluster.
        assert post(client, home, payload("f1")).json() == {"opened": 1}
        # Labels can't claim another cluster: only the token says.
        assert post(client, home, payload("f2", service="cart", cluster=B)).json() == {"opened": 1}
        for token in ("c" * 40, ""):
            assert post(client, token, payload("f3")).status_code == 401
        assert client.post("/alerts", json={"alerts": [payload("f3")]}).status_code == 401
        # Cleared in B: this cluster's alert with the same fingerprint still fires.
        post(client, B_TOKEN, payload("f1", status="resolved"))
    assert incidents(connection) == [(B, "shop"), ("ai-sre", "shop"), ("ai-sre", "cart")]
    assert connection.execute(
        "SELECT cluster FROM incidents WHERE resolved_at IS NULL ORDER BY id"
    ).fetchall() == [
        ("ai-sre",),
        ("ai-sre",),
    ]
    assert [c.name for c in clusters.registered(connection)] == ["ai-sre", B]


# Taking turns


def taken(connection, overall: int = 100) -> tuple[str, str] | None:
    job = store.take_job(connection, "m", overall)
    return None if job is None else (job.cluster, job.alert.fingerprint)


def test_during_one_team_s_burst_another_team_s_alert_goes_next(listed):
    for n in range(5):
        queue(listed, "ai-sre", f"a{n}", minutes=n, alertname=f"A{n}")
    queue(listed, B, "b0", minutes=10)  # arrives last
    assert [taken(listed) for _ in range(4)] == [
        ("ai-sre", "a0"),
        (B, "b0"),  # payments has one running, search none
        ("ai-sre", "a1"),
        ("ai-sre", "a2"),
    ]


def test_a_critical_alert_goes_first_whichever_team_has_more_running(listed):
    queue(listed, B, "b0", alertname="B0")
    queue(listed, B, "b1", minutes=1, alertname="B1")
    queue(listed, "ai-sre", "a0", minutes=2)
    assert taken(listed) == (B, "b0")
    queue(listed, B, "b2", minutes=3, alertname="B2", severity="critical")
    assert taken(listed) == (B, "b2")  # critical, though search has more running
    assert taken(listed) == ("ai-sre", "a0")


def test_a_cluster_at_its_own_cap_waits_while_others_go_on(listed):
    clusters.add(listed, B, "search", 1, B_TOKEN)
    queue(listed, B, "b0", alertname="B0")
    queue(listed, B, "b1", minutes=1, alertname="B1")
    queue(listed, "ai-sre", "a0", minutes=2)
    assert [taken(listed) for _ in range(3)] == [(B, "b0"), ("ai-sre", "a0"), None]
    assert [s for (s,) in listed.execute("SELECT status FROM investigations ORDER BY id")] == [
        "running",
        "queued",  # B's second waits for the hour to pass
        "running",
    ]


def test_the_overall_cap_holds_for_every_cluster(listed):
    queue(listed, "ai-sre", "a0")
    queue(listed, B, "b0", minutes=1)
    assert taken(listed, overall=1) == ("ai-sre", "a0")
    assert taken(listed, overall=1) is None


def test_a_job_carries_its_team(listed):
    queue(listed, B, "b0")
    queue(listed, "elsewhere", "e0", minutes=1)  # not listed: a team of its own
    assert [(j.cluster, j.team) for j in (store.take_job(listed, "m", 100) for _ in range(2))] == [
        (B, "search"),
        ("elsewhere", "elsewhere"),
    ]


# Each team's own memory


def remembered(connection, cluster: str, fingerprint: str) -> int:
    queue(connection, cluster, fingerprint, alertname=f"M{fingerprint}")
    job = store.take_job(connection, "m", 100)
    embedding = memory.vector([1.0] + [0.0] * 1023)
    return connection.execute(
        "INSERT INTO memories (investigation_id, cluster, alert, service, symptom, root_cause, fix, outcome,"
        " detail, embedding, happened_at) VALUES (%s, %s, 'HighErrorRate', 'shop', 's', 'c', 'f', 'resolved',"
        " 'd', %s::vector, now()) RETURNING id",
        (job.investigation_id, cluster, embedding),
    ).fetchone()[0]


def test_a_memory_is_shown_only_for_its_own_team_s_alerts(listed):
    payments = remembered(listed, "ai-sre", "m1")
    search = remembered(listed, B, "m2")
    clusters.add(listed, "ai-sre-3", "search", 50, "f" * 40)  # search's second cluster
    also_search = remembered(listed, "ai-sre-3", "m3")
    like = [1.0] + [0.0] * 1023

    def recalled(team: str) -> set[int]:
        return {found["id"] for found in memory.recall(listed, like, team)}

    assert recalled("payments") == {payments}
    assert recalled("search") == {search, also_search}
    assert recalled("elsewhere") == set()


def test_forgetting_in_one_team_leaves_the_other_s_memories(listed):
    payments = remembered(listed, "ai-sre", "m1")
    search = remembered(listed, B, "m2")
    assert memory.forget(listed, "kim", payments, "search") == 0  # not search's to forget
    assert memory.forget(listed, "kim", None, "search") == 1
    assert {found["id"] for found in memory.recall(listed, [1.0] + [0.0] * 1023, "payments")} == {payments}
    assert listed.execute("SELECT forgotten_by FROM memories WHERE id = %s", (search,)).fetchone() == ("kim",)


# Decisions in each cluster


def answer(cluster: FakeCluster, name: str) -> tuple[str, str]:
    status = cluster.objects["decisions"][name]["status"]
    return status["outcome"], status["message"]


def test_a_fix_can_be_approved_only_in_its_own_cluster(listed):
    in_b = waiting(listed, B)
    a, b = FakeCluster(user=None), FakeCluster(user=None, name=B)
    shown = decisions.fingerprint(FIX)

    elsewhere = decisions.make(a, "approve", "amy", in_b, proposal=shown)  # amy may decide only in A
    decisions.handle_decisions(listed, a, "ai-sre")
    assert answer(a, elsewhere) == (
        "refused",
        f"Investigation {in_b} is about cluster {B}, not ai-sre. Only someone allowed to decide in {B} can"
        " decide on it, there.",
    )
    assert listed.execute(
        "SELECT decision FROM approvals WHERE investigation_id = %s", (in_b,)
    ).fetchone() == (None,)

    there = decisions.make(b, "approve", "sam", in_b, proposal=shown)
    decisions.handle_decisions(listed, b, B)
    assert answer(b, there)[0] == "recorded"
    uid = b.objects["decisions"][there]["metadata"]["uid"]
    assert listed.execute("SELECT cluster FROM decisions WHERE uid = %s", (uid,)).fetchone() == (B,)


def test_proposals_are_posted_only_in_their_own_cluster(listed):
    in_a, in_b = waiting(listed, "ai-sre"), waiting(listed, B, "f2")
    a, b = FakeCluster(user=None), FakeCluster(user=None, name=B)
    decisions.post_proposals(listed, a, "ai-sre")
    decisions.post_proposals(listed, b, B)
    assert list(a.objects["proposals"]) == [f"investigation-{in_a}"]
    assert list(b.objects["proposals"]) == [f"investigation-{in_b}"]
    assert b.objects["proposals"][f"investigation-{in_b}"]["spec"]["cluster"] == B


def test_a_pause_holds_only_in_the_cluster_it_was_made_in(listed):
    in_b = waiting(listed, B)
    a, b = FakeCluster(user=None), FakeCluster(user=None, name=B)
    pausing = decisions.make(a, "pause", "kim", reason="payments' deploy freeze")
    decisions.handle_decisions(listed, a, "ai-sre")
    assert answer(a, pausing)[1].startswith("All fixes in ai-sre are paused by kim")
    assert store.current_pause(listed, B) is None

    decisions.post_proposals(listed, b, B)
    assert "paused" not in b.objects["proposals"][f"investigation-{in_b}"]["spec"]
    approving = decisions.make(b, "approve", "sam", in_b, proposal=decisions.fingerprint(FIX))
    decisions.handle_decisions(listed, b, B)
    assert answer(b, approving)[0] == "recorded"


def test_a_fixer_s_record_counts_only_in_its_own_cluster(listed):
    """B's fixer can't fill in the record of a fix approved in A, even with A's investigation's number."""
    in_a = waiting(listed, "ai-sre")
    store.decide(listed, in_a, approved=True, by="sam")
    b = FakeCluster(user=None, name=B)
    spec = {"investigation": in_a, "service": "shop", "action": "scale", "fixer": "b", "state": "applied"}
    b.create_namespaced_custom_object(
        decisions.GROUP,
        decisions.VERSION,
        decisions.NAMESPACE,
        "fixes",
        {
            "metadata": {"name": f"investigation-{in_a}"},
            "spec": spec | {"finishedAt": "2026-01-01T00:00:00Z"},
        },
    )
    assert decisions.read_fixes(listed, b, B) == 0
    assert listed.execute("SELECT count(*) FROM fixes").fetchone() == (0,)


def test_a_fix_approved_in_a_cluster_and_waiting_for_its_fixer_is_measured(listed, settings):
    in_b = waiting(listed, B)
    store.decide(listed, in_b, approved=True, by="sam")
    listed.execute("UPDATE approvals SET decided_at = now() - interval '5 minutes'")
    found = numbers(metrics.render(listed, settings))
    assert found['sre_oldest_approved_fix_seconds{cluster="ai-sre"}'] == 0
    assert 299 <= found[f'sre_oldest_approved_fix_seconds{{cluster="{B}"}}'] <= 310


def test_a_finished_fix_record_can_t_be_changed_in_the_cluster():
    """The Fix type's own rules, which Kubernetes applies to every write, whoever makes it."""
    objects = [d for d in yaml.safe_load_all((DEPLOY / "agent" / "approvals.yaml").read_text()) if d]
    [fix] = [
        o for o in objects if o["kind"] == "CustomResourceDefinition" and o["spec"]["names"]["kind"] == "Fix"
    ]
    schema = fix["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
    rules = {rule["rule"] for rule in schema["x-kubernetes-validations"]}
    assert "oldSelf.state == 'applying' || self == oldSelf" in rules
    assert "self.state == 'applying' || has(self.finishedAt)" in rules
    assert schema["properties"]["state"]["enum"] == ["applying", "applied", "refused", "failed"]


def test_no_proposal_is_left_unhandled_when_the_clusters_are_tidied(listed):
    """Each approved fix ends with the fixer's result, so none is posted for ever."""
    in_b = waiting(listed, B)
    store.decide(listed, in_b, approved=True, by="sam")
    later = datetime.now(UTC)
    listed.execute("UPDATE approvals SET expires_at = %s", (later,))  # its time ran out after approval
    assert [i["id"] for i in store.to_post(listed, B)] == [in_b]  # still posted, for the fixer to refuse
    listed.execute(
        "INSERT INTO fixes (investigation_id, service, action, status, fixer, started_at, finished_at)"
        " VALUES (%s, 'shop', 'scale', 'refused', 'f', now(), now())",
        (in_b,),
    )
    assert store.to_post(listed, B) == []
