"""Incident memory. Symptoms and hints are tested on their own; remembering and recalling use a real
database, and are skipped if it isn't reachable. A fake embedder stands in for Titan, so that which
incidents count as similar is decided by the test."""

import json
import math
from datetime import UTC, datetime

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from psycopg.types.json import Jsonb

from sre_agent import agent, cli, memory, store, verify
from sre_agent.agent import Investigation, Recollection, ToolCall
from sre_agent.alerts import Alert
from sre_agent.diagnosis import Diagnosis
from sre_agent.model import Embedding, Reply
from sre_agent.tools import TOOLS
from sre_agent.tools.base import Arguments, Tool
from tests.fake_cluster import FakeCluster

STARTED = datetime(2026, 12, 15, 16, 40, tzinfo=UTC)
# The team whose history is searched. The test cluster, ai-sre, isn't listed, so it is a team of its own.
TEAM = "ai-sre"
TRACEBACK = (
    "2026-12-15 16:42:38,666 ERROR shop unhandled error path=/quote"
    " quote_id=3c96a48c970b4e66944d1201970d6bf6\n"
    "Traceback (most recent call last):\n"
    '  File "/app/pricing.py", line 11, in price_for\n'
    "    bulk_discount = BULK_DISCOUNT[sku]\n"
    "KeyError: 'sticker'"
)


def alert(name="HighErrorRate", summary="shop is failing 25% of requests", fingerprint="f1") -> Alert:
    labels = {"alertname": name, "namespace": "shop", "service": "shop"}
    return Alert(fingerprint, labels, {"summary": summary}, STARTED)


def logs(*groups: tuple[int, str], previous=False) -> ToolCall:
    data = {"groups_most_frequent_first": [{"count": count, "latest": latest} for count, latest in groups]}
    arguments = {"service": "shop", "level": "errors"} | ({"previous": True} if previous else {})
    return ToolCall("E7", "get_logs", arguments, json.dumps(data), False, 1)


def pods(*containers: dict) -> ToolCall:
    data = {
        "pods": [{"name": f"shop-6c68898fd5-pod{n}", "containers": [c]} for n, c in enumerate(containers)],
        "events_newest_first": [{"type": "Warning", "reason": "BackOff"}],
    }
    return ToolCall("E3", "get_pods", {"service": "shop"}, json.dumps(data), False, 1)


RUNNING = {"name": "shop", "now": {"state": "running", "since": "2026-12-15T16:40:55Z"}, "last_exit": None}
OOM = {
    "name": "shop",
    "now": {"state": "running", "since": "2026-12-15T16:45:58Z"},
    "last_exit": {"state": "terminated", "reason": "OOMKilled", "exit_code": 137},
}
CRASHING = {
    "name": "shop",
    "now": {"state": "waiting", "reason": "CrashLoopBackOff"},
    "last_exit": {"state": "terminated", "reason": "Error", "exit_code": 1},
}


def test_the_symptom_names_the_alert_the_errors_and_the_pods():
    text = memory.symptom(alert(), [pods(RUNNING, RUNNING), logs((212, TRACEBACK))])
    assert text == (
        "HighErrorRate on shop: shop is failing 25% of requests\n"
        "Errors in the logs: KeyError: 'sticker' (212 times)\n"
        "Containers: 2 running"
    )


def test_exits_and_waiting_containers_are_counted():
    oom = memory.symptom(alert("ContainerOOMKilled", "x"), [pods(OOM, OOM), logs()])
    assert oom.splitlines()[1:] == [
        "Errors in the logs: none",
        "Containers: 2 running",
        "Last exits: 2 OOMKilled (exit code 137)",
    ]
    crash = memory.symptom(alert("PodCrashLooping", "x"), [pods(CRASHING, RUNNING)])
    assert "Containers: 1 waiting (CrashLoopBackOff), 1 running" in crash
    assert "Last exits: 1 Error (exit code 1)" in crash


