# AI SRE Platform

An AI agent that responds to Kubernetes alerts: it triages the alert, investigates the cause, fixes the problem and checks that the fix worked.

> **Status:** Phases 0 to 3 are done (17 December 2026). The system runs on a laptop and on AWS. The agent diagnoses an alert and proposes one fix in about 20 seconds. After a person approves it, the fixer applies it and the agent checks that it worked. In the last full test of 17 cases, it named the right cause and fix for all 16 failures, and left a false alarm alone. Every approved fix was verified, and nothing changed without approval (see `docs/build-log.md`).
>
> Phase 3 moved it to AWS. The network, a Kubernetes cluster on EKS and a private PostgreSQL database on RDS can be created with one command and deleted with another, all written in Terraform. The app's images are in a registry on AWS. The agent and the fixer each have their own AWS identity, with no database passwords, and may touch only the database tables they need. A second command puts the whole system on the cluster, and on EKS an alert travels from monitoring through an SQS queue to the agent. A person approves a fix in the cluster itself, under the name Kubernetes knows them by, and the fixer applies only fixes approved that way. On EKS, the full 17-case test matched the Mac's: the right cause and fix for all 16 failures, every approved fix verified, and every change to the app accounted for. AWS hasn't enabled Bedrock on the new account, so the agent calls its models in the old one, with a key that can call only those two models ([Running on AWS](docs/aws.md)).

## The problem

When an alert fires, an on-call engineer usually starts with the same steps: check what changed, read logs, compare metrics, look at recent events, and recall whether this has happened before. That work is repetitive, often happens at night, and delays the fix.

## What this does

The agent does that first pass and shows its evidence. An engineer gets a probable cause and a proposed fix, rather than a bare alert.

## Core flow

**Alert → Triage → Investigate → Fix → Verify**

1. **Alert:** an alert arrives from monitoring and is queued.
2. **Triage:** the agent sets severity, drops duplicates and decides whether to investigate.
3. **Investigate:** it gathers metrics, logs, events and recent changes, then looks for similar past incidents.
4. **Fix:** it proposes a specific action. Anything that changes the cluster needs human approval.
5. **Verify:** it checks that the original symptom has cleared. If it hasn't, the incident goes to a person.

## Stack

| Area | Choice |
| --- | --- |
| Agent orchestration | LangGraph |
| Platform | AWS, Kubernetes on EKS, built with Terraform |
| Language models | Amazon Bedrock |
| State and incident memory | Postgres with pgvector |
| Queue and worker scaling | SQS and KEDA |

The reasons are in the [decisions file](docs/decisions.md).

## Try it

```sh
make up                          # create the local environment
uv run faults inject bad-deploy  # break the sample app
uv run faults alerts             # see the alert fire
uv run sre show                  # see the agent's diagnosis (needs `make connect`)
uv run sre pending               # see the fix it proposes, then approve or reject it
uv run sre changes               # see what the fixer did with each approved fix
uv run sre memory                # see the past incidents the agent remembers
uv run faults reset              # restore it
uv run evals                     # the full test suite: 17 cases, about 4 hours
```

See [local setup](docs/local-setup.md) for requirements.

On AWS, after signing in with `aws login --profile ai-sre`:

```sh
make aws-bootstrap  # once per account: the bucket that holds Terraform's record
make aws-registry   # once per account: the image registry
make aws-images     # build the images and upload the new ones
make aws-up         # create the network, the EKS cluster and the database (about 11 minutes, about $0.37 an hour)
make aws-deploy     # put monitoring, the app, the agent and the fixer on the cluster (about 4 minutes)
make aws-connect    # in a second terminal: a tunnel to the database, and the monitoring ports
source .eks/env     # then the commands above work against EKS
make aws-down       # delete it all again (5 to 9 minutes); the bucket and the registry stay
```

## Documentation

**New here? Start with the [guided tour](docs/guide.md).** It explains what has been built, in plain language, and follows a real incident from the moment something breaks to the diagnosis, the approved fix and the check that it worked, with diagrams.

- [Scope](docs/scope.md): what the MVP includes, what it leaves out, and the build phases
- [Architecture](docs/architecture.md): the target design, and what is built so far, on AWS and on a laptop (v3)
- [Decisions](docs/decisions.md): what was chosen, what was rejected and why
- [Local setup](docs/local-setup.md): how to run everything on one machine
- [Running on AWS](docs/aws.md): the AWS account, the network, the cluster, the database, the identities, the queue, the image registry, deploying the programs, approving with a real identity, calling the models, testing on EKS from the Mac, what it costs, and what went wrong
- [Build log](docs/build-log.md): results, numbers and surprises from each phase
