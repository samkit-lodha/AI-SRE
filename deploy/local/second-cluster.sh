#!/usr/bin/env bash
# Cluster B of docs/scale.md, step 10: a second kind cluster on the Mac, ai-sre-2, run by the search team,
# whose alerts the central service in cluster A (ai-sre) investigates. Run by `make second-cluster`, after
# `make up` and while `make connect` runs. Safe to run again.
#
# Cluster B gets:
#   - three copies of the sample app, shop, shop-01 and shop-02, each with traffic, and the same alert rules;
#   - Prometheus and Alertmanager, which sends B's alerts to the central service with B's own token;
#   - the Proposal, Decision and Fix objects, the approvers' role, and its own fixer;
#   - a token for each of B's read-only accounts, investigator and worker, for the central service.
# Cluster A gets:
#   - the webhook on its node's port 30080, for B's Alertmanager;
#   - B's address, certificate and tokens, as two Secrets: one for the agent's pods, one for the workers;
#   - B in its clusters table, with only the SHA-256 of B's token.
# No token is printed or put on a command line.
set -euo pipefail

NAME=ai-sre-2
TEAM=search
MAX_PER_HOUR=50
A=kind-ai-sre
B=kind-$NAME
CHART_VERSION=${CHART_VERSION:?set by the Makefile}
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
kb() { kubectl --context "$B" "$@"; }
ka() { kubectl --context "$A" "$@"; }

echo "== Cluster $NAME"
if ! kind get clusters 2>/dev/null | grep -qx "$NAME"; then
  kind create cluster --config "$here/second-cluster/kind.yaml" --wait 120s || {
    # Each kind node watches many files. Two nodes on one Docker machine need more than its usual 128
    # watchers per user, or the second node never finishes starting (docs/local-setup.md).
    echo "If the node never started: colima ssh -- sudo sysctl -w fs.inotify.max_user_instances=512"
    exit 1
  }
fi
kind load docker-image shop:1.0.0 shop:1.1.0 sre-agent:dev --name "$NAME"

echo "== B's webhook token, kept only in B and, as its SHA-256, in A's database"
for ns in sre shop monitoring; do
  kb create namespace "$ns" --dry-run=client -o yaml | kb apply -f - >/dev/null
done
token=$(kb get secret sre-webhook -n monitoring -o jsonpath='{.data.token}' 2>/dev/null | base64 -d || true)
[ -n "$token" ] || token=$(openssl rand -hex 32)
printf 'token=%s\n' "$token" |
  kb create secret generic sre-webhook -n monitoring --from-env-file=/dev/stdin --dry-run=client -o yaml |
  kb apply --server-side --force-conflicts -f - >/dev/null

echo "== Prometheus and Alertmanager in B"
helm upgrade --install monitoring kube-prometheus-stack \
  --repo https://prometheus-community.github.io/helm-charts --version "$CHART_VERSION" \
  --kube-context "$B" --namespace monitoring \
  --values "$here/second-cluster/monitoring-values.yaml" --wait --timeout 20m

echo "== The app in B: shop, shop-01 and shop-02, with traffic and alert rules"
kb apply -f "$here/shop/shop.yaml"
kb apply -f "$here/shop/monitor.yaml" -f "$here/alerts.yaml" -f "$here/shop/loadgen.yaml"
kb rollout status deployment/shop -n shop --timeout=180s
(cd "$root" && SRE_KUBE_CONTEXT=$B uv run loadtest setup --copies 2)

echo "== Identities, decisions and the fixer in B"
kb apply -f "$here/agent/permissions.yaml" -f "$here/agent/approvals.yaml"
kb apply -f "$here/second-cluster/central-access.yaml"
kb apply -f "$here/agent/fixer.yaml"
kb rollout restart deployment/sre-fixer -n sre
kb rollout status deployment/sre-fixer -n sre --timeout=180s

echo "== B's alerts reach A's webhook on A's node"
ka apply -f "$here/second-cluster/webhook-port.yaml"

echo "== B in A's clusters table"
(cd "$root" && printf '%s\n' "$token" |
  uv run sre add-cluster "$NAME" --team "$TEAM" --max-per-hour "$MAX_PER_HOUR")
unset token

echo "== B's address, certificate and read-only tokens, as Secrets in A"
# The address A's pods use: B's node by name, on the clusters' own Docker network.
server=$(kind get kubeconfig --internal --name "$NAME" |
  awk '$1 == "server:" {print $2; exit}')
work=$(mktemp -d)
chmod 700 "$work"
trap 'rm -rf "$work"' EXIT
for account in investigator worker; do
  # The token controller fills the token in a moment after the Secret is made.
  for _ in $(seq 30); do
    kb get secret "$account-token" -n sre -o jsonpath='{.data.token}' | base64 -d >"$work/$NAME.token"
    [ -s "$work/$NAME.token" ] && break
    sleep 1
  done
  [ -s "$work/$NAME.token" ] || { echo "No token was made for $account in $NAME"; exit 1; }
  kb get secret "$account-token" -n sre -o jsonpath='{.data.ca\.crt}' | base64 -d >"$work/$NAME.ca.crt"
  printf '%s' "$server" >"$work/$NAME.server"
  ka create secret generic "sre-clusters-$account" -n sre \
    --from-file="$work/$NAME.server" --from-file="$work/$NAME.ca.crt" --from-file="$work/$NAME.token" \
    --dry-run=client -o yaml | ka apply --server-side --force-conflicts -f - >/dev/null
  rm -f "$work/$NAME.token"
done

echo "== The agent and the workers in A start again, with B's Secrets"
ka rollout restart deployment/sre-agent deployment/sre-worker -n sre
ka rollout status deployment/sre-agent -n sre --timeout=180s
ka rollout status deployment/sre-worker -n sre --timeout=300s
echo "Cluster $NAME is ready, for team $TEAM. Its alerts go to the central service in ai-sre."
