# Architecture (v3)

> **Version:** v3, after Phase 3 (17 December 2026). The first two diagrams are the target, drawn before the build. "Built so far" shows what exists, on AWS and on the Mac. Update it at the end of each phase.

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

After Phase 3, every box in the target exists except KEDA, which comes with Phase 4. The flow has been tested end to end on the Mac and on EKS, with the same 17 cases and the same results.

## Built so far

The same programs run in two places: on **EKS in AWS**, created for a working session and deleted after it, and in a **local kind cluster** on the Mac. The "action runner" of the target is the **fixer**, a separate program with its own identity. There is one worker.

> **Changing in Phase 4.** This section shows the end of Phase 3, and is redrawn at the end of Phase 4. Since then, on the `phase-4` branch:
> - the worker runs in pods of its own (`sre-worker`), as many as KEDA decides (steps 3 and 5);
> - an incident is one service (step 7);
> - the agent's pod runs as two copies (step 8). The webhook works in both. The decisions thread, the verifier and the housekeeping each work in one copy at a time, the one holding that part's Postgres lock, and the other copy takes over within seconds if it goes (decision 43);
> - one central agent looks after more than one cluster (step 10, decision 45). Each cluster has its own webhook token, team and hourly cap, and every record says which cluster it is about. The agent reads each other cluster with that cluster's read-only tokens, and posts its proposals there. **The fixer no longer touches the database:** in every cluster, its own fixer reads the Proposal and the person's Decision from the cluster, and writes what it did as a Fix object, which the agent copies into the `fixes` table. A decision counts only in its own cluster, pauses are per cluster, memories are per team, and the worker takes critical alerts first, then the team with the fewest investigations running.
> - all of this runs on EKS (step 11). `make aws-deploy` installs KEDA. The agent's pods and the workers each have an AWS role of their own, and the fixer has none. The agent's two copies run on different nodes, by a rule (decision 46). Emptying the active copy's node, and rebooting the database on RDS, lost nothing.
>
> See [Handling alert storms](scale.md), sections 16 to 25.

### On AWS

```mermaid
flowchart LR
    subgraph aws["AWS account, Sydney"]
        subgraph eks["EKS cluster, 2 ARM nodes"]
            app["shop<br/>sample app, 2 pods"]
            mon["Prometheus and<br/>Alertmanager"]
            subgraph sre["sre namespace"]
                agent["sre-agent<br/>intake, relay, worker,<br/>decisions and verifier threads<br/>AWS role ai-sre-agent"]
                fixer["sre-fixer<br/>applies approved fixes<br/>AWS role ai-sre-fixer"]
                objects["Proposals and Decisions<br/>Kubernetes objects,<br/>checked by an admission policy"]
            end
        end
        rds[("RDS PostgreSQL + pgvector<br/>private, IAM sign-in,<br/>one user per program")]
        sqs["SQS queue<br/>and dead-letter queue"]
        ecr[("ECR<br/>images, kept<br/>between sessions")]
    end
    bedrock["Amazon Bedrock, old account<br/>gpt-oss-120b, Titan embeddings<br/>through a key for those two models"]
    person(["Engineer's terminal<br/>sre pending / approve / reject / pause,<br/>signed in to EKS with their IAM identity"])

    app --> mon
    mon -->|"alert webhook,<br/>with a token"| agent
    agent <-->|"as sre_agent"| rds
    agent -->|"relay: a doorbell<br/>per investigation"| sqs
    sqs -->|"worker wakes"| agent
    agent -->|"read only<br/>(sre/investigator)"| app
    agent -->|fixed queries| mon
    agent <-->|"diagnosis, proposal,<br/>symptom embedding"| bedrock
    person -->|"sees proposals,<br/>makes decisions"| objects
    agent <-->|"posts proposals,<br/>records decisions"| objects
    fixer <-->|"as sre_fixer:<br/>approved fixes"| rds
    fixer -->|"finds the person's<br/>approval"| objects
    fixer -->|"patch deployments in shop<br/>(sre/fixer)"| app
    eks -.->|pulls images| ecr
```

- **Each program has its own AWS role,** given to its pod through EKS Pod Identity, and no stored AWS keys. The agent's role may sign in to the database as `sre_agent` and use the queue. The fixer's may only sign in as `sre_fixer` (decision 28).
- **The database has no passwords for the programs.** Each signs in with a 15-minute IAM token, over TLS with the server's certificate checked, and has rights on only the tables it needs (decision 30). Migrations run in a setup job, as the administrator, before the programs start.
- **The queue is a doorbell.** Postgres is still the record of what needs doing. The relay sends one message per saved investigation, and the worker then takes the most urgent waiting one from the database, so a lost or repeated message can't lose work or do it twice (decisions 29 and 31).
- **The models are reached with a key,** because Bedrock is blocked in the new account. The key belongs to the project's old account and can call only the two models (decision 33). It is the one exception to "no stored keys".
- **Nothing in the platform is kept.** `make aws-up` creates the network, cluster, database, queue and roles, and `make aws-down` deletes them, about 37 cents an hour while it runs. Only Terraform's state bucket and the image registry stay (decisions 24 and 26).

### On the Mac

Everything runs in a local kind cluster, with Postgres in the cluster and one password. The worker checks Postgres every 2 seconds instead of waiting on a queue, and the programs reach Bedrock with the same key. A person decides in the same way, signed in to the local cluster. The same commands drive both clusters: `SRE_KUBE_CONTEXT` picks EKS, and `make aws-connect` opens a tunnel from the Mac to the private database (decision 34).