def test_pod_names_ids_and_times_are_left_out_so_the_same_fault_reads_the_same():
    first = alert("ContainerOOMKilled", "shop-6c68898fd5-cvvs8 was killed for exceeding its memory limit")
    second = alert("ContainerOOMKilled", "shop-85877b57b4-pj75c was killed for exceeding its memory limit")
    line = "2026-12-15T16:42:38Z ERROR payment failed id=3c96a48c970b4e66944d1201970d6bf6"
    other = "2026-12-16 09:01:02,003 ERROR payment failed id=0a1b2c3d4e5f60718293a4b5c6d7e8f9"
    one = memory.symptom(first, [logs((3, line))])
    assert one == memory.symptom(second, [logs((3, other))])
    assert one == (
        "ContainerOOMKilled on shop: a shop pod was killed for exceeding its memory limit\n"
        "Errors in the logs: ERROR payment failed id=<id> (3 times)"
    )


def test_an_error_in_the_current_and_previous_logs_counts_once():
    text = memory.symptom(alert(), [logs((1, TRACEBACK)), logs((1, TRACEBACK), previous=True)])
    assert "KeyError: 'sticker' (1 times)" in text


def test_results_that_cant_be_read_are_left_out():
    failed = ToolCall("E3", "get_pods", {"service": "shop"}, "Kubernetes is down", True, 1)
    cut = ToolCall("E7", "get_logs", {"level": "errors"}, '{"groups_most_frequent_first": [', False, 1)
    other_logs = ToolCall("E9", "get_logs", {"level": "all"}, json.dumps({"groups": []}), False, 1)
    assert memory.symptom(alert(), [failed, cut, other_logs]) == (
        "HighErrorRate on shop: shop is failing 25% of requests"
    )


# The fake embedder gives each of these words its own direction. A text is the sum of its words, so
# texts with the same words are identical and texts with none in common are unrelated.
WORDS = ["KeyError", "OOMKilled", "CrashLoopBackOff", "HighLatency"]


class Embedder:
    model_id = "fake"

    def __init__(self):
        self.texts = []

    def embed(self, text: str) -> Embedding:
        self.texts.append(text)
        hits = [i for i, word in enumerate(WORDS) if word in text] or [len(WORDS)]
        values = [0.0] * 1024
        for i in hits:
            values[i] = 1 / math.sqrt(len(hits))
        return Embedding(values, tokens=len(text.split()))


def embedding_of(text: str) -> list[float]:
    return Embedder().embed(text).vector


def recollection(text: str, hints=()) -> Recollection:
    return Recollection(text, embedding_of(text), 9, list(hints))


DIAGNOSIS = Diagnosis(
    outcome="diagnosed", root_cause="Release shop:1.1.0 raises KeyError", confidence="high", evidence=[]
)
ROLLBACK = {
    "action": "rollback",
    "service": "shop",
    "revision": 93,
    "change": "Roll shop back from revision 94 to revision 93: image shop:1.1.0 -> shop:1.0.0",
    "reason": "r",
    "expected": "e",
    "before": {"revision": 94, "replicas": 2, "memory_limit": "256Mi"},
}


def proposed(connection, symptom: str | None, name="HighErrorRate", fingerprint="f1") -> int:
    """An investigation that described its incident as `symptom` and proposed ROLLBACK."""
    store.receive(connection, alert(name, fingerprint=fingerprint), by_service=False)  # one per kind
    job = store.take_job(connection, "m", 20)
    found = recollection(symptom) if symptom else None
    store.finish(
        connection,
        job.investigation_id,
        Investigation(DIAGNOSIS, [], [], 5, 1, 0.1, proposal=ROLLBACK, recollection=found),
    )
    return job.investigation_id


def verified(connection, investigation_id: int, clear: bool) -> str:
    """Approve, apply and watch the fix until the verifier decides."""
    store.decide(connection, investigation_id, approved=True, by="sam")
    connection.execute(
        "INSERT INTO fixes (investigation_id, service, action, status, before, fixer, finished_at)"
        " VALUES (%s, 'shop', 'rollback', 'applied', %s, 'fixer', now() - interval '90 seconds')",
        (investigation_id, Jsonb(ROLLBACK["before"])),
    )
    verify.start(connection)
    connection.execute(
        "UPDATE verifications SET clear_since = now() - interval '70 seconds',"
        " deadline = now() - interval '1 second' WHERE investigation_id = %s",
        (investigation_id,),
    )
    fix = verify.due(connection)
    return verify.record(connection, fix, verify.Check(clear, ["seen"]), "shop")


