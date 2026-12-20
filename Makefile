# Local environment. Every kubectl and helm command names the kind cluster's context explicitly.
CLUSTER       := ai-sre
CONTEXT       := kind-$(CLUSTER)
KUBECTL       := kubectl --context $(CONTEXT)
CHART_VERSION := 96.2.1
KEDA_VERSION  := 2.21.2

.DEFAULT_GOAL := help
.PHONY: help up runtime cluster images monitoring keda shop agent agent-image agent-key webhook-token connect test verify grafana prometheus alertmanager down replay-incidents replay benchmark video \
	second-cluster connect-b second-cluster-down \
	aws-bootstrap aws-registry aws-images aws-init aws-plan aws-up aws-deploy aws-connect aws-down

help: ## Show the available commands
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-20s %s\n", $$1, $$2}'

up: runtime cluster images monitoring keda shop agent ## Create the whole local environment

# 10 GiB, so that a second cluster fits too (docs/scale.md, step 10).
runtime: ## Start the Colima container runtime if Docker isn't running
	@docker info >/dev/null 2>&1 || colima start --cpu 4 --memory 10 --disk 40

cluster: ## Create the kind cluster if it doesn't exist
	@kind get clusters 2>/dev/null | grep -qx $(CLUSTER) || kind create cluster --config deploy/local/kind.yaml --wait 120s

images: ## Build both shop releases and load them into the cluster
	docker build -q --build-arg RELEASE=1.0.0 -t shop:1.0.0 apps/shop
	docker build -q --build-arg RELEASE=1.1.0 -t shop:1.1.0 apps/shop
	kind load docker-image shop:1.0.0 shop:1.1.0 --name $(CLUSTER)

monitoring: webhook-token ## Install Prometheus, Alertmanager and Grafana
	helm upgrade --install monitoring kube-prometheus-stack \
		--repo https://prometheus-community.github.io/helm-charts --version $(CHART_VERSION) \
		--kube-context $(CONTEXT) --namespace monitoring --create-namespace \
		--values deploy/local/monitoring-values.yaml --wait --timeout 20m

keda: ## Install KEDA, which sets how many workers run
	helm upgrade --install keda keda \
		--repo https://kedacore.github.io/charts --version $(KEDA_VERSION) \
		--kube-context $(CONTEXT) --namespace keda --create-namespace \
		--values deploy/local/keda-values.yaml --wait --timeout 10m

shop: ## Deploy the sample app, its traffic and its alerts
	$(KUBECTL) apply -f deploy/local/shop/shop.yaml
	$(KUBECTL) apply -f deploy/local/shop/monitor.yaml -f deploy/local/alerts.yaml -f deploy/local/shop/loadgen.yaml
	$(KUBECTL) rollout status deployment/shop -n shop --timeout=180s
	$(KUBECTL) rollout status deployment/loadgen -n traffic --timeout=180s

agent: agent-image webhook-token ## Deploy the agent, its workers, the fixer, their database, identities and monitoring
	$(KUBECTL) apply -f deploy/local/agent/permissions.yaml -f deploy/local/agent/approvals.yaml \
		-f deploy/local/agent/postgres.yaml
	$(KUBECTL) rollout status deployment/postgres -n sre --timeout=600s
	@$(MAKE) --no-print-directory agent-key
	$(KUBECTL) apply -f deploy/local/agent/agent.yaml -f deploy/local/agent/worker.yaml \
		-f deploy/local/agent/fixer.yaml
	@$(KUBECTL) get crd scaledobjects.keda.sh >/dev/null 2>&1 || { echo "KEDA isn't installed. Run make keda first."; exit 1; }
	$(KUBECTL) apply -f deploy/local/agent/scaling.yaml
	$(KUBECTL) apply -f deploy/local/agent/monitor.yaml -f deploy/local/agent/agent-alerts.yaml \
		-f deploy/local/agent/dashboard.yaml -f deploy/local/inbox.yaml
	$(KUBECTL) rollout restart deployment/sre-agent deployment/sre-worker deployment/sre-fixer -n sre
	$(KUBECTL) rollout status deployment/sre-agent -n sre --timeout=180s
	$(KUBECTL) rollout status deployment/sre-worker -n sre --timeout=300s
	$(KUBECTL) rollout status deployment/sre-fixer -n sre --timeout=180s
	$(KUBECTL) rollout status deployment/alert-inbox -n monitoring --timeout=180s

agent-image: ## Build the agent's image and load it into the cluster
	docker build -q -f deploy/agent/Dockerfile -t sre-agent:dev .
	kind load docker-image sre-agent:dev --name $(CLUSTER)

# Server-side apply, because a normal apply would keep a second copy of the key in an annotation.
agent-key: ## Copy the Bedrock key from .env to a secret in the local cluster
	@grep -q '^AWS_BEARER_TOKEN_BEDROCK=.' .env 2>/dev/null || { echo "Add a Bedrock key to .env first. See docs/local-setup.md"; exit 1; }
	@grep -E '^AWS_(BEARER_TOKEN_BEDROCK|REGION)=' .env \
		| $(KUBECTL) create secret generic bedrock -n sre --from-env-file=/dev/stdin --dry-run=client -o yaml \
		| $(KUBECTL) apply --server-side --force-conflicts -f -

