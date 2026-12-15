import pytest

from evals.cases import CASES, grade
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