def remembered(connection) -> list[tuple]:
    return connection.execute(
        "SELECT investigation_id, outcome, detail, symptom, fix FROM memories ORDER BY id"
    ).fetchall()


SYMPTOM = "HighErrorRate on shop\nErrors in the logs: KeyError: 'sticker' (212 times)"


def test_finishing_keeps_the_symptom_its_embedding_and_what_was_shown(connection):
    store.receive(connection, alert("HighLatency", fingerprint="f2"))
    job = store.take_job(connection, "m", 20)
    shown = recollection("HighLatency", [{"memory": 7, "similarity": 0.912, "text": "long text"}])
    store.finish(
        connection, job.investigation_id, Investigation(DIAGNOSIS, [], [], 5, 1, 0.1, recollection=shown)
    )
    row = connection.execute(
        "SELECT symptom, embedding_tokens, recalled, vector_dims(embedding) FROM investigations"
        " WHERE id = %s",
        (job.investigation_id,),
    ).fetchone()
    assert row == ("HighLatency", 9, [{"memory": 7, "similarity": 0.912}], 1024)


def test_a_verified_fix_is_remembered_and_found_by_a_similar_incident(connection):
    investigation = proposed(connection, SYMPTOM)
    assert remembered(connection) == []  # proposing or approving proves nothing yet
    assert verified(connection, investigation, clear=True) == "resolved"
    [(source, outcome, detail, symptom, fix)] = remembered(connection)
    assert (source, outcome, symptom, fix) == (investigation, "resolved", SYMPTOM, ROLLBACK["change"])
    assert detail == "Resolved: the symptom was gone 20 s after the fix, and stayed gone."

    embedder = Embedder()
    same = memory.Memory(embedder, connection, TEAM)(alert(fingerprint="f9"), [logs((40, TRACEBACK))])
    [shown] = same.hints
    assert shown["similarity"] == pytest.approx(1.0)
    assert shown["text"].splitlines() == [
        "similarity 1.00, an incident on 15 Dec 2026 16:40 UTC:",
        "Symptom then:",
        "HighErrorRate on shop",
        "Errors in the logs: KeyError: 'sticker' (212 times)",
        f"Cause found then: {DIAGNOSIS.root_cause}",
        f"Fix: {ROLLBACK['change']}",
        "Outcome: Resolved: the symptom was gone 20 s after the fix, and stayed gone.",
    ]
    assert same.symptom == embedder.texts[0] and same.tokens > 0

    different = memory.Memory(embedder, connection, TEAM)(alert("ContainerOOMKilled"), [pods(OOM)])
    assert different.hints == []


def test_a_fix_that_didnt_help_is_remembered_as_such(connection):
    investigation = proposed(connection, SYMPTOM)
    assert verified(connection, investigation, clear=False) == "unresolved"
    [(_, outcome, detail, _, _)] = remembered(connection)
    assert outcome == "unresolved"
    assert detail == "Not resolved: 5 minutes after the fix, the symptom was still there."


def test_a_rejected_fix_is_remembered_with_the_reason_but_not_the_name(connection):
    investigation = proposed(connection, SYMPTOM)
    store.decide(connection, investigation, approved=False, by="sam", reason="the release is fine")
    [(_, outcome, detail, _, _)] = remembered(connection)
    assert (outcome, detail) == ("rejected", "Rejected by a person: the release is fine")
    assert "sam" not in detail