# Alertmanager must show this token to the agent, so nothing else in the cluster can open incidents.
# It's made once, kept only in the cluster, and never printed.
webhook-token: ## Create the token Alertmanager sends to the agent, if it doesn't exist yet
	@set -e; for ns in sre monitoring; do \
		$(KUBECTL) create namespace $$ns --dry-run=client -o yaml | $(KUBECTL) apply -f - >/dev/null; \
	done
	@set -e; token=$$($(KUBECTL) get secret sre-webhook -n sre -o jsonpath='{.data.token}' 2>/dev/null | base64 -d); \
	[ -n "$$token" ] || token=$$(openssl rand -hex 32); \
	for ns in sre monitoring; do \
		printf 'token=%s\n' "$$token" \
		| $(KUBECTL) create secret generic sre-webhook -n $$ns --from-env-file=/dev/stdin --dry-run=client -o yaml \
		| $(KUBECTL) apply --server-side --force-conflicts -f - >/dev/null; \
	done
	@echo "The webhook token is in place in the sre and monitoring namespaces"

# A forward goes to one pod, and stops when that pod goes, as the database's does in the step 8 drill
# (docs/scale.md). Each forward is started again a second later, to whichever pod runs then.
connect: ## Forward the database, Prometheus and Alertmanager to this machine, until Ctrl+C
	@echo "Database on localhost:15432, Prometheus on 19090, Alertmanager on 19093. Press Ctrl+C to stop."
	@trap 'kill 0' INT TERM EXIT; \
	forward() { while true; do $(KUBECTL) port-forward -n $$1 svc/$$2 $$3; sleep 1; done; }; \
	forward sre postgres 15432:5432 & \
	forward monitoring monitoring-kube-prometheus-prometheus 19090:9090 & \
	forward monitoring monitoring-kube-prometheus-alertmanager 19093:9093 & \
	wait

test: ## Run the linter and tests (database tests need `make connect`, permission tests the cluster)
	uv run ruff check .
	uv run ruff format --check .
	uv run pytest -q

verify: ## Inject every failure and check its alert fires and clears (about 10 minutes)
	uv run faults verify

grafana: ## Open Grafana on localhost:3000
	@echo "User: admin"
	@echo "Password: $$($(KUBECTL) get secret monitoring-grafana -n monitoring -o jsonpath='{.data.admin-password}' | base64 -d)"
	$(KUBECTL) port-forward -n monitoring svc/monitoring-grafana 3000:80

prometheus: ## Open Prometheus on localhost:9090
	$(KUBECTL) port-forward -n monitoring svc/monitoring-kube-prometheus-prometheus 9090:9090

alertmanager: ## Open Alertmanager on localhost:9093
	$(KUBECTL) port-forward -n monitoring svc/monitoring-kube-prometheus-alertmanager 9093:9093

down: ## Delete the cluster (Colima keeps running; stop it with `colima stop`)
	kind delete cluster --name $(CLUSTER)

# The incidents the replay site shows (docs/release.md, step 2): one of each kind of failure, the rejected
# fix and the burst's false alarm. Each is read from the database `make connect` reaches.
REPLAY_INCIDENTS := 595 598 599 601 602 603 604 614

replay-incidents: ## Export the replay site's incidents from the database to replay/incidents (needs `make connect`)
	uv run sre export $(REPLAY_INCIDENTS)

replay: ## Open the replay site in the browser, from its files: no server, no network
	uv run python -c "import pathlib, webbrowser; webbrowser.open(pathlib.Path('replay/index.html').resolve().as_uri())"

benchmark: ## Write docs/benchmark.md and its charts from the saved results in evals/results
	uv run python -m evals.benchmark

video: ## Record the replay site's video, narrated and captioned, into build/video (needs Chrome, and `aws login --profile ai-sre` for the narration)
	uv run python -m video.record

# A second cluster, run by another team, whose alerts the central service investigates (docs/scale.md,
# step 10). It needs `make up` first, and `make connect` running to list it in the database.
second-cluster: agent-image ## Create cluster B (ai-sre-2): 3 copies of the app, monitoring and its own fixer
	CHART_VERSION=$(CHART_VERSION) deploy/local/second-cluster.sh

connect-b: ## Forward cluster B's Prometheus and Alertmanager to 39090 and 39093, until Ctrl+C
	@echo "Cluster B's Prometheus on localhost:39090, Alertmanager on 39093. Press Ctrl+C to stop."
	@trap 'kill 0' INT TERM EXIT; \
	forward() { while true; do kubectl --context kind-ai-sre-2 port-forward -n $$1 svc/$$2 $$3; sleep 1; done; }; \
	forward monitoring monitoring-kube-prometheus-prometheus 39090:9090 & \
	forward monitoring monitoring-kube-prometheus-alertmanager 39093:9093 & \
	wait

