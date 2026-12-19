"""Reports are saved without the AWS account's number (evals/report.py)."""

import json
import re
from pathlib import Path

from evals.report import ACCOUNT, save, without_account

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "evals" / "results"
# An account number as AWS documents it in its examples: not a real account.
EXAMPLE = "123456789012"


def test_the_registry_address_loses_the_account_number():
    change = (
        f"spec.containers.shop-01.image {EXAMPLE}.dkr.ecr.ap-southeast-2.amazonaws.com/ai-sre/shop:1.1.0"
        f" -> {EXAMPLE}.dkr.ecr.ap-southeast-2.amazonaws.com/ai-sre/shop:1.0.0"
    )
    assert without_account(change) == (
        "spec.containers.shop-01.image <account>.dkr.ecr.ap-southeast-2.amazonaws.com/ai-sre/shop:1.1.0"
        " -> <account>.dkr.ecr.ap-southeast-2.amazonaws.com/ai-sre/shop:1.0.0"
    )


def test_an_arn_loses_the_account_number():
    assert without_account(f"arn:aws:sts::{EXAMPLE}:assumed-role/ai-sre-worker/eks-ai-sre") == (
        "arn:aws:sts::<account>:assumed-role/ai-sre-worker/eks-ai-sre"
    )
    assert without_account(f"arn:aws:iam::{EXAMPLE}:user/sam") == "arn:aws:iam::<account>:user/sam"
    assert without_account(f"arn:aws:sqs:ap-southeast-2:{EXAMPLE}:ai-sre-investigations") == (
        "arn:aws:sqs:ap-southeast-2:<account>:ai-sre-investigations"
    )


def test_what_names_no_account_is_left_alone():
    for text in (
        # A model's ARN has no account.
        "arn:aws:bedrock:ap-southeast-2::foundation-model/openai.gpt-oss-120b-1:0",
        # A cost's digits, a timestamp, and a 12-digit number that isn't in an address or an ARN.
        '"max": 0.012654959885714308',
        '"cost": 0.0153, "at": 1797701413',
        f"investigation {EXAMPLE}",
        # A longer run of digits before the registry's address is not an account number.
        f"9{EXAMPLE}.dkr.ecr.ap-southeast-2.amazonaws.com",
        "shop:1.1.0",
    ):
        assert without_account(text) == text


def test_save_writes_the_report_without_the_account(tmp_path):
    report = {
        "changes": [{"image": f"{EXAMPLE}.dkr.ecr.ap-southeast-2.amazonaws.com/ai-sre/shop:1.0.0"}],
        "error": f"AccessDenied for arn:aws:sts::{EXAMPLE}:assumed-role/ai-sre-agent/x",
        "cost": 0.012654959885714308,
    }
    path = tmp_path / "faults.json"
    save(path, report)
    text = path.read_text()
    assert EXAMPLE not in text
    assert json.loads(text) == {
        "changes": [{"image": "<account>.dkr.ecr.ap-southeast-2.amazonaws.com/ai-sre/shop:1.0.0"}],
        "error": "AccessDenied for arn:aws:sts::<account>:assumed-role/ai-sre-agent/x",
        "cost": 0.012654959885714308,
    }
    assert text.endswith("}\n")


def test_masking_twice_changes_nothing():
    once = without_account(f"{EXAMPLE}.dkr.ecr.ap-southeast-2.amazonaws.com and arn:aws:iam::{EXAMPLE}:root")
    assert without_account(once) == once
    assert once.count(ACCOUNT) == 2


def test_every_report_is_saved_through_save():
    """A writer of its own would skip the masking: every JSON report and export goes through
    sre_agent.privacy.save."""
    writers = [
        f"{path.relative_to(ROOT)}:{number}"
        for folder in ("evals", "loadtest", "faults", "sre_agent")
        for path in sorted((ROOT / folder).rglob("*.py"))
        if path.relative_to(ROOT) != Path("sre_agent/privacy.py")
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if re.search(r"\.write_text\(.*json\.dumps", line)
    ]
    assert writers == []


def test_no_saved_result_names_an_account():
    named = [
        path.name
        for path in sorted(RESULTS.glob("*.json"))
        if without_account(path.read_text()) != path.read_text()
    ]
    assert named == []
