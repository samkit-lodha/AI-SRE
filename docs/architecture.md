# Architecture (v2)

> **Version:** v2, after Phase 2 (16 December 2026). The first two diagrams are the target, drawn before the build. "Built so far" shows what exists. Update it at the end of each phase.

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

After Phase 2, every box in this flow exists and has been tested end to end, locally.

## Built so far

Everything runs in a local kind cluster. Postgres stands in for SQS, there is one worker, and approvals happen in a terminal. The "action runner" of the target is the **fixer**, a separate program with its own identity.

```mermaid
flowchart LR
    subgraph cluster["Local kind cluster"]
        app["shop<br/>sample app, 2 pods"]
        mon["Prometheus and<br/>Alertmanager"]
        subgraph sre["sre namespace"]
            agent["sre-agent<br/>webhook, worker thread,<br/>verifier thread"]
            fixer["sre-fixer<br/>applies approved fixes"]
            pg[("Postgres + pgvector<br/>incidents, queue, approvals,<br/>fixes, verifications, memories,<br/>LangGraph saved state")]
        end
    end
    bedrock["Amazon Bedrock<br/>gpt-oss-120b<br/>Titan Text Embeddings V2"]
    person(["Engineer's terminal<br/>sre pending / approve / reject / pause"])

    app --> mon
    mon -->|"alert webhook,<br/>with a token"| agent
    agent -->|"what is still firing,<br/>every minute"| mon
    agent <--> pg
    agent -->|"read only<br/>(sre/investigator)"| app
    agent -->|fixed queries| mon
    agent <-->|"diagnosis, proposal,<br/>symptom embedding"| bedrock
    person <-->|decisions| pg
    pg -->|approved fixes| fixer
    fixer -->|"patch deployments in shop<br/>(sre/fixer)"| app
```

### Processes

| Process | Runs as | Does | Can change the cluster? |
| --- | --- | --- | --- |
| Webhook (`sre-agent`) | `sre/investigator` | Checks the Alertmanager token, groups alerts into incidents, and queues work, all in one transaction | No |
| Worker thread (`sre-agent`) | `sre/investigator` | Runs one investigation at a time through the LangGraph graph below, critical ones first. Carries on paused investigations once a decision is recorded. Every minute asks Alertmanager what still fires, clears the rest, skips queued work whose alert cleared, and closes proposals that expired or whose alert cleared | No |
| Verifier thread (`sre-agent`) | `sre/investigator` | After each applied fix, checks every 15 s for up to 5 minutes and records a verdict. A judged outcome becomes a memory in the same transaction | No |
| Fixer (`sre-fixer`) | `sre/fixer` | Takes approved fixes from Postgres, checks each one again, runs a dry run, then sends one JSON patch | Yes: patch deployments in `shop`, nothing else |
| `sre` command line | the engineer's login | Lists, approves, rejects, pauses, shows what changed and what is remembered | No, it only writes decisions |

The fixer gets no Bedrock key and no webhook token. The agent gets no permission to change anything. 28 tests ask the cluster what each identity may do.

### The investigation graph

```mermaid
flowchart LR
    start(["START"]) --> gather["gather<br/>first checks by code,<br/>then similar past incidents"]
    gather --> think["think<br/>model call"]
    think --> act["act<br/>run the tools asked for,<br/>check any submitted diagnosis"]
    act -->|"more to do"| think
    act -->|"diagnosed"| propose["propose<br/>separate short model call,<br/>checked and described by code"]
    act -->|"inconclusive, or 3rd answer refused"| e1(["END"])
    propose -->|"a fix"| decide["decide<br/>interrupt: state saved in Postgres,<br/>worker released"]
    propose -->|"no fix in the rules"| e2(["END<br/>for a person"])
    decide -->|"approved, rejected,<br/>expired or cancelled"| e3(["END"])
```

- `gather` runs 7 checks for every alert, plus 4 for slow responses (connection pool use and wait, CPU, ready pods) and 1 for out of memory or a crash loop. It then describes the symptom, embeds it with Titan, and adds up to 3 memories with similarity of at least 0.70 as hints M1 to M3.
- `act` checks every quote in a submitted diagnosis against the tool result it cites (decision 11). Memory hints have no tool result ID, so they can't be quoted.
- `propose` sees the alert, the diagnosis and the service as Kubernetes shows it now. Code checks the limits and writes the description a person approves (decision 16).
- `decide` pauses at a LangGraph `interrupt`. The Postgres checkpointer saves the state when the graph stops, and it is deleted once the investigation carries on (decision 15).
- The fixer and the verifier are not graph steps. They read and write Postgres rows, so neither holds the worker (decisions 18 and 19).

### Data

| Table | Holds |
| --- | --- |
| `incidents`, `alerts` | One incident per alert name on one service, with every alert grouped into it |
| `investigations` | The queue and each investigation's result: diagnosis, quotes, problems, cost, symptom, embedding and the memories shown |
| `tool_calls` | Every tool call with its full result, numbered E1, E2 and on |
| `approvals` | Each proposal, its 30-minute deadline, the decision, who made it and when |
| `pauses` | Every use of the stop switch, with who started and ended it |
| `fixes` | One row per approved fix, written before anything is sent: the patch, the service before and after, the outcome, the identity Kubernetes reported |
| `verifications` | Every check after a fix, with what it saw, and the verdict |
| `memories` | Judged outcomes, with the symptom's embedding (`vector(1024)`). Forgotten ones are kept, marked |
| LangGraph's 4 tables | The saved state of investigations paused for a decision. Empty when nothing is pending |

### One fix, across the processes

```mermaid
sequenceDiagram
    participant W as Worker
    participant D as Postgres
    participant P as Person
    participant F as Fixer
    participant K as Kubernetes
    participant V as Verifier

    W->>D: proposal, then pause (state saved)
    P->>D: sre approve N (typed "yes")
    W->>D: carry on, end the investigation, delete saved state
    F->>D: claim the fix (one row, before sending)
    F->>F: check it again: approved in time, not paused,<br/>alert firing, unchanged, within limits, same wording
    F->>K: dry run, then JSON patch with a version test
    F->>D: record applied, before and after
    V->>D: watch the fix
    loop every 15 s, up to 5 min
        V->>V: alert condition? rollout done? traffic?
    end
    V->>D: verdict, and the memory, in one transaction
```

## Design rules

- **Separate permissions.** Agent workers have read-only access to the cluster. Only the fixer can make changes, and it accepts only three actions within fixed limits: roll back to an earlier revision, raise the memory limit up to 512Mi, or scale between 2 and 6 pods.
- **Logs, alerts and memories are untrusted input.** They can contain text that tries to steer the model. The Phase 2 test showed text from a log can reach memory, so limits are enforced in code and Kubernetes permissions, not only in prompts.
- **Waiting doesn't hold a worker.** While a fix awaits approval, the agent's state is saved in Postgres and the worker is released.
- **Repeat delivery is safe.** SQS standard queues can deliver a message more than once, so processing the same alert twice must not create a second incident or repeat a fix. Today the database enforces both: one open incident per alert and service, and one `fixes` row per approved fix.
- **Every change can be traced.** Each fix has a row with its patch and the identity Kubernetes reported, and the test suite matches every change Kubernetes recorded against those rows (decision 21).
