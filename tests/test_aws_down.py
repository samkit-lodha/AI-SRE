"""`make aws-down` (deploy/aws/down.sh): it asks once, and only after "yes" deletes the agent's disruption
budget, then what Terraform showed. Run with stand-ins for terraform and kubectl, which record how they
were called, so nothing on AWS or in a cluster is touched."""

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "aws" / "down.sh"

FAKE_TERRAFORM = r"""#!/usr/bin/env bash
echo "terraform $*" >> "$FAKE_LOG"
for arg in "$@"; do
  case $arg in -out=*) touch "${arg#-out=}" ;; esac
done
if [[ " $* " == *" show "* ]]; then
  items=""
  for ((i = 0; i < ${FAKE_DELETES:-0}; i++)); do
    items+=",{\"change\":{\"actions\":[\"delete\"]}}"
  done
  echo "{\"resource_changes\":[{\"change\":{\"actions\":[\"no-op\"]}}$items]}"
fi
"""

FAKE_KUBECTL = r"""#!/usr/bin/env bash
echo "kubectl $*" >> "$FAKE_LOG"
case "$*" in
  "config get-contexts"*) [ "${FAKE_CONTEXT:-yes}" = yes ] ;;
  *" delete "*)
    if [ "${FAKE_REACHABLE:-yes}" = yes ]; then
      echo 'poddisruptionbudget.policy "sre-agent" deleted'
    else
      echo "Unable to connect to the server" >&2
      exit 1
    fi ;;
esac
"""


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("terraform", FAKE_TERRAFORM), ("kubectl", FAKE_KUBECTL)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "calls.log"

    def run(answer: str | None, deletes: int = 49, **fake) -> tuple[subprocess.CompletedProcess, list[str]]:
        env = os.environ | {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "FAKE_DELETES": str(deletes),
            "EKS_CONTEXT": "eks-ai-sre",
        }
        env |= {f"FAKE_{key.upper()}": value for key, value in fake.items()}
        done = subprocess.run(
            [str(SCRIPT), "-var", 'api_allowed_cidrs=["192.0.2.1/32"]'],
            input=answer,
            capture_output=True,
            text=True,
            env=env,
            cwd=ROOT,
            timeout=30,
        )
        return done, log.read_text().splitlines() if log.exists() else []

    return run


def applied(calls: list[str]) -> bool:
    return any(" apply " in call for call in calls)


def deleted_budget(calls: list[str]) -> bool:
    return any("delete poddisruptionbudget sre-agent -n sre" in call for call in calls)


def test_nothing_there_asks_nothing_and_deletes_nothing(run):
    done, calls = run(answer=None, deletes=0)
    assert done.returncode == 0
    assert "Nothing to delete" in done.stdout
    assert 'Only "yes" deletes' not in done.stdout
    assert not deleted_budget(calls) and not applied(calls)


@pytest.mark.parametrize("answer", ["no\n", "y\n", "YES\n", "", None])
def test_anything_but_yes_deletes_nothing(run, answer):
    """ "no", a short or shouted yes, an empty line, and no terminal at all (no answer) all keep everything,
    the budget included."""
    done, calls = run(answer=answer)
    assert done.returncode == 1
    assert "Delete these 49 resources?" in done.stdout
    assert "Nothing deleted." in done.stdout
    assert not deleted_budget(calls) and not applied(calls)


def test_yes_deletes_the_budget_first_then_exactly_the_plan_shown(run):
    done, calls = run(answer="yes\n")
    assert done.returncode == 0, done.stderr
    plan_call = next(call for call in calls if " plan " in call)
    assert "-destroy" in plan_call
    assert '-var api_allowed_cidrs=["192.0.2.1/32"]' in plan_call
    plan_file = re.search(r"-out=(\S+)", plan_call).group(1)
    budget = next(i for i, call in enumerate(calls) if "delete poddisruptionbudget" in call)
    apply = next(i for i, call in enumerate(calls) if " apply " in call)
    assert budget < apply
    assert calls[budget] == (
        "kubectl --context eks-ai-sre --request-timeout=20s delete poddisruptionbudget sre-agent -n sre"
        " --ignore-not-found"
    )
    assert calls[apply].endswith(f"apply -input=false {plan_file}")
    # The saved plan, which can hold variables' values, is gone afterwards.
    assert not Path(plan_file).exists()


def test_a_cluster_that_doesnt_answer_still_gets_deleted(run):
    done, calls = run(answer="yes\n", reachable="no")
    assert done.returncode == 0
    assert "Couldn't delete the agent's disruption budget" in done.stdout
    assert applied(calls)


def test_without_a_kubectl_context_the_budget_is_left_to_go_with_the_cluster(run):
    done, calls = run(answer="yes\n", context="no")
    assert done.returncode == 0
    assert "No kubectl context 'eks-ai-sre'" in done.stdout
    assert not deleted_budget(calls)
    assert applied(calls)


def test_make_aws_down_runs_the_script():
    makefile = (ROOT / "Makefile").read_text()
    recipe = makefile.split("\naws-down:", 1)[1].split("\n\n", 1)[0]
    assert "deploy/aws/down.sh $(TF_VARS)" in recipe
    assert " destroy " not in recipe
    assert os.access(SCRIPT, os.X_OK)


def test_the_budget_deleted_is_the_one_the_agent_has():
    agent = (ROOT / "deploy" / "local" / "agent" / "agent.yaml").read_text()
    budget = next(doc for doc in agent.split("\n---\n") if "kind: PodDisruptionBudget" in doc)
    assert "name: sre-agent" in budget and "namespace: sre" in budget
