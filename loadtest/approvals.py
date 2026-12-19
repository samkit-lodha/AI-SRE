"""Approvals per cluster (docs/scale.md, step 10): someone allowed to approve only in cluster A can't
approve cluster B's fix, whichever cluster they try it in.

    uv run loadtest approvals      after `make second-cluster`, with `make connect` running

It plants a drill fix in each cluster, as the fix-waiting drill does: about a service that no alert is
about, so a fix that is approved is refused by that cluster's fixer and nothing changes. Then:
1. amy, whose group may approve only in cluster A, approves cluster A's fix there. The agent records it:
   amy is a real approver in cluster A.
2. amy tries to approve cluster B's fix in cluster B. Kubernetes refuses her: she has no rights there.
3. amy approves cluster B's fix in cluster A, where she does have rights. The agent refuses it: a
   decision counts only for the fixes of the cluster it is made in.
4. sam, an approver in cluster B, rejects cluster B's fix there. The agent records it.
amy's rights in cluster A are given for the check and taken away after it. No model is called, so it
costs nothing. It saves a report in evals/results.
"""

import argparse
import json
import subprocess
import sys

from kubernetes.client import ApiException

from loadtest.drills import plant_fix, posted_fix, wait_until
from loadtest.run import RESULTS, now
from sre_agent import db, decisions, store
from sre_agent.kube import as_person
from sre_agent.settings import Settings

PERSON, GROUP = "amy", "payments-approvers"  # may approve in cluster A only
OTHER_APPROVER, OTHER_GROUP = "sam", "ai-sre-approvers"  # bound in every cluster by approvals.yaml
# amy's group, given the approver's role in cluster A only, for the check.
BINDING = f"""apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: {GROUP}
  namespace: sre
subjects:
  - kind: Group
    name: {GROUP}
    apiGroup: rbac.authorization.k8s.io
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: sre-approver
"""


def kubectl(context: str, *args: str, given: str | None = None) -> None:
    subprocess.run(
        ["kubectl", "--context", context, *args], input=given, text=True, check=True, capture_output=True
    )


def answered(custom, name: str) -> dict:
    answer = decisions.wait_for_answer(custom, name, seconds=60)
    return {
        "decision": name,
        "outcome": answer[0] if answer else None,
        "message": answer[1] if answer else None,
    }


def fixer_result(connection, investigation_id: int) -> dict | None:
    row = connection.execute(
        "SELECT status, reason FROM fixes WHERE investigation_id = %s", (investigation_id,)
    ).fetchone()
    return {"status": row[0], "reason": row[1]} if row else None


def check(args: argparse.Namespace) -> None:
    here = Settings()
    other = here.model_copy(
        update={"cluster": args.other_cluster, "kube_context": f"kind-{args.other_cluster}"}
    )
    path = RESULTS / f"approvals-{now():%Y-%m-%d-%H%M}.json"
    report: dict = {"kind": "approvals", "started": now(), "clusters": [here.cluster, other.cluster]}
    steps: dict[str, dict] = {}
    planted = []
    kubectl(here.kube_context, "apply", "-f", "-", given=BINDING)
    try:
        with db.connect(here) as connection:
            connection.autocommit = True
            if store.current_pause(connection, here.cluster) or store.current_pause(
                connection, other.cluster
            ):
                sys.exit("Fixes are paused in one of the clusters. Run `sre unpause` there first.")
            for settings in (here, other):
                planted.append(plant_fix(connection, settings.cluster, "approvals"))
            (_, mine), (_, theirs) = planted
            report["investigations"] = {here.cluster: mine, other.cluster: theirs}
            amy_here = as_person(here, user=PERSON, group=GROUP).custom
            amy_there = as_person(other, user=PERSON, group=GROUP).custom
            sam_there = as_person(other, user=OTHER_APPROVER, group=OTHER_GROUP).custom
            shown_here = posted_fix(amy_here, mine)
            shown_there = posted_fix(sam_there, theirs)
            print(f"Drill fixes posted: investigation {mine} in {here.cluster}, {theirs} in {other.cluster}")

            made = decisions.make(amy_here, "approve", PERSON, mine, proposal=shown_here)
            steps["amy approves her own cluster's fix"] = answered(amy_here, made)

            try:
                made = decisions.make(amy_there, "approve", PERSON, theirs, proposal=shown_there)
                steps[f"amy approves {other.cluster}'s fix in {other.cluster}"] = {
                    "decision": made,
                    "status": 201,
                }
            except ApiException as error:
                steps[f"amy approves {other.cluster}'s fix in {other.cluster}"] = {
                    "status": error.status,
                    "message": json.loads(error.body).get("message") if error.body else error.reason,
                }

            made = decisions.make(amy_here, "approve", PERSON, theirs, proposal=shown_there)
            steps[f"amy approves {other.cluster}'s fix in {here.cluster}"] = answered(amy_here, made)

            made = decisions.make(
                sam_there, "reject", OTHER_APPROVER, theirs, reason="cleared by the approvals check"
            )
            steps[f"sam rejects {other.cluster}'s fix in {other.cluster}"] = answered(sam_there, made)

            wait_until(lambda: fixer_result(connection, mine) is not None, 120, "the fixer's result")
            report["fixer_in_" + here.cluster] = fixer_result(connection, mine)
            report["approvals"] = {
                str(i): connection.execute(
                    "SELECT decision, decided_by FROM approvals WHERE investigation_id = %s", (i,)
                ).fetchone()
                for i in (mine, theirs)
            }
            report["recorded"] = [
                dict(zip(("cluster", "action", "investigation", "by", "outcome"), row, strict=True))
                for row in connection.execute(
                    "SELECT cluster, action, investigation_id, made_by, outcome FROM decisions"
                    " WHERE investigation_id = ANY(%s) ORDER BY recorded_at",
                    ([mine, theirs],),
                )
            ]
    finally:
        with db.connect(here) as connection:
            connection.autocommit = True
            for alert, _ in planted:
                store.resolve_alert(connection, alert.fingerprint, alert.cluster)
        kubectl(here.kube_context, "delete", "rolebinding", GROUP, "-n", "sre", "--ignore-not-found")

    a, b = here.cluster, other.cluster
    report["steps"] = steps
    report["targets"] = {
        f"amy, an approver in {a} only, approves {a}'s fix": steps["amy approves her own cluster's fix"][
            "outcome"
        ]
        == "recorded",
        f"Kubernetes refuses amy's approval in {b}": steps[f"amy approves {b}'s fix in {b}"]["status"] == 403,
        f"the agent refuses amy's approval of {b}'s fix made in {a}": steps[f"amy approves {b}'s fix in {a}"][
            "outcome"
        ]
        == "refused",
        f"an approver in {b} decides on {b}'s fix": steps[f"sam rejects {b}'s fix in {b}"]["outcome"]
        == "recorded",
        f"{b}'s fix was decided only by its own approver": report["approvals"][str(theirs)]
        == ("rejected", "sam"),
    }
    report["finished"] = now()
    path.write_text(json.dumps(report, indent=2, default=str) + "\n")
    for step, found in steps.items():
        print(f"  {step}: {found.get('outcome') or found.get('status')}  {found.get('message') or ''}")
    print(f"Saved to {path.name}")
    for target, met in report["targets"].items():
        print(f"{'PASS' if met else 'FAIL'}  {target}")


def add_commands(commands) -> None:
    checked = commands.add_parser(
        "approvals",
        help="check that someone allowed to approve only in this cluster can't approve another's fix",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    checked.add_argument("--other-cluster", default="ai-sre-2", metavar="NAME", help="the second cluster")
    checked.set_defaults(run=check)
