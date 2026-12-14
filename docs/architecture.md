# Architecture (v0)

> **Version:** v0, drawn before the build. Update it at the end of each phase.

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

## Design rules

- **Separate permissions.** Agent workers have read-only access to the cluster. Only the action runner can make changes, and it accepts only a fixed list of actions.
- **Logs and alerts are untrusted input.** They can contain text that tries to steer the model, so limits are enforced in code and Kubernetes permissions, not only in prompts.
- **Waiting doesn't hold a worker.** While a fix awaits approval, the agent's state is saved in Postgres and the worker is released.
- **Repeat delivery is safe.** SQS standard queues can deliver a message more than once, so processing the same alert twice must not create a second incident or repeat a fix.
