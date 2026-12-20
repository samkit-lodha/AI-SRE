"""`sre export`: one investigation's whole record, as a file others may read. The first tests build records
in a test database the way the agent, a person, the fixer and the verifier do, and are skipped if the
database isn't reachable. The last ones check the files exported for the replay site (docs/release.md)."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

from sre_agent import cli, export, memory, privacy, store, verify
from sre_agent.agent import FIRST_CALLS, Investigation, Recollection, ToolCall, first_calls
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis, Evidence
from tests.test_memory import embedding_of

ROOT = Path(__file__).resolve().parent.parent
REPLAY = ROOT / "replay" / "incidents"
MODEL = "openai.gpt-oss-120b-1:0"
NOW = datetime(2026, 12, 19, 19, 52, 3, tzinfo=UTC)
REGISTRY = "222233334444.dkr.ecr.ap-southeast-2.amazonaws.com/ai-sre/shop:1.1.0"
ROLLBACK = {
    "action": "rollback",
    "service": "shop",
    "revision": 183,
    "before": {"revision": 184, "replicas": 2, "memory_limit": "256Mi"},
    "change": "Roll shop back from revision 184 to revision 183",
    "reason": "Release shop:1.1.0 raises KeyError",
    "expected": "Errors fall back to normal",
}


def investigated(connection, name="HighErrorRate", recalled=(), firsts=None) -> tuple[int, list[ToolCall]]:
    """An investigation of `name` on shop, as the agent saves it: the calls code makes first (or `firsts`,
    as an earlier version made them), one call the model chose, whose answer names the registry with an
    account number, and a rollback proposed."""
    alert = Alert(
        f"fp-{uuid.uuid4().hex[:6]}",
        {"alertname": name, "namespace": "shop", "service": "shop"},
        {"summary": "shop is failing 25% of requests"},
        NOW,
    )
    store.receive(connection, alert, by_service=False)
    job = store.take_job(connection, MODEL, 20, worker="sre-worker-1")
    calls = [
        ToolCall(f"E{n}", tool, {"service": "shop"} | extra, f"result {n}", False, 5)
        for n, (tool, extra) in enumerate(first_calls(alert) if firsts is None else firsts, 1)
    ]
    calls.append(ToolCall(f"E{len(calls) + 1}", "get_pods", {"service": "shop", "x": 1}, REGISTRY, False, 4))
    for call in calls:
        store.save_call(connection, job.investigation_id, call)
    diagnosis = Diagnosis(
        outcome="diagnosed",
        root_cause="Release shop:1.1.0 raises KeyError",
        confidence="high",
        evidence=[Evidence(id="E2", quote="result 2", shows="the release changed")],
    )
    hints = [{"memory": m, "similarity": s, "text": "t"} for m, s in recalled]
    seen = Recollection("HighErrorRate on shop", embedding_of("KeyError"), 9, hints)
    store.finish(
        connection,
        job.investigation_id,
        Investigation(diagnosis, calls, [], 100, 50, 1.0, proposal=ROLLBACK, recollection=seen),
    )
    return job.investigation_id, calls


def approved_and_fixed(connection, investigation: int, by="jdoe7") -> None:
    """Approved by `by` in the cluster, applied by the fixer, verified as resolved, and remembered."""
    store.decide(connection, investigation, approved=True, by=by)
    connection.execute(
        "INSERT INTO decisions (uid, cluster, name, action, investigation_id, made_by, made_at, outcome,"
        " message) VALUES (%s, 'ai-sre', 'approve-x', 'approve', %s, %s, now(), 'recorded', %s)",
        (str(uuid.uuid4()), investigation, by, f"Approved by {by}. The fixer checks it again."),
    )
    connection.execute(
        "INSERT INTO fixes (investigation_id, service, action, status, before, after, fixer, started_at,"
        " finished_at) VALUES (%s, 'shop', 'rollback', 'applied', %s, %s,"
        " 'system:serviceaccount:sre:fixer', now() - interval '4 minutes', now() - interval '4 minutes')",
        (investigation, Jsonb({"revision": 184}), Jsonb({"revision": 185})),
    )
    verify.start(connection)
    verify.record(connection, verify.due(connection), verify.Check(False, ["still holds"]), "shop")
    connection.execute(
        "UPDATE verifications SET checked_at = now() - interval '16 seconds',"
        " clear_since = now() - interval '61 seconds'"
    )
    verify.record(connection, verify.due(connection), verify.Check(True, ["no longer holds"]), "shop")
    memory.remember(connection, investigation, "resolved", "Resolved: gone 48 s after the fix.")
    connection.execute(  # the alert cleared, so the next one opens an incident of its own
        "UPDATE incidents SET resolved_at = now() WHERE id = (SELECT incident_id FROM investigations"
        " WHERE id = %s)",
        (investigation,),
    )


@pytest.fixture
def record(connection, settings) -> dict:
    """Investigation 2's record: shown investigation 1's memory, approved by jdoe7, fixed and verified."""
    past, _ = investigated(connection)
    approved_and_fixed(connection, past)
    [(remembered,)] = connection.execute("SELECT id FROM memories").fetchall()
    investigation, _ = investigated(connection, recalled=[(remembered, 0.868)])
    approved_and_fixed(connection, investigation)
    return export.investigation(connection, investigation, settings)


def test_the_record_follows_the_incident_from_alert_to_memory(record):
    assert (record["format"], record["cluster"], record["namespace"], record["service"]) == (
        1,
        "ai-sre",
        "shop",
        "shop",
    )
    assert record["status"] == "resolved"
    [alert] = record["incident"]["alerts"]
    assert (alert["name"], alert["summary"], alert["read_by_this_investigation"]) == (
        "HighErrorRate",
        "shop is failing 25% of requests",
        True,
    )
    assert record["work"]["model"] == MODEL and record["work"]["worker"] == "sre-worker-1"
    assert record["diagnosis"]["evidence"][0]["id"] == "E2"
    assert record["proposal"]["change"] == "Roll shop back from revision 184 to revision 183"
    assert record["fix"]["status"] == "applied" and record["fix"]["after"] == {"revision": 185}
    assert record["verification"]["status"] == "resolved" and len(record["verification"]["checks"]) == 2
    assert record["remembered"]["outcome"] == "resolved"


def test_each_call_says_whether_code_or_the_model_chose_it(record):
    chosen = [call["chosen_by"] for call in record["calls"]]
    assert chosen == ["code"] * (len(chosen) - 1) + ["model"]
    assert [call["id"] for call in record["calls"]] == [f"E{n}" for n in range(1, len(chosen) + 1)]


@pytest.mark.parametrize(
    "firsts, by_code",
    [
        (None, 11),  # as code makes them now: 7 for every alert, then 4 for high latency
        (FIRST_CALLS, len(FIRST_CALLS)),  # before each kind of alert had first calls of its own
        (first_calls(Alert("x", {"alertname": "HighLatency"}, {}, NOW))[::-1], 11),  # any order
        (FIRST_CALLS[1:], 0),  # not what code makes: the model's, as before code made any
        ((), 0),
    ],
)
def test_calls_are_shown_as_code_s_only_if_they_are_exactly_what_some_version_of_code_made(
    connection, settings, firsts, by_code
):
    investigation, calls = investigated(connection, "HighLatency", firsts=firsts)
    chosen = [
        call["chosen_by"] for call in export.investigation(connection, investigation, settings)["calls"]
    ]
    assert chosen == ["code"] * by_code + ["model"] * (len(calls) - by_code)


def test_an_investigation_from_before_reads_were_recorded_was_given_the_incident_s_alert(
    connection, settings
):
    investigation, calls = investigated(connection)
    connection.execute("UPDATE investigations SET alerts_read = NULL WHERE id = %s", (investigation,))
    record = export.investigation(connection, investigation, settings)
    assert [alert["read_by_this_investigation"] for alert in record["incident"]["alerts"]] == [None]
    assert [call["chosen_by"] for call in record["calls"]] == ["code"] * (len(calls) - 1) + ["model"]


def test_a_past_incident_is_shown_as_the_agent_saw_it(record, connection):
    [shown] = record["recalled"]
    row = connection.execute("SELECT * FROM memories WHERE id = %s", (shown["memory"],)).fetchone()
    assert shown["similarity"] == 0.868
    assert shown["hint"].startswith("similarity 0.87, an incident on 19 Dec 2026 19:52 UTC:")
    assert "Outcome: Resolved: the symptom was gone 2 min" in shown["hint"]  # 4 min after the fix, less 61 s
    assert row is not None


def test_people_are_named_only_as_a_person_and_the_account_never(record):
    assert (record["decision"]["by"], record["decision"]["by_what"]) == ("a person", "a person")
    assert record["decision"]["answer"] == "Approved by a person. The fixer checks it again."
    text = json.dumps(record)
    assert "jdoe7" not in text
    assert "222233334444" not in text and "<account>.dkr.ecr" in text


def test_times_are_iso_8601(record):
    assert datetime.fromisoformat(record["work"]["started_at"]).tzinfo is not None
    assert "T" in record["work"]["started_at"] and "T" in record["fix"]["finished_at"]


def test_an_investigation_with_no_fix_has_no_decision_fix_or_check(connection, settings):
    investigation, _ = investigated(connection)
    record = export.investigation(connection, investigation, settings)
    assert record["proposal"]["change"] and record["decision"] is None
    assert record["fix"] is None and record["verification"] is None and record["remembered"] is None


def test_an_alert_that_joined_after_the_work_began_is_shown_as_not_read(connection, settings):
    investigation, _ = investigated(connection)
    later = Alert("fp-later", {"alertname": "HighErrorRate", "namespace": "shop", "service": "shop"}, {}, NOW)
    store.receive(connection, later, by_service=False)
    record = export.investigation(connection, investigation, settings)
    assert [alert["read_by_this_investigation"] for alert in record["incident"]["alerts"]] == [True, False]


def test_an_unknown_investigation_has_no_record(connection, settings):
    assert export.investigation(connection, 999999, settings) is None


def test_a_record_is_written_the_same_way_each_time(record, tmp_path):
    first = export.write(record, tmp_path).read_bytes()
    path = export.write(record, tmp_path)
    assert path == tmp_path / f"{record['investigation']}.json" and path.read_bytes() == first


def test_sre_export_writes_each_file_and_says_what_it_is(connection, settings, tmp_path, capsys):
    investigation, _ = investigated(connection)
    cli.export_records(connection, [investigation], tmp_path, settings)
    assert (tmp_path / f"{investigation}.json").exists()
    out = capsys.readouterr().out
    assert (
        "HighErrorRate on shop, awaiting_approval" in out
        and "index.js: the replay site's copy of the 1 record in" in out
    )
    assert [item["investigation"] for item in export.bundled(tmp_path / "index.js")] == [investigation]
    with pytest.raises(SystemExit, match="There is no investigation 999999"):
        cli.export_records(connection, [investigation, 999999], tmp_path / "none", settings)
    assert not (tmp_path / "none").exists()  # nothing is written if one of them doesn't exist


def test_the_replay_site_s_copy_lists_every_record_in_the_folder_by_number(record, tmp_path):
    for number in (5, 30, 12):
        export.write(record | {"investigation": number}, tmp_path)
    path = export.bundle(tmp_path)
    assert path == tmp_path / "index.js"
    assert [item["investigation"] for item in export.bundled(path)] == [5, 12, 30]
    assert (
        path.read_text().startswith("// Written by `sre export`")
        and "window.REPLAY_INCIDENTS = [" in path.read_text()
    )
    (tmp_path / "other.js").write_text("window.X = [];\n")
    with pytest.raises(ValueError, match="wasn't written by `sre export`"):
        export.bundled(tmp_path / "other.js")


@pytest.mark.parametrize(
    "name, shown, kind",
    [
        ("evals", "evals", "the test suite"),
        ("system:serviceaccount:sre:fixer", "system:serviceaccount:sre:fixer", "a program in the cluster"),
        ("jdoe7", "a person", "a person"),
        ("kubernetes-admin", "a person", "a person"),
        (None, None, None),
    ],
)
def test_who_decided_is_shown_by_name_only_for_programs(name, shown, kind):
    assert (privacy.who(name), privacy.what(name)) == (shown, kind)


# The files exported for the replay site.

EXPORTED = sorted(REPLAY.glob("*.json"))


@pytest.mark.parametrize("path", EXPORTED, ids=lambda p: p.name)
def test_every_exported_incident_is_whole_and_names_no_one(path):
    record = json.loads(path.read_text())
    assert record["format"] == export.FORMAT and path.name == f"{record['investigation']}.json"
    assert record["calls"] and record["diagnosis"] is not None
    calls = {call["id"] for call in record["calls"]}
    chosen = "".join(call["chosen_by"][0] for call in record["calls"])
    assert chosen.startswith("c") and "mc" not in chosen  # code's calls first, then any the model chose
    assert {item["id"] for item in record["diagnosis"]["evidence"]} <= calls  # every quote has its call
    if record["decision"]:
        assert record["decision"]["by"] in {*privacy.PROGRAMS, privacy.PERSON}
    assert privacy.without_account(path.read_text()) == path.read_text()  # no account number left
