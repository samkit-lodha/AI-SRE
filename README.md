# AI SRE Platform

An AI agent that responds to Kubernetes alerts: it triages the alert, investigates the cause, fixes the problem and checks that the fix worked.

> **Status:** Phase 1 is done. A local cluster runs a sample app, and four failures can be injected on demand. The agent runs in the cluster and diagnoses alerts on its own, usually within 30 seconds; it can't fix anything yet. In the last test it named the right cause for all 12 alerts (see `docs/build-log.md`).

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
| Platform | AWS, Kubernetes on EKS |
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
```

See [local setup](docs/local-setup.md) for requirements.

## Documentation

**New here? Start with the [guided tour](docs/guide.md).** It explains what has been built, in plain language, and follows real alerts from the moment something breaks to the agent's diagnosis, with diagrams.

- [Scope](docs/scope.md): what the MVP includes, what it leaves out, and the build phases
- [Architecture](docs/architecture.md): the v0 diagram
- [Decisions](docs/decisions.md): what was chosen, what was rejected and why
- [Local setup](docs/local-setup.md): how to run everything on one machine
- [Build log](docs/build-log.md): results, numbers and surprises from each phase
