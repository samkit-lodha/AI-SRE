"""Keeping the AWS account's number and people's names out of what is saved for others to read.

On EKS, what the agent and the tests record can name the AWS account. Kubernetes records the shop's images by
their address in the image registry, `<account>.dkr.ecr.<region>.amazonaws.com/ai-sre/shop:1.1.0`, and an
AWS error names the identity it refused, as `arn:aws:sts::<account>:assumed-role/...`. The account number
stays out of the repository (docs/aws.md), so it is replaced by `<account>`, as the docs write it.

Only those two forms are replaced. Any other run of 12 digits, such as the digits of a cost, is left as
it is: a report's numbers must not change.
"""

import json
import re
from pathlib import Path

ACCOUNT = "<account>"
PERSON = "a person"

# The account number at the start of an image registry's address.
_IN_REGISTRY = re.compile(r"\b\d{12}(?=\.dkr\.ecr\.)")
# The account field of an ARN: arn:partition:service:region:account:resource. The region is empty for
# global services such as IAM and STS.
_IN_ARN = re.compile(r"\b(arn:aws[\w-]*:[\w-]*:[\w-]*:)\d{12}(?=:)")

# Names that are programs, not people: the test suite approves and rejects as `evals`, and Kubernetes
# names a program's own account system:serviceaccount:<namespace>:<name>.
PROGRAMS = {"evals": "the test suite", "loadtest": "the load test"}


def without_account(text: str) -> str:
    """`text` with the account number in registry addresses and ARNs replaced by <account>."""
    return _IN_ARN.sub(rf"\g<1>{ACCOUNT}", _IN_REGISTRY.sub(ACCOUNT, text))


def save(path: Path, data, indent: int = 2) -> Path:
    """Write `data` to `path` as JSON, without the account's number. Every report and export is written
    this way (tests/test_report.py checks), so none can skip the masking."""
    text = json.dumps(data, indent=indent, ensure_ascii=False, default=str)
    path.write_text(without_account(text) + "\n", encoding="utf-8")
    return path


def who(name: str | None) -> str | None:
    """Who made a decision, as others may read it: a program by its name, anyone else as "a person"."""
    if name is None or name in PROGRAMS or name.startswith("system:serviceaccount:"):
        return name
    return PERSON


def what(name: str | None) -> str | None:
    """What kind of decider `name` is: "the test suite", "a program in the cluster" or "a person"."""
    if name is None:
        return None
    if name in PROGRAMS:
        return PROGRAMS[name]
    return "a program in the cluster" if name.startswith("system:serviceaccount:") else PERSON
