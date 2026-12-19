"""No file of the repository names the person or the computer the project is built on, or the AWS accounts it
runs in: tracked files, and new files git doesn't ignore, so a file is checked before it is first committed.

The values come from this machine at test time, never from the repository's files: the login name, the
computer's name, every email that has made a commit here (GitHub's private `noreply` addresses aside), and the
account numbers in the ignored files `make aws-connect` writes.
Where none of them can be found, as on another machine, there is nothing to check. Phase 5, step 1 of
docs/release.md.
"""

import getpass
import re
import socket
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Written by make aws-connect and Terraform; git ignores them.
LOCAL = [ROOT / ".eks", ROOT / "deploy" / "aws" / "bootstrap" / "terraform.tfstate"]
ACCOUNT = re.compile(r"\b(\d{12})(?=\.dkr\.ecr\.)|arn:aws[\w-]*:[\w-]*:[\w-]*:(\d{12}):")
EXAMPLES = {"111122223333", "123456789012"}


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True).stdout.strip()


def accounts(paths: list[Path]) -> set[str]:
    found = set()
    for path in paths:
        files = [path] if path.is_file() else sorted(path.rglob("*")) if path.is_dir() else []
        for file in (f for f in files if f.is_file() and f.stat().st_size < 5_000_000):
            for match in ACCOUNT.finditer(file.read_text(errors="ignore")):
                found.add(match.group(1) or match.group(2))
    return found - EXAMPLES


def emails() -> list[str]:
    """Every email in the commit records, and the one git would commit with now, except private addresses."""
    found = set(git("log", "--all", "--format=%ae%n%ce").split()) | {git("config", "user.email")}
    return sorted(e for e in found if e and "noreply" not in e)


def names() -> dict[str, re.Pattern]:
    """What to look for, each as a pattern that matches it as a whole word, in any case."""
    login = getpass.getuser()
    host = socket.gethostname().removesuffix(".local")
    values = {"the login name": login, "the computer's name": host}
    values |= {f"commit email {n}": email for n, email in enumerate(emails(), 1)}
    values |= {f"account {n[:2]}…": n for n in accounts(LOCAL)}
    return {
        what: re.compile(rf"(?<![\w.-]){re.escape(value)}(?![\w-])", re.I)
        for what, value in values.items()
        if value and len(value) >= 6 and value.lower() not in {"runner", "localhost", "ubuntu"}
    }


def repository_text() -> dict[str, str]:
    texts = {}
    for path in git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0"):
        file = ROOT / path
        if path and file.is_file() and b"\0" not in (data := file.read_bytes())[:8000]:
            texts[path] = data.decode("utf-8", "ignore")
    return texts


def test_no_file_names_this_machine_its_person_or_their_accounts():
    found = [
        f"{path}: {what}"
        for what, pattern in names().items()
        for path, text in repository_text().items()
        if pattern.search(text)
    ]
    assert found == []


def test_private_noreply_addresses_are_not_looked_for():
    assert all("noreply" not in email for email in emails())


def test_the_patterns_find_a_value_in_running_text_and_not_inside_another_word():
    pattern = re.compile(rf"(?<![\w.-]){re.escape('jdoe7')}(?![\w-])", re.I)
    assert pattern.search("Fixes are paused by JDoe7 since 15:24")
    assert not pattern.search("ajdoe7b") and not pattern.search("jdoe7-old")


def test_account_numbers_are_read_from_registry_addresses_and_arns(tmp_path):
    env = tmp_path / "env"
    env.write_text(
        "REGISTRY=222233334444.dkr.ecr.ap-southeast-2.amazonaws.com\n"
        "ROLE=arn:aws:iam::555566667777:role/x\nEXAMPLE=111122223333.dkr.ecr.x\nCOST=0.000123456789012\n"
    )
    assert accounts([tmp_path]) == {"222233334444", "555566667777"}
