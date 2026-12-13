# Decisions

Each entry records what was chosen, what was rejected and why. When a decision changes, add a new entry and mark the old one "Superseded by" with the new number. Don't rewrite old entries.

| # | Decision | Status |
| --- | --- | --- |
| 1 | LangGraph for agent orchestration | Accepted, reasons to confirm |
| 2 | AWS and EKS as the platform | Accepted, reasons to confirm |
| 3 | Postgres with pgvector for state and memory | Accepted, reasons to confirm |
| 4 | SQS and KEDA for queueing and scaling | Accepted, reasons to confirm |
| 5 | Human approval for every cluster change | Proposed |
| 6 | kind on Colima for local development | Accepted |
| 7 | Injected failures have real causes | Accepted |

"Reasons to confirm" means the choice is made, but the reasoning was drafted afterwards and needs checking by the project owner.

## 1. LangGraph for agent orchestration

- **Date:** 2026-12-13
- **Chosen:** LangGraph.
- **Rejected:** a hand-written agent loop; a single prompt with tools.
- **Why:** the flow has fixed stages, branches and a pause for approval. LangGraph supports these directly and can save state between steps.
- **Cost:** a framework to learn and keep up to date. Tools and business logic should stay in plain Python so they can be tested without it.

## 2. AWS and EKS as the platform

- **Date:** 2026-12-13
- **Chosen:** Kubernetes on AWS EKS, with a local cluster for development.
- **Rejected:** ECS or Lambda; a local cluster only.
- **Why:** the agent diagnoses Kubernetes failures, so it needs a real cluster to work on. EKS also shows production deployment skills.
- **Cost:** EKS costs money while idle. The stack must be easy to destroy, and Phases 0–2 run locally.

## 3. Postgres with pgvector for state and memory

- **Date:** 2026-12-13
- **Chosen:** one Postgres database for agent state, incident records and similarity search.
- **Rejected:** a separate vector database such as Pinecone or Qdrant.
- **Why:** incident history will be small, so one database is enough. It is also simpler to run, and incident records and embeddings can be queried together.
- **Cost:** a dedicated vector store may be faster at very large scale, which is outside the MVP.

## 4. SQS and KEDA for queueing and scaling

- **Date:** 2026-12-13
- **Chosen:** SQS between alert intake and agent workers, with KEDA scaling workers on queue depth.
- **Rejected:** direct calls from intake to the agent; Kafka; scaling on CPU.
- **Why:** a queue absorbs alert bursts and survives worker restarts. Workers spend most of their time waiting on model calls, so CPU is a poor scaling signal.
- **Cost:** messages can arrive more than once, so processing must be safe to repeat. Local development needs a stand-in for SQS.

## 5. Human approval for every cluster change

- **Date:** 2026-12-13
- **Proposed:** the agent investigates on its own, but a person approves every change. Fixes come from a fixed list of allowed actions.
- **Alternatives:** fully automatic fixes; recommendations only, with no ability to act.
- **Why:** a wrong fix can make an outage worse. Approval limits that risk while still showing the full flow from alert to verified fix.
- **Cost:** recovery time depends on how quickly someone responds. Automatic approval for low-risk actions could follow once eval results support it.

## 6. kind on Colima for local development

- **Date:** 2026-12-13
- **Chosen:** a single-node kind cluster, running on the Colima container runtime.
- **Rejected:** Docker Desktop; minikube; k3d.
- **Why:** kind runs standard Kubernetes, so manifests should carry over to EKS with few changes. Colima is open source and fully scriptable, so one command can build the environment.
- **Cost:** one node can't show node failures or cluster autoscaling. Those wait for EKS.

## 7. Injected failures have real causes

- **Date:** 2026-12-13
- **Chosen:** each failure is an ordinary change that went wrong, such as a buggy release or an invalid config value.
- **Rejected:** a switch in the app that returns errors on demand; a chaos tool such as Chaos Mesh.
- **Why:** the agent must find evidence that a real incident would leave, such as stack traces and rollout history. A failure switch would give the answer away.
- **Cost:** each new failure type takes more work to build.
