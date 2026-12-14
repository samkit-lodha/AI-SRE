from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from kubernetes import client as k8s

from sre_agent.tools import TOOLS, Sources, ToolError, logs, metrics, workloads
from sre_agent.tools.base import MAX_RESULT_CHARS, Arguments, Tool, redact


def replica_set(revision: int, image: str, created_minute: int, history: str = "") -> k8s.V1ReplicaSet:
    annotations = {workloads.REVISION: str(revision)}
    if history:
        annotations[workloads.REVISION_HISTORY] = history
    container = k8s.V1Container(name="shop", image=image)
    return k8s.V1ReplicaSet(
        metadata=k8s.V1ObjectMeta(
            annotations=annotations,
            creation_timestamp=datetime(2026, 1, 1, 12, created_minute, tzinfo=UTC),
            owner_references=[k8s.V1OwnerReference(api_version="apps/v1", kind="", name="shop", uid="u1")],
        ),
        spec=k8s.V1ReplicaSetSpec(
            selector=k8s.V1LabelSelector(),
            template=k8s.V1PodTemplateSpec(
                metadata=k8s.V1ObjectMeta(), spec=k8s.V1PodSpec(containers=[container])
            ),
        ),
    )


def history_of(*replica_sets: k8s.V1ReplicaSet) -> list[dict]:
    progressing = SimpleNamespace(
        type="Progressing", last_update_time=datetime(2026, 1, 1, 12, 30, tzinfo=UTC)
    )
    deployment = SimpleNamespace(
        metadata=SimpleNamespace(uid="u1"), status=SimpleNamespace(conditions=[progressing])
    )
    apps = SimpleNamespace(
        list_namespaced_deployment=lambda *_, **__: SimpleNamespace(items=[deployment]),
        list_namespaced_replica_set=lambda *_, **__: SimpleNamespace(items=list(replica_sets)),
    )
    sources = Sources("shop", SimpleNamespace(apps=apps, core=None), prometheus=None)
    arguments = workloads.ServiceArguments(service="shop")
    return workloads.get_rollout_history(sources, arguments)["revisions_newest_first"]


def test_rollout_history_includes_reused_revisions():
    # 1.0.0, then 1.1.0, then back to 1.0.0, then a limit-style change to 1.2.0.
    revisions = history_of(
        replica_set(3, "shop:1.0.0", 0, history="1"),
        replica_set(2, "shop:1.1.0", 5),
        replica_set(4, "shop:1.2.0", 20),
    )
    assert [(r["revision"], r["images"]) for r in revisions] == [
        (4, ["shop:1.2.0"]),
        (3, ["shop:1.0.0"]),
        (2, ["shop:1.1.0"]),
        (1, ["shop:1.0.0"]),
    ]
    assert revisions[0]["compared_with"] == 3
    assert revisions[0]["changes"] == [
        {"field": "spec.containers.shop.image", "before": "shop:1.0.0", "after": "shop:1.2.0"}
    ]
    assert [r["rolled_out"] for r in revisions] == [
        "2026-01-01T12:20:00Z",
        None,
        "2026-01-01T12:05:00Z",
        "2026-01-01T12:00:00Z",
    ]


def test_rollback_uses_the_rollout_time_not_the_old_creation_time():
    newest = history_of(
        replica_set(3, "shop:1.0.0", 0, history="1"),
        replica_set(2, "shop:1.1.0", 5),
    )[0]
    assert newest["rolled_out"] == "2026-01-01T12:30:00Z"


def test_secret_environment_values_are_hidden_but_the_change_is_still_visible():
    def settings(password, size):
        env = [{"name": "DB_PASSWORD", "value": password}, {"name": "POOL", "value": size}]
        return workloads.flatten({"env": env})

    assert settings("hunter2", "4") == {
        "env.DB_PASSWORD.name": "DB_PASSWORD",
        "env.DB_PASSWORD.value": "[redacted]",
        "env.POOL.name": "POOL",
        "env.POOL.value": "4",
    }


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Bearer hunter2hunter2",
        "password=hunter2hunter2 user=ann",
        '{"api_key": "hunter2hunter2"}',
        "postgresql://ann:hunter2hunter2@db/shop",
        "AWS_SECRET_ACCESS_KEY=hunter2hunter2",
    ],
)
def test_redact_removes_credentials(text):
    assert "hunter2" not in redact(text)


def test_redact_keeps_ordinary_errors():
    text = "KeyError: 'sticker' at path=/quote query=sku=sticker&quantity=2"
    assert redact(text) == text


LOG = """\
2026-01-01T12:00:00.1Z 2026-01-01 12:00:00,1 INFO shop starting
2026-01-01T12:00:01.1Z 2026-01-01 12:00:01,1 ERROR shop failed id=17
2026-01-01T12:00:01.2Z Traceback (most recent call last):
2026-01-01T12:00:01.3Z KeyError: 'sticker'
2026-01-01T12:00:02.1Z 2026-01-01 12:00:02,1 ERROR shop failed id=99
2026-01-01T12:00:02.2Z Traceback (most recent call last):
2026-01-01T12:00:02.3Z KeyError: 'sticker'
2026-01-01T12:00:03.1Z 2026-01-01 12:00:03,1 INFO shop stopping
2026-01-01T12:00:04.1Z Traceback (most recent call last):
2026-01-01T12:00:04.2Z ValueError: bad
"""


def test_stack_traces_stay_with_their_error_and_repeats_are_grouped():
    entries = logs.split_entries(LOG)
    assert len(entries) == 5
    assert entries[4] == ("2026-01-01T12:00:04Z", "Traceback (most recent call last):\nValueError: bad")

    errors = [(at, "pod-1", entry) for at, entry in entries if logs._ERROR.search(entry.split("\n")[0])]
    first, second = logs.group(errors)
    assert (first["count"], first["first"], first["last"]) == (
        2,
        "2026-01-01T12:00:01Z",
        "2026-01-01T12:00:02Z",
    )
    assert first["latest"].endswith("KeyError: 'sticker'")
    assert second["count"] == 1


def test_long_entries_keep_the_final_error():
    entry = "ERROR start\n" + "frame\n" * 2000 + "KeyError: 'sticker'"
    assert logs.shorten(entry).endswith("KeyError: 'sticker'")
    assert len(logs.shorten(entry)) < 1500


@pytest.mark.parametrize("service", ['shop"} or up{', "shop.*", "SHOP", "", "a" * 64, "shop\n"])
def test_service_names_cannot_carry_query_text(service):
    with pytest.raises(ToolError, match="Invalid arguments"):
        TOOLS["get_metric"].run(None, {"service": service, "metric": "cpu"})


def test_unknown_arguments_are_rejected():
    with pytest.raises(ToolError, match="namespace"):
        TOOLS["get_pods"].run(None, {"service": "shop", "namespace": "traffic"})


def test_queries_are_limited_to_the_namespace():
    for metric in metrics.METRICS:
        query = metrics.build_query(metric, "shop", "shop")
        assert query.count('namespace="shop"') == query.count("{") - query.count("{service")
        assert "{namespace}" not in query and "{service}" not in query


def test_results_have_a_size_limit():
    tool = Tool("big", "", Arguments, lambda *_: {"x": "y" * 50_000})
    assert len(tool.run(None, {})) < MAX_RESULT_CHARS + 100
