"""Saving a test's report in evals/results, without the AWS account's number.

On EKS, what a test records can name the AWS account. Kubernetes records the shop's images by their
address in the image registry, `<account>.dkr.ecr.<region>.amazonaws.com/ai-sre/shop:1.1.0`, and the
faults test keeps every change Kubernetes records. An AWS error names the identity it refused, as
`arn:aws:sts::<account>:assumed-role/...`. The account number stays out of the repository (docs/aws.md),
so every report is saved with it replaced by `<account>`, as the docs write it.

Only those two forms are replaced. Any other run of 12 digits, such as the digits of a cost, is left as
it is: a report's numbers must not change.
"""

import json
import re
from pathlib import Path

ACCOUNT = "<account>"

# The account number at the start of an image registry's address.
_IN_REGISTRY = re.compile(r"\b\d{12}(?=\.dkr\.ecr\.)")
# The account field of an ARN: arn:partition:service:region:account:resource. The region is empty for
# global services such as IAM and STS.
_IN_ARN = re.compile(r"\b(arn:aws[\w-]*:[\w-]*:[\w-]*:)\d{12}(?=:)")


def without_account(text: str) -> str:
    """`text` with the account number in registry addresses and ARNs replaced by <account>."""
    return _IN_ARN.sub(rf"\g<1>{ACCOUNT}", _IN_REGISTRY.sub(ACCOUNT, text))


def save(path: Path, report: dict) -> None:
    """Write `report` to `path` as JSON, without the AWS account's number."""
    path.write_text(without_account(json.dumps(report, indent=2, default=str)) + "\n")
