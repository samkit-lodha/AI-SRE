"""What the agent is tested on, and what counts as a right answer.

Nothing here reaches the agent: this package isn't in its image.
"""

import re
from dataclasses import dataclass, field

from faults.catalog import FAULTS


@dataclass(frozen=True)
class Case:
    name: str
    alert: str
    runs: int
    # Each rule must match the stated root cause. No rules means the right answer is "inconclusive".
    rules: dict[str, str] = field(default_factory=dict)
    # Blaming this is wrong, even if every rule matches.
    wrong_cause: str | None = None
    fault: str | None = None


def _fault(name: str, runs: int, wrong_cause: str | None = None, **rules: str) -> Case:
    return Case(
        name=name, alert=FAULTS[name].alert, runs=runs, rules=rules, wrong_cause=wrong_cause, fault=name
    )


CASES = {
    case.name: case
    for case in (
        Case(name="false-alarm", alert="HighErrorRate", runs=1),
        _fault("bad-deploy", 5, blames_release=r"1\.1\.0", finds_detail=r"sticker"),
        _fault("oom", 1, blames_limit=r"memory limit", finds_detail=r"96\s?Mi"),
        _fault(
            "bad-config",
            1,
            blames_config=r"shop-config-v2|DB_POOL_SIZE|config",
            finds_detail=r"eight|DB_POOL_SIZE",
        ),
        _fault(
            "traffic-surge",
            3,
            # Only traffic changes in this test. An early answer blamed a config change and still matched.
            wrong_cause=r"config|rollout|roll(ed)? ?(out|back)|revision|release|new (image|version)",
            blames_traffic=r"traffic|request rate|requests per second|request volume|\bload\b|demand",
            finds_detail=r"replica|capacity|pool|saturat|overload|scal(e|ing)|more than .* can handle",
        ),
    )
}


def grade(case: Case, outcome: str, root_cause: str) -> dict[str, bool]:
    """Mark each rule as met or not. An answer is right only if every rule is met."""
    if not case.rules:
        return {"says_inconclusive": outcome == "inconclusive"}
    checks = {
        rule: outcome == "diagnosed" and bool(re.search(pattern, root_cause, re.I))
        for rule, pattern in case.rules.items()
    }
    if case.wrong_cause:
        checks["avoids_wrong_cause"] = not re.search(case.wrong_cause, root_cause, re.I)
    return checks
