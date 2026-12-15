# Architecture (v1)

> **Version:** v1, after Phase 1. The first two diagrams are the target, drawn before the build. "Built so far" shows what exists. Update it at the end of each phase.

Alerts go through a queue to agent workers. Workers can read cluster data freely, but can only change the cluster after a person approves.

```mermaid
flowchart LR
    subgraph cluster["Kubernetes cluster (EKS)"]
        app["Sample app"]
        mon["Monitoring<br/>metrics, logs, alerts"]
        intake["Alert intake"]
        worker["Agent workers<br/>(LangGraph)"]
        exec["Action runner<br/>allowed actions only"]
        keda["KEDA"]
    end

    queue["SQS"]
    db[("Postgres + pgvector<br/>state, incident memory")]
    llm["Amazon Bedrock"]
    human(["On-call engineer"])

    app --> mon
    mon -->|alert| intake
    intake --> queue
    queue --> worker
    queue -.->|queue depth| keda
    keda -.->|scales| worker
    worker -->|read only| mon
    worker <--> db
    worker <--> llm
    worker -->|proposed fix| human
    human -->|approved| exec
    exec -->|change| app
```

## Agent flow

```mermaid
flowchart LR
    triage["Triage"] --> investigate["Investigate"]
    triage -->|duplicate or noise| closed(["Closed"])
    investigate --> propose["Propose fix"]
    investigate -->|no clear cause| person(["Hand to a person"])
    propose --> approval{"Approved?"}
    approval -->|yes| apply["Apply fix"]
    approval -->|no| person
    apply --> verify{"Symptom cleared?"}
    verify -->|yes| resolved(["Resolved"])
    verify -->|no| person
```

## Built so far

After Phase 1, everything runs in a local kind cluster. Postgres stands in for SQS, there is one worker, and the agent diagnoses but doesn't fix.

```mermaid
flowchart LR
    subgraph cluster["Local kind cluster"]
        app["Sample app (shop)"]
        mon["Prometheus and<br/>Alertmanager"]
        agent["sre-agent<br/>webhook + one worker"]
        pg[("Postgres<br/>incidents, queue, tool calls")]
    end
    llm["Amazon Bedrock<br/>gpt-oss-120b"]

    app --> mon
    mon -->|alert webhook| agent
    agent <--> pg
    agent -->|read only, shop namespace| app
    agent -->|fixed queries| mon
    agent <--> llm
```

The agent first makes seven fixed calls (deployment, rollout history, pods and events, traffic, errors, latency, error logs). The model may then ask for more with five read-only tools, and must submit a diagnosis with quotes that code checks against the tool results. See decisions 9 to 13.

## Design rules

- **Separate permissions.** Agent workers have read-only access to the cluster. Only the action runner can make changes, and it accepts only a fixed list of actions.
- **Logs and alerts are untrusted input.** They can contain text that tries to steer the model, so limits are enforced in code and Kubernetes permissions, not only in prompts.
- **Waiting doesn't hold a worker.** While a fix awaits approval, the agent's state is saved in Postgres and the worker is released.
- **Repeat delivery is safe.** SQS standard queues can deliver a message more than once, so processing the same alert twice must not create a second incident or repeat a fix.
