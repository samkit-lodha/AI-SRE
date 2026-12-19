#!/usr/bin/env bash
# Deletes everything `make aws-up` made, as `terraform destroy` would, with one step first: the agent's
# disruption budget goes before the nodes do. Run by `make aws-down`, after `make aws-init`. Any
# arguments go to Terraform, such as the -var that `make` passes.
#
# The budget (deploy/local/agent/agent.yaml) keeps one of the agent's two copies running while a node
# is emptied. When the nodes themselves are deleted, the last copy has nowhere to go, the budget won't
# let it be stopped, and EKS waits before deleting the last node anyway. Deleting the nodes took
# 8 min 13 s at Phase 4's step 11, against 4 to 6 minutes before the budget existed (docs/scale.md,
# section 25, finding 6). The budget only matters while the platform runs, so nothing is lost.
#
# It shows what would be deleted and asks once. The budget is deleted only after "yes". Terraform then
# deletes exactly the plan it showed, which was saved, so nothing is asked twice.
set -euo pipefail

dir=${TF_DIR:-deploy/aws/platform}
context=${EKS_CONTEXT:-eks-ai-sre}

# A saved plan can hold the values of variables, so it stays outside the repository and is deleted after.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
plan=$work/destroy.tfplan

terraform -chdir="$dir" plan -destroy -input=false -out="$plan" "$@"
count=$(terraform -chdir="$dir" show -json "$plan" \
  | jq '[.resource_changes[]? | select(.change.actions == ["delete"])] | length')
if [ "$count" -eq 0 ]; then
  echo "Nothing to delete: the platform isn't there."
  exit 0
fi

printf '\nDelete these %s resources? The state bucket and the image registry stay.\nOnly "yes" deletes: ' "$count"
read -r answer || answer=
if [ "$answer" != yes ]; then
  echo "Nothing deleted."
  exit 1
fi

if ! kubectl config get-contexts "$context" >/dev/null 2>&1; then
  echo "No kubectl context '$context', so the agent's disruption budget is left to go with the cluster."
elif ! kubectl --context "$context" --request-timeout=20s \
  delete poddisruptionbudget sre-agent -n sre --ignore-not-found; then
  echo "Couldn't delete the agent's disruption budget: the cluster didn't answer."
  echo "Deleting anyway. Emptying the last node may take a few minutes longer."
fi

terraform -chdir="$dir" apply -input=false "$plan"
