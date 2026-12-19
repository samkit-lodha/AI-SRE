#!/usr/bin/env bash
# Connects this computer to the platform on EKS, as `make connect` does to the local cluster:
#
#   - the database on localhost:5432, through a small pod in the cluster, because RDS is private;
#   - Prometheus on localhost:29090 and Alertmanager on localhost:29093. Not the local cluster's 19090
#     and 19093, so `make connect` can run at the same time.
#
# It writes .eks/env, which points the sre, faults and evals commands at EKS in any terminal that
# runs `source .eks/env`. They sign in to the database as the agent's user, sre_agent, with an IAM
# token made from your own AWS sign-in, and check the database's certificate as the agent does.
#
# Runs until Ctrl+C, then deletes the pod. A forward that drops starts again by itself. Run by
# `make aws-connect`, after `make aws-deploy`.
set -euo pipefail

context=eks-ai-sre
profile=${AWS_PROFILE_NAME:-ai-sre}
region=${AWS_REGION_NAME:-ap-southeast-2}
k() { kubectl --context "$context" "$@"; }

aws sts get-caller-identity --profile "$profile" >/dev/null 2>&1 ||
  { echo "Sign in first: aws login --profile $profile"; exit 1; }
url=$(k -n sre get configmap aws-platform -o jsonpath='{.data.agent_database_url}' 2>/dev/null) ||
  { echo "The platform isn't deployed. Run make aws-up, make aws-images and make aws-deploy first."; exit 1; }
host=$(sed -E 's#^postgresql://[^@]+@([^:/]+).*#\1#' <<<"$url")
image=$(k -n sre get deployment sre-agent -o jsonpath='{.spec.template.spec.containers[0].image}')

mkdir -p .eks
k -n sre get configmap rds-ca -o jsonpath='{.data.rds-ca\.pem}' >.eks/rds-ca.pem
# The certificate's path goes in a URL, where a space in a folder's name must be written %20.
ca=$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$PWD/.eks/rds-ca.pem")
# hostaddr sends the connection to the tunnel, while the certificate is still checked against the
# database's real name, and the IAM token is made for it.
cat >.eks/env <<EOF
# Points the sre, faults and evals commands at the platform on EKS. Written by make aws-connect.
export SRE_KUBE_CONTEXT=$context
export SRE_DATABASE_URL='postgresql://sre_agent@$host:5432/sre?hostaddr=127.0.0.1&sslmode=verify-full&sslrootcert=$ca'
export SRE_DATABASE_IAM_AUTH=true
export SRE_PROMETHEUS_URL=http://localhost:29090
export SRE_ALERTMANAGER_URL=http://localhost:29093
export AWS_PROFILE=$profile
export AWS_REGION=$region
EOF

# The tunnel: the agent's own image, which has Python, passing each connection on to the database.
# It has no Kubernetes or AWS rights, and can reach only what any pod in the cluster can.
k apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: db-tunnel
  namespace: sre
  labels:
    app: db-tunnel
spec:
  automountServiceAccountToken: false
  terminationGracePeriodSeconds: 1
  securityContext:
    runAsNonRoot: true
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: tunnel
      image: $image
      env:
        - name: DATABASE_HOST
          value: $host
      command:
        - python
        - -c
        - |
          import asyncio, os

          async def pipe(reader, writer):
              try:
                  while data := await reader.read(65536):
                      writer.write(data)
                      await writer.drain()
              finally:
                  writer.close()

          async def handle(client_reader, client_writer):
              try:
                  reader, writer = await asyncio.open_connection(os.environ["DATABASE_HOST"], 5432)
              except OSError:
                  client_writer.close()
                  return
              await asyncio.gather(
                  pipe(client_reader, writer), pipe(reader, client_writer), return_exceptions=True
              )

          async def main():
              server = await asyncio.start_server(handle, "0.0.0.0", 5432)
              async with server:
                  await server.serve_forever()

          asyncio.run(main())
      ports:
        - containerPort: 5432
      readinessProbe:
        tcpSocket:
          port: 5432
        periodSeconds: 2
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: [ALL]
      resources:
        requests:
          cpu: 10m
          memory: 32Mi
        limits:
          memory: 64Mi
EOF
# On the way out: delete the pod, and stop the port forwards this script started, and nothing else.
trap 'trap - INT TERM EXIT; k -n sre delete pod db-tunnel --ignore-not-found --wait=false >/dev/null; kill $(jobs -p) 2>/dev/null' INT TERM EXIT
k -n sre wait pod/db-tunnel --for=condition=Ready --timeout=120s >/dev/null

# A port in use would make a forward fail over and over, so it's found now.
for port in 5432 29090 29093; do
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "Port $port is in use on this computer. Stop what uses it, then run make aws-connect again." >&2
    exit 1
  fi
done

# Keeps one port forward running. kubectl's ends if its connection to the pod drops, as it can while the
# database restarts (step 11 of docs/scale.md reboots it), so it starts again a second later, as
# `make connect` does locally. Asked to stop, it stops its kubectl too: kubectl is started directly, not
# through k, so that the process it stops is kubectl itself.
forward() {
  local child=
  trap 'kill ${child:-} 2>/dev/null; exit 0' TERM
  while true; do
    kubectl --context "$context" port-forward "$@" >/dev/null &
    child=$!
    wait "$child" || true
    sleep 1
  done
}

echo "Database on localhost:5432, Prometheus on 29090, Alertmanager on 29093. Press Ctrl+C to stop."
echo "In another terminal, run: source .eks/env"
# Only errors are shown, such as a forward that dropped and is starting again.
forward -n sre pod/db-tunnel 5432:5432 &
forward -n monitoring svc/monitoring-kube-prometheus-prometheus 29090:9090 &
forward -n monitoring svc/monitoring-kube-prometheus-alertmanager 29093:9093 &
wait
