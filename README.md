# AI SRE Platform

An AI agent that responds to Kubernetes alerts: it triages the alert, investigates the cause, fixes the problem and checks that the fix worked.

> **Status:** Phases 0 to 4 are done (19 December 2026). The system runs on a laptop and on AWS. The agent diagnoses an alert and proposes one fix in about 20 seconds. After a person approves it, the fixer applies it and the agent checks that it worked. In the last full test of 17 cases, it named the right cause and fix for all 16 failures, and left a false alarm alone. Every approved fix was verified, and nothing changed without approval (see `docs/build-log.md`).
>
> Phase 3 moved it to AWS. The network, a Kubernetes cluster on EKS and a private PostgreSQL database on RDS can be created with one command and deleted with another, all written in Terraform. The app's images are in a registry on AWS. Each program that needs AWS has its own AWS identity, with no database passwords, and may touch only the database tables it needs. A second command puts the whole system on the cluster, and on EKS an alert travels from monitoring through an SQS queue to the agent. A person approves a fix in the cluster itself, under the name Kubernetes knows them by, and the fixer applies only fixes approved that way. On EKS, the full 17-case test matched the Mac's: the right cause and fix for all 16 failures, every approved fix verified, and every change to the app accounted for. AWS hasn't enabled Bedrock on the new account, so the agent calls its models in the old one, with a key that can call only the agent's models, in one region ([Running on AWS](docs/aws.md)).
>
> Phase 4 made it keep up when many alerts come at once. Investigations run in worker pods of their own, the only ones holding the model key, and KEDA runs 1 to 4 of them, from the work waiting. Every alert about one service joins one incident, so a burst of 40 alerts on 10 services gives 10 investigations, not 40. On EKS that burst was answered within 87 seconds, half the alerts within 18, for about 1 cent of model calls. The agent runs as two copies: when one went, the other took over within 6 seconds, and when the database was rebooted, work resumed 0.3 seconds after it was back. Nothing was lost or answered twice in any test. One central agent can now look after several clusters, each with its own team, approvers and fixer, and can read every cluster but change none. A Grafana dashboard and six alerts watch the agent itself. Phase 4 cost about $1.41 ([Handling alert storms](docs/scale.md)). What running it for real would take and cost is in [Running it for real](docs/running-for-real.md).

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
| Queue and worker scaling | SQS on AWS, and KEDA, which reads the work waiting from Prometheus |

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
uv run sre export 1              # write one investigation's whole record to a file, names masked
make replay                      # watch recorded incidents played back in the browser, no server needed
make benchmark                   # rewrite the results page and its charts from the saved results
uv run faults reset              # restore it
uv run loadtest setup            # 10 copies of the app, for the load tests
uv run loadtest burst            # 40 false alarms within a minute, each followed to its answer
uv run loadtest faults           # three real faults at once
make grafana                     # the dashboard that shows a burst as it happens
uv run evals                     # the full test suite: 17 cases, about 4 hours
```

See [local setup](docs/local-setup.md) for requirements.

On AWS, after signing in with `aws login --profile ai-sre`:

```sh
make aws-bootstrap  # once per account: the bucket that holds Terraform's record
make aws-registry   # once per account: the image registry
make aws-images     # build the images and upload the new ones
make aws-up         # create the network, the EKS cluster and the database (about 11 minutes, about $0.37 an hour)
make aws-deploy     # put monitoring, KEDA, the app, the agent, its workers and the fixer on the cluster (about 4 minutes)
make aws-connect    # in a second terminal: a tunnel to the database, and the monitoring ports
source .eks/env     # then the commands above work against EKS
make aws-down       # delete it all again (6 to 11 minutes); the bucket and the registry stay
```

## Documentation

**New here? Start with the [guided tour](docs/guide.md).** It explains what has been built, in plain language, and follows a real incident from the moment something breaks to the diagnosis, the approved fix and the check that it worked, with diagrams.

- [Scope](docs/scope.md): what the MVP includes, what it leaves out, and the build phases
- [Architecture](docs/architecture.md): the target design, and what is built so far, on AWS and on a laptop (v4)
- [Decisions](docs/decisions.md): what was chosen, what was rejected and why
- [Local setup](docs/local-setup.md): how to run everything on one machine
- [Running on AWS](docs/aws.md): the AWS account, the network, the cluster, the database, the identities, the queue, the image registry, deploying the programs, approving with a real identity, calling the models, testing on EKS from the Mac, what it costs, and what went wrong
- [Handling alert storms](docs/scale.md): Phase 4's plan, every step's tests and results, and Phase 4 in numbers
- [Running it for real](docs/running-for-real.md): sizes and monthly costs for 1, 10 and 50 clusters, when each part left out would be needed, and what to test on AWS first
- [How it was tested, and the results](docs/benchmark.md): the test suite and every run of it, the models compared, bursts of alerts, failures on purpose, costs and the limits of the testing, with every number taken from the saved results
- [Releasing it](docs/release.md): Phase 5's plan, from the release check to publishing, and each step's results
- [Build log](docs/build-log.md): results, numbers and surprises from each phase