@pytest.mark.parametrize("ending", ["expired", "cancelled", "approved but refused"])
def test_outcomes_nobody_judged_are_not_remembered(connection, ending):
    investigation = proposed(connection, SYMPTOM)
    if ending == "approved but refused":
        store.decide(connection, investigation, approved=True, by="sam")
        connection.execute(
            "INSERT INTO fixes (investigation_id, service, action, status, reason, fixer, finished_at)"
            " VALUES (%s, 'shop', 'rollback', 'refused', 'stale', 'fixer', now())",
            (investigation,),
        )
        verify.start(connection)
    else:
        moment = "expires_at = now()" if ending == "expired" else "expires_at = now() + interval '1 hour'"
        connection.execute(f"UPDATE approvals SET {moment} WHERE investigation_id = %s", (investigation,))
        if ending == "cancelled":
            store.resolve_alert(connection, "f1")
        store.close_undecided(connection)
    assert remembered(connection) == []


def test_an_incident_whose_symptom_wasnt_saved_cant_be_remembered(connection):
    investigation = proposed(connection, None)  # memory couldn't be reached during the investigation
    store.decide(connection, investigation, approved=False, by="sam", reason="no")
    assert remembered(connection) == []


def test_at_most_three_are_shown_most_similar_first_and_never_forgotten_ones(connection):
    def rejected(symptom: str, name: str, fingerprint: str) -> int:
        investigation = proposed(connection, symptom, name, fingerprint)
        store.decide(connection, investigation, approved=False, by="sam", reason="")
        store.resolve_alert(connection, fingerprint)  # so that the next alert opens a new incident
        return investigation

    exact = [rejected(SYMPTOM, "HighErrorRate", f"a{n}") for n in range(3)]
    close = rejected(SYMPTOM + "\nHighLatency", "HighLatency", "b")
    ids = dict(connection.execute("SELECT investigation_id, id FROM memories").fetchall())

    def shown() -> list[int]:
        found = memory.Memory(Embedder(), connection, TEAM)(alert(fingerprint="new"), [logs((1, TRACEBACK))])
        return [hint["memory"] for hint in found.hints]

    newest_first = [ids[i] for i in reversed(exact)]
    assert shown() == newest_first  # all equally similar, so the newest ones
    assert memory.forget(connection, "sam", ids[exact[2]], TEAM) == 1
    assert shown() == [*newest_first[1:], ids[close]]  # similarity 0.71, just above the threshold
    assert memory.forget(connection, "sam", None, TEAM) == 3
    assert shown() == []
    assert connection.execute("SELECT count(*) FROM memories").fetchone()[0] == 4  # kept for the record


class Recording:
    """Answers with `answer`, and keeps what it was shown."""

    model_id = "recording"

    def __init__(self, *answers: dict):
        self.answers = list(answers)
        self.seen = []
        self.systems = []

    def reply(self, system, messages, tools, must_use=None):
        self.seen.append(messages[0]["content"][0]["text"])
        self.systems.append(system)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        content = [{"toolUse": {"toolUseId": "t", "name": agent.SUBMIT, "input": answer}}]
        return Reply({"role": "assistant", "content": content}, "tool_use", 10, 1)


@pytest.fixture
def fake_tools(monkeypatch):
    class Anything(Arguments, extra="allow"):
        pass

    for name in TOOLS:
        monkeypatch.setitem(TOOLS, name, Tool(name, "", Anything, lambda *_: {"log": "KeyError: 'sticker'"}))


def evidence(id: str, quote: str) -> dict:
    return {"id": id, "quote": quote, "shows": "x"}


def diagnosis(*items: dict) -> dict:
    return {"outcome": "diagnosed", "root_cause": "x", "confidence": "high", "evidence": list(items)}


HINT = {"memory": 4, "similarity": 0.93, "text": "similarity 0.93, an incident:\nCause found then: traffic"}


