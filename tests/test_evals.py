import pytest

from evals.cases import CASES, grade, grade_fix
from faults.catalog import FAULTS


def test_every_failure_has_a_case():
    assert {case.fault for case in CASES.values() if case.fault} == set(FAULTS)


@pytest.mark.parametrize(
    ("case", "outcome", "root_cause", "right"),
    [
        ("bad-deploy", "diagnosed", "Release 1.1.0 raises KeyError for 'sticker'", True),
        ("bad-deploy", "diagnosed", "Release 1.1.0 has a bug", False),
        ("bad-deploy", "inconclusive", "Perhaps 1.1.0 and sticker", False),
        ("oom", "diagnosed", "The memory limit was cut to 96Mi", True),
        ("oom", "diagnosed", "The app has a memory leak", False),
        ("bad-config", "diagnosed", "shop-config-v2 sets the pool size to 'eight'", True),
        ("bad-config", "diagnosed", "The image is broken", False),
        ("traffic-surge", "diagnosed", "Traffic rose sixfold, beyond what two replicas can serve", True),
        ("traffic-surge", "diagnosed", "A recent config change slowed the app", False),
        (
            "traffic-surge",
            "diagnosed",
            "A recent ConfigMap change reduced the pool size, causing latency when request rate surged.",
            False,
        ),
        ("false-alarm", "inconclusive", "", True),
        ("false-alarm", "diagnosed", "Release 1.1.0", False),
    ],
)
def test_grading(case, outcome, root_cause, right):
    assert all(grade(CASES[case], outcome, root_cause).values()) is right


def test_the_release_detail_may_come_from_a_checked_quote():
    summary = "Release 1.1.0 raises a KeyError for unknown SKUs"
    assert all(grade(CASES["bad-deploy"], "diagnosed", summary, ["KeyError: 'sticker'"]).values())
    assert not all(grade(CASES["bad-deploy"], "diagnosed", summary, ["shop:1.1.0"]).values())


def test_quotes_never_meet_a_rule_that_needs_the_summary():
    quotes = ["shop:1.1.0", "KeyError: 'sticker'"]
    assert not all(grade(CASES["bad-deploy"], "diagnosed", "A bug in pricing", quotes).values())
    # A traffic answer can't borrow "replicas" from a quoted deployment field.
    surge = grade(CASES["traffic-surge"], "diagnosed", "Request rate rose sixfold", ['"replicas":2'])
    assert not surge["finds_detail"]


def test_saying_traffic_overwhelmed_the_service_names_the_mechanism():
    answer = "A surge in request rate overwhelmed the service, raising p95 latency"
    assert all(grade(CASES["traffic-surge"], "diagnosed", answer).values())


def rollback(change: str) -> dict:
    return {"action": "rollback", "change": f"Roll shop back from revision 9 to revision 8: {change}"}


@pytest.mark.parametrize(
    ("case", "fix", "right"),
    [
        ("bad-deploy", rollback("spec.containers.shop.image shop:1.1.0 -> shop:1.0.0"), True),
        # Brings back an earlier fault along with the right image.
        ("bad-deploy", rollback("image shop:1.1.0 -> shop:1.0.0; limits.memory 256Mi -> 96Mi"), False),
        ("bad-deploy", {"action": "scale", "replicas": 4, "change": "Scale shop from 2 to 4 pods"}, False),
        ("bad-deploy", None, False),
        ("bad-config", rollback("configMapRef.name shop-config-v2 -> shop-config-v1"), True),
        ("bad-config", rollback("image shop:1.0.0 -> shop:1.1.0"), False),
        ("oom", {"action": "set_memory_limit", "memory_limit": "256Mi", "change": "Raise"}, True),
        ("oom", {"action": "set_memory_limit", "memory_limit": "128Mi", "change": "Raise"}, False),
        ("oom", rollback("limits.memory 96Mi -> 256Mi"), True),
        ("traffic-surge", {"action": "scale", "replicas": 4, "change": "Scale"}, True),
        ("traffic-surge", {"action": "scale", "replicas": 3, "change": "Scale"}, False),
        ("false-alarm", None, True),
        ("false-alarm", {"action": "scale", "replicas": 4, "change": "Scale"}, False),
    ],
)
def test_grading_fixes(case, fix, right):
    assert grade_fix(CASES[case], fix) is right
