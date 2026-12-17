#!/usr/bin/env bash
# Deploy the programs onto the EKS cluster that `make aws-up` made. `make aws-deploy` runs this after
# installing monitoring, whose resource types the app's alert rules need. Safe to run again.
#
#   1. Settings: the database's address and certificate, and the queue, from Terraform's outputs, and the
#      Bedrock key from .env.
#   2. The database: a one-off job, signed in as the administrator, migrates and sets each user's rights.
#   3. The app, its traffic and alerts, the agent, its workers and the fixer, from the registry's images.
set -euo pipefail
cd "$(dirname "$0")/../.."

profile=${AWS_PROFILE_NAME:?} region=${AWS_REGION_NAME:?} context=${EKS_CONTEXT:?}
k() { kubectl --context "$context" "$@"; }
tf() { terraform -chdir=deploy/aws/platform "$@"; }

build=""
cleanup() {
  # The administrator's password is in this Secret only while the setup job runs.
  k -n sre delete secret database-admin --ignore-not-found >/dev/null 2>&1 || true
  [ -z "$build" ] || rm -rf "$build"
}
trap cleanup EXIT

account=$(aws sts get-caller-identity --profile "$profile" --query Account --output text)
registry="$account.dkr.ecr.$region.amazonaws.com"
# The agent's image for the files as they are now: the commit's, or a test image (agent-tag.sh).
tag=$(deploy/aws/agent-tag.sh)
if ! aws ecr describe-images --profile "$profile" --region "$region" --repository-name ai-sre/sre-agent \
  --image-ids imageTag="$tag" >/dev/null 2>&1; then
  echo "The registry has no agent image $tag, for the agent's files as they are now. Run make aws-images."
  exit 1
fi
address=$(tf output -raw database_address)
queue_url=$(tf output -raw queue_url)
secret_arn=$(tf output -raw database_admin_secret_arn)
image="$registry/ai-sre/sre-agent:$tag"

echo "== Settings: the database's address and certificate, and the queue"
k create namespace sre --dry-run=client -o yaml | k apply -f - >/dev/null
# The programs check the database's certificate against AWS's own list of RDS authorities.
curl -fsS --max-time 30 "https://truststore.pki.rds.amazonaws.com/$region/$region-bundle.pem" |
  k -n sre create configmap rds-ca --from-file=rds-ca.pem=/dev/stdin --dry-run=client -o yaml | k apply -f -
tls="sslmode=verify-full&sslrootcert=/etc/rds/rds-ca.pem"
k -n sre create configmap aws-platform \
  --from-literal=agent_database_url="postgresql://sre_agent@$address:5432/sre?$tls" \
  --from-literal=fixer_database_url="postgresql://sre_fixer@$address:5432/sre?$tls" \
  --from-literal=queue_url="$queue_url" \
  --dry-run=client -o yaml | k apply -f -

# While Bedrock is blocked in this account, the agent calls its models with a key from the old account
# (decision 33), copied from .env as `make agent-key` does locally. Never shown.
grep -q '^AWS_BEARER_TOKEN_BEDROCK=.' .env 2>/dev/null ||
  { echo "Add the Bedrock key to .env first (docs/aws.md). Nothing else was deployed."; exit 1; }
grep -E '^AWS_(BEARER_TOKEN_BEDROCK|REGION)=' .env |
  k -n sre create secret generic bedrock --from-env-file=/dev/stdin --dry-run=client -o yaml |
  k apply --server-side --force-conflicts -f -

echo "== The database: migrations, then each user's rights"
k -n sre create configmap database-setup \
  --from-file=deploy/aws/database-setup.py --from-file=deploy/aws/database-users.sql \
  --dry-run=client -o yaml | k apply -f -
# The password goes from Secrets Manager straight into the Secret, never to the screen or the disk.
aws secretsmanager get-secret-value --profile "$profile" --region "$region" --secret-id "$secret_arn" \
  --query SecretString --output text |
  python3 -c '
import json, sys, urllib.parse
secret, address = json.load(sys.stdin), sys.argv[1]
user, password = (urllib.parse.quote(secret[key], safe="") for key in ("username", "password"))
url = f"postgresql://{user}:{password}@{address}:5432/sre?sslmode=verify-full&sslrootcert=/etc/rds/rds-ca.pem"
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                  "metadata": {"name": "database-admin", "namespace": "sre"},
                  "stringData": {"SRE_DATABASE_URL": url}}))' "$address" |
  k apply -f - >/dev/null
k -n sre delete job database-setup --ignore-not-found >/dev/null
k apply -f - >/dev/null <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: database-setup
  namespace: sre
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 3600
  template:
    spec:
      restartPolicy: Never
      # It needs no Kubernetes or AWS rights: only the administrator's password.
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: setup
          image: $image
          command: [python, /setup/database-setup.py]
          env:
            - name: PYTHONPATH
              value: /app
          envFrom:
            - secretRef:
                name: database-admin
          volumeMounts:
            - {name: setup, mountPath: /setup, readOnly: true}
            - {name: rds-ca, mountPath: /etc/rds, readOnly: true}
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: [ALL]
      volumes:
        - {name: setup, configMap: {name: database-setup}}
        - {name: rds-ca, configMap: {name: rds-ca}}
EOF
state=""
for _ in $(seq 1 100); do
  state=$(k -n sre get job database-setup -o jsonpath='{.status.succeeded}{.status.failed}')
  [ -n "$state" ] && break
  sleep 3
done
k -n sre logs job/database-setup || true
k -n sre delete secret database-admin >/dev/null
if [ "$(k -n sre get job database-setup -o jsonpath='{.status.succeeded}')" != "1" ]; then
  echo "The database setup failed. Nothing else was deployed."
  exit 1
fi

echo "== The app, its traffic and alerts, the agent, its workers and the fixer"
# A kustomization that adds the registry's address to the images. It refers to the overlay by a
# relative path, as kustomize requires.
build=$(cd "$(mktemp -d)" && pwd -P)
overlay=$(python3 -c 'import os, sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' \
  "$(pwd -P)/deploy/aws/kubernetes" "$build")
cat >"$build/kustomization.yaml" <<EOF
resources:
  - "$overlay"
images:
  - name: shop
    newName: $registry/ai-sre/shop
  - name: sre-agent
    newName: $registry/ai-sre/sre-agent
    newTag: "$tag"
EOF
k kustomize "$build" | k apply -f -
# Settings in ConfigMaps don't restart pods on their own.
k -n sre rollout restart deployment/sre-agent deployment/sre-worker deployment/sre-fixer
k -n shop rollout status deployment/shop --timeout=300s
k -n traffic rollout status deployment/loadgen --timeout=300s
k -n sre rollout status deployment/sre-agent --timeout=300s
k -n sre rollout status deployment/sre-worker --timeout=300s
k -n sre rollout status deployment/sre-fixer --timeout=300s
echo "Deployed. The agent runs $image."