def test_hints_come_after_the_evidence_and_cant_be_quoted(fake_tools):
    quoting_memory = diagnosis(evidence("E1", "KeyError: 'sticker'"), evidence("M1", "traffic"))
    model = Recording(quoting_memory, diagnosis(evidence("E1", "KeyError"), evidence("E2", "KeyError")))
    shown = []

    def recall(alert, calls):
        shown.append([call.id for call in calls])
        return recollection("KeyError", [HINT])

    result = agent.Agent(model, None, 12, 60, recall=recall).investigate(alert())
    first = model.seen[0]
    assert (
        first.index("E7, result of get_logs") < first.index(agent.HINTS) < first.index("M1, similarity 0.93")
    )
    assert shown == [[f"E{n}" for n in range(1, len(agent.FIRST_CALLS) + 1)]]  # after the first checks
    assert "hints of where to look, not evidence" in model.systems[0]
    assert "M1 is not a tool result." in result.problems[0]  # the first answer was refused
    assert result.diagnosis.outcome == "diagnosed"
    assert result.recollection.hints == [HINT]


def test_without_similar_incidents_there_is_no_hint_section(fake_tools):
    model = Recording(diagnosis(evidence("E1", "KeyError"), evidence("E2", "KeyError")))
    result = agent.Agent(model, None, 12, 60, recall=lambda a, c: recollection("x")).investigate(alert())
    assert agent.HINTS not in model.seen[0]
    assert result.recollection.symptom == "x"


def test_an_investigation_goes_on_without_memory_if_it_cant_be_reached(fake_tools):
    def broken(alert, calls):
        raise ConnectionError("Bedrock is down")

    model = Recording(diagnosis(evidence("E1", "KeyError"), evidence("E2", "KeyError")))
    result = agent.Agent(model, None, 12, 60, recall=broken).investigate(alert())
    assert result.diagnosis.outcome == "diagnosed"
    assert result.recollection is None
    assert result.problems == ["Past incidents were not consulted: ConnectionError: Bedrock is down"]


def test_what_was_recalled_survives_a_pause(fake_tools):
    saver = InMemorySaver(serde=agent.SERIALIZER)
    model = Recording(diagnosis(evidence("E1", "KeyError"), evidence("E2", "KeyError")))

    def propose(alert, found):
        return agent.Proposal({"action": "scale"})

    paused = agent.Agent(
        model,
        None,
        12,
        60,
        propose=propose,
        checkpointer=saver,
        recall=lambda a, c: recollection("x", [HINT]),
    )
    assert paused.investigate(alert(), "t1").waiting
    resumed = paused.resume("t1", {"decision": "rejected"})
    assert isinstance(resumed.recollection, Recollection)
    assert resumed.recollection.hints == [HINT]


def test_the_commands_list_and_forget_memories(connection, monkeypatch, capsys, settings):
    sam = cli.Person("sam", FakeCluster(user="sam", agent=connection))
    cli.show_memories(connection)
    assert "Nothing is remembered yet" in capsys.readouterr().out

    investigation = proposed(connection, SYMPTOM)
    store.decide(connection, investigation, approved=False, by="sam", reason="wrong service")
    [memory_id] = [i for (i,) in connection.execute("SELECT id FROM memories")]
    store.resolve_alert(connection, "f1")
    later = proposed(connection, SYMPTOM, fingerprint="f2")
    connection.execute(
        "UPDATE investigations SET recalled = %s WHERE id = %s",
        (Jsonb([{"memory": memory_id, "similarity": 0.97}]), later),
    )
    cli.show_memories(connection)
    listing = capsys.readouterr().out
    assert f"investigation {investigation}, shown 1 time(s)" in listing
    assert "Rejected by a person: wrong service" in listing

    cli.show_investigation(connection, later, settings)
    shown = capsys.readouterr().out
    assert (
        f"M1  memory {memory_id}, similarity 0.97: investigation {investigation}, HighErrorRate, rejected"
        in shown
    )
    assert ", 9 embedded," in shown  # the symptom's tokens

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    with pytest.raises(SystemExit, match="Nothing was forgotten"):
        cli.forget(sam, None, without_asking=False)
    cli.forget(sam, memory_id, without_asking=False)  # one memory needs no confirmation
    assert "Forgot 1 past incident(s) of team ai-sre, by sam" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="already forgotten"):
        cli.forget(sam, memory_id, without_asking=True)
    cli.show_memories(connection)
    assert "FORGOTTEN by sam" in capsys.readouterr().out