```mermaid
flowchart LR
    subgraph cluster["Local kind cluster"]
        app["shop<br/>sample app, 2 pods"]
        mon["Prometheus and<br/>Alertmanager"]
        subgraph sre["sre namespace"]
            agent["sre-agent<br/>intake, worker, decisions<br/>and verifier threads"]
            fixer["sre-fixer<br/>applies approved fixes"]
            pg[("Postgres + pgvector<br/>incidents, queue, approvals,<br/>decisions, fixes, verifications,<br/>memories, LangGraph saved state")]
            objects["Proposals and Decisions"]
        end
    end
    bedrock["Amazon Bedrock<br/>through the same key"]
    person(["Engineer's terminal,<br/>signed in to the cluster as themselves"])

    app --> mon
    mon -->|"alert webhook,<br/>with a token"| agent
    agent <--> pg
    agent -->|"read only"| app
    agent <--> bedrock
    person --> objects
    agent <--> objects
    pg -->|approved fixes| fixer
    fixer --> objects
    fixer -->|"patch deployments in shop"| app
```

### Processes

| Process | Runs as | Does | Can change the cluster? |
| --- | --- | --- | --- |
| Webhook (`sre-agent`) | `sre/investigator` | Checks the Alertmanager token, groups alerts into incidents, and queues work, all in one transaction | No |
| Relay thread (`sre-agent`, on AWS) | `sre/investigator`, AWS role `ai-sre-agent` | Every 2 s: marks queued work that has no message as sent, then sends one SQS message for each | No |
| Decisions thread (`sre-agent`) | `sre/investigator` | Every 2 s: carries out each new Decision once and records it, answers in its status, and keeps the Proposals in step with the fixes waiting. Deletes answered Decisions after a day | No. It may answer decisions and post proposals, not make decisions |
| Worker thread (`sre-agent`) | `sre/investigator` | Waits on SQS on AWS, or checks Postgres every 2 s on the Mac. Runs one investigation at a time through the LangGraph graph below, critical ones first. Carries on paused investigations once a decision is recorded. Every minute asks Alertmanager what still fires, clears the rest, skips queued work whose alert cleared, and closes proposals that expired or whose alert cleared | No |
| Verifier thread (`sre-agent`) | `sre/investigator` | After each applied fix, checks every 15 s for up to 5 minutes and records a verdict. A judged outcome becomes a memory in the same transaction | No |
| Fixer (`sre-fixer`) | `sre/fixer` | Takes approved fixes from Postgres, finds the person's approval of exactly that fix in the cluster, checks each one again, runs a dry run, then sends one JSON patch | Yes: patch deployments in `shop`, and read decisions, nothing else |
| `sre` command line | the engineer's own Kubernetes sign-in: their IAM identity on EKS | Lists proposals, makes decisions (approve, reject, pause, unpause, forget), shows what changed and what is remembered | No, it only makes Decision objects, which the `sre-approver` role allows |

The fixer gets no Bedrock key, no webhook token and no Bedrock rights. The agent gets no permission to change anything. 60 tests ask the cluster what each identity and an approver may do, and what the admission policy refuses, and every database right was tried on RDS from each program's own pod.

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
| `incidents`, `alerts` | One incident per service, with every alert about it grouped into it (decision 42). With grouping off, one per alert name on one service, as before Phase 4, step 7 |
| `investigations` | The queue and each investigation's result: the alerts it read, diagnosis, quotes, problems, cost, symptom, embedding and the memories shown |
| `tool_calls` | Every tool call with its full result, numbered E1, E2 and on |
| `approvals` | Each proposal, its 30-minute deadline, the decision, who made it and when |
| `pauses` | Every use of the stop switch, with who started and ended it |
| `decisions` | Every decision a person made in the cluster: who, when Kubernetes accepted it, what it asked for, and the answer given. Written once, with the change it made |
| `fixes` | One row per approved fix, written before anything is sent: the patch, the service before and after, the outcome, the identity Kubernetes reported |
| `verifications` | Every check after a fix, with what it saw, and the verdict |
| `memories` | Judged outcomes, with the symptom's embedding (`vector(1024)`). Forgotten ones are kept, marked |
| LangGraph's 4 tables | The saved state of investigations paused for a decision. Empty when nothing is pending |

### One fix, across the processes

```mermaid
sequenceDiagram
    participant W as Agent
    participant D as Postgres
    participant P as Person
    participant F as Fixer
    participant K as Kubernetes
    participant V as Verifier

    W->>D: proposal, then pause (state saved)
    W->>K: a Proposal object, for people to see
    P->>K: sre approve N (typed "yes"): a Decision under their own name
    W->>K: reads the new Decision (every 2 s)
    W->>D: same fix as shown? record the approval and the decision
    W->>K: answer in the Decision's status
    W->>D: carry on, end the investigation, delete saved state
    F->>D: claim the fix (one row, before sending)
    F->>K: an approval of exactly this fix, by that person, in time?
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
- **Repeat delivery is safe.** SQS standard queues can deliver a message more than once. A message only names work already saved in Postgres, and the database allows one open incident per alert and service, and one `fixes` row per approved fix, so a repeat changes nothing.
- **No standing secrets on AWS.** Programs get AWS rights through their roles and sign in to the database with short-lived tokens. The one exception is the Bedrock key from the old account, which can call only two models and expires after 30 days.
- **The platform exists only while it's used.** Everything that costs by the hour is created by script and deleted by script, and a scan for leftovers follows each deletion.
- **Every change can be traced.** Each fix has a row with its patch and the identity Kubernetes reported, and the test suite matches every change Kubernetes recorded against those rows (decision 21).