second-cluster-down: ## Delete cluster B, and the Secrets and port in cluster A that reach it
	kind delete cluster --name ai-sre-2
	$(KUBECTL) delete secret -n sre sre-clusters-investigator sre-clusters-worker --ignore-not-found
	$(KUBECTL) delete -f deploy/local/second-cluster/webhook-port.yaml --ignore-not-found

# AWS. Sign in first with `aws login --profile ai-sre`.
AWS_PROFILE_NAME := ai-sre
AWS_REGION_NAME  := ap-southeast-2
EKS_CLUSTER      := ai-sre
EKS_CONTEXT      := eks-ai-sre
TF               := terraform -chdir=deploy/aws/platform
TF_REGISTRY      := terraform -chdir=deploy/aws/registry
# The cluster's API takes requests from the internet only from this machine's current address.
TF_VARS           = -var 'api_allowed_cidrs=["$(shell curl -fsS --max-time 10 https://checkip.amazonaws.com)/32"]'

# Connects one Terraform folder to the state bucket in the signed-in account.
define tf_init
@account=$$(aws sts get-caller-identity --profile $(AWS_PROFILE_NAME) --query Account --output text) \
	|| { echo "Sign in first: aws login --profile $(AWS_PROFILE_NAME)"; exit 1; }; \
terraform -chdir=$(1) init -input=false -reconfigure \
	-backend-config="bucket=ai-sre-tfstate-$$account" -backend-config="profile=$(AWS_PROFILE_NAME)" >/dev/null \
	&& echo "Terraform ($(1)) is using the state bucket in the signed-in account"
endef

aws-bootstrap: ## Create the S3 bucket for Terraform's state, once per AWS account (asks before creating)
	terraform -chdir=deploy/aws/bootstrap init -input=false
	terraform -chdir=deploy/aws/bootstrap apply

aws-registry: ## Create the image registry, once per AWS account (asks first; storage 2 to 3 US cents a month)
	$(call tf_init,deploy/aws/registry)
	$(TF_REGISTRY) apply

aws-images: ## Build the images for ARM and upload the ones the registry doesn't have yet
	AWS_PROFILE_NAME=$(AWS_PROFILE_NAME) AWS_REGION_NAME=$(AWS_REGION_NAME) deploy/aws/push-images.sh

aws-init: ## Connect Terraform to its state bucket in the signed-in account (the targets below run it)
	$(call tf_init,deploy/aws/platform)

aws-plan: aws-init ## Show what `make aws-up` would change, without changing anything
	$(TF) plan $(TF_VARS)

aws-up: aws-init ## Create or update the network, cluster and database on AWS (asks first; about 37 US cents an hour)
	$(TF) apply $(TF_VARS)
	@current=$$(kubectl config current-context 2>/dev/null); \
	aws eks update-kubeconfig --name $(EKS_CLUSTER) --region $(AWS_REGION_NAME) --profile $(AWS_PROFILE_NAME) \
		--alias $(EKS_CONTEXT) >/dev/null; \
	if [ -n "$$current" ]; then kubectl config use-context "$$current" >/dev/null; fi; \
	echo "kubectl context '$(EKS_CONTEXT)' is ready. Your current context is unchanged."

# Monitoring and KEDA are installed exactly as locally, then the rest from deploy/aws/kubernetes.
aws-deploy: aws-init ## Deploy monitoring, KEDA, the app, the agent and the fixer onto EKS (after aws-up and aws-images)
	$(MAKE) --no-print-directory monitoring CONTEXT=$(EKS_CONTEXT)
	$(MAKE) --no-print-directory keda CONTEXT=$(EKS_CONTEXT)
	AWS_PROFILE_NAME=$(AWS_PROFILE_NAME) AWS_REGION_NAME=$(AWS_REGION_NAME) EKS_CONTEXT=$(EKS_CONTEXT) \
		deploy/aws/deploy.sh

aws-connect: ## Forward EKS's database, Prometheus and Alertmanager here, until Ctrl+C; then `source .eks/env`
	@AWS_PROFILE_NAME=$(AWS_PROFILE_NAME) AWS_REGION_NAME=$(AWS_REGION_NAME) deploy/aws/connect.sh

# The agent's disruption budget is deleted first, after "yes", so the last node doesn't wait for it.
aws-down: aws-init ## Delete everything `make aws-up` made (shows it and asks first). The state bucket and the registry stay.
	EKS_CONTEXT=$(EKS_CONTEXT) deploy/aws/down.sh $(TF_VARS)
	@cluster=$$(kubectl config view -o jsonpath='{.contexts[?(@.name=="$(EKS_CONTEXT)")].context.cluster}'); \
	user=$$(kubectl config view -o jsonpath='{.contexts[?(@.name=="$(EKS_CONTEXT)")].context.user}'); \
	if [ -n "$$cluster" ]; then \
		kubectl config delete-context $(EKS_CONTEXT) >/dev/null; \
		kubectl config delete-cluster "$$cluster" >/dev/null; \
		kubectl config delete-user "$$user" >/dev/null; \
		echo "Removed kubectl context '$(EKS_CONTEXT)'"; \
	fi
