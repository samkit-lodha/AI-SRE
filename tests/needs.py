"""What a test does when something it needs isn't here.

On the Mac, the test is skipped: the database needs `make connect`, and not every machine has Chrome. On
GitHub, the workflow that runs the tests (.github/workflows/tests.yml) provides both, so a test that can't
reach them fails instead. Otherwise a broken database there would pass quietly, as hundreds of skipped tests.
GitHub sets CI=true on every run. A Kubernetes cluster is never provided there: tests that need one skip.
"""

import os

import pytest


def on_ci() -> bool:
    return os.environ.get("CI", "").lower() == "true"


def missing(reason: str) -> None:
    """Skip the test, or on CI fail it, saying what was missing."""
    if on_ci():
        pytest.fail(f"{reason}, though the workflow provides it on GitHub", pytrace=False)
    pytest.skip(reason)
