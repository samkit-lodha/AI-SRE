# Architecture (v4)

> **Version:** v4, after Phase 4 (19 December 2026). The first two diagrams are the target, drawn before the build. "Built so far" shows what exists, on AWS and on the Mac. Update it at the end of each phase. v3, after Phase 3, is in the Git history.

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

After Phase 4, every box in the target exists, KEDA included. Two things differ from the drawing:
- **KEDA reads the work waiting from Postgres, through Prometheus,** not the queue's length. The queue can't see work already taken, and there's no queue on the Mac (decision 36).
- **The fixer is the "action runner",** and each cluster has its own. It takes approved fixes from its own cluster, not from the database (decision 45).

The flow has been tested end to end on the Mac and on EKS: the 17 cases in Phase 3, and bursts of 40 alerts, three faults at once and two clusters in Phase 4.

## Built so far

The same programs run in two places: on **EKS in AWS**, created for a working session and deleted after it, and in **local kind clusters** on the Mac. Since Phase 4 the agent is a central service that can look after several clusters, each run by a team; on the Mac it's tested with two.

**What Phase 4 changed,** in one list ([Handling alert storms](scale.md), sections 16 to 26):
- **The worker runs in pods of its own,** `sre-worker`, the only ones holding the model key. KEDA runs 1 to 4 of them, from the work waiting (steps 3 and 5, decisions 39 and 41).
- **An incident is one broken service.** Every alert about it joins it, and one investigation reads them all (step 7, decision 42).
- **The agent's pod runs as two copies,** on different nodes where there are several. Both take alerts. The decisions, the verifier and the housekeeping each work in one copy at a time, the one holding that part's Postgres lock (steps 8 and 11, decisions 43 and 46).
- **One central agent, many clusters.** Each cluster has its own webhook token, team, hourly cap, approvers and fixer. The agent reads other clusters with read-only tokens. **The fixer no longer touches the database:** it reads the person's approval in its own cluster and records what it did as a Fix object, which the agent copies back (step 10, decision 45).
- **The agent is watched:** a `/metrics` page, a Grafana dashboard, and six alerts about the agent, sent to people and never to the agent (step 4, decision 40).

### On AWS

```mermaid
flowchart LR
    subgraph aws["AWS account, Sydney"]
        subgraph eks["EKS cluster, 2 ARM nodes in 2 zones"]
            app["shop and shop-01 to shop-10<br/>copies of the sample app"]
            mon["Prometheus and<br/>Alertmanager"]
            keda["KEDA"]
            subgraph sre["sre namespace"]
                agent["sre-agent, 2 copies<br/>webhook, relay; decisions, verifier,<br/>housekeeping active in one copy<br/>AWS role ai-sre-agent"]
                worker["sre-worker, 1 to 4<br/>investigations<br/>AWS role ai-sre-worker,<br/>and the Bedrock key"]
                fixer["sre-fixer<br/>applies approved fixes<br/>no AWS role, no database"]
                objects["Proposals, Decisions, Fixes<br/>Kubernetes objects,<br/>checked by an admission policy"]
            end
        end
        rds[("RDS PostgreSQL + pgvector<br/>private, IAM sign-in")]
        sqs["SQS queue<br/>and dead-letter queue"]
        ecr[("ECR<br/>images, kept<br/>between sessions")]
    end
    bedrock["Amazon Bedrock, old account<br/>gpt-oss-120b, Titan embeddings<br/>through a key"]
    person(["Engineer's terminal<br/>sre pending / approve / reject / pause,<br/>signed in to EKS with their IAM identity"])

    app --> mon
    mon -->|"alert webhook,<br/>with the cluster's token"| agent
    mon -->|"work waiting"| keda
    keda -->|"how many"| worker
    agent <-->|"as sre_agent"| rds
    worker <-->|"as sre_agent"| rds
    agent -->|"relay: a doorbell<br/>per investigation"| sqs
    sqs -->|"wakes a worker"| worker
    worker -->|"read only<br/>(sre/worker)"| app
    worker <-->|"diagnosis, proposal,<br/>symptom embedding"| bedrock
    person -->|"sees proposals,<br/>makes decisions"| objects
    agent <-->|"posts proposals, records decisions,<br/>copies fixes back"| objects
    fixer <-->|"reads approvals,<br/>records its Fix"| objects
    fixer -->|"patch deployments in shop<br/>(sre/fixer)"| app
    eks -.->|pulls images| ecr
```

- **Two AWS roles, given to pods through EKS Pod Identity,** with no stored AWS keys. The agent's pods may sign in to the database as `sre_agent` and send to the queue. The workers may sign in as `sre_agent`, receive from the queue, and call the two models in this account, for when AWS enables Bedrock here. **The fixer has no AWS role at all** (decisions 28, 39 and 45). IAM Access Analyzer checked all 11 live policies at Phase 4's step 11 and found nothing.
- **The database has no passwords for the programs.** Each signs in with a 15-minute IAM token, over TLS with the server's certificate checked, and has rights on only the tables it needs (decision 30). Migrations run in a setup job, as the administrator, before the programs start.
- **The queue is a doorbell.** Postgres is still the record of what needs doing. The relay sends one message per saved investigation, and a woken worker takes the most urgent waiting one from the database, so a lost or repeated message can't lose work or do it twice (decisions 29 and 31).
- **The models are reached with a key,** because Bedrock is blocked in the new account. The key belongs to the project's old account and can call only the agent's two models (decision 33). It could call gpt-oss-20b too, for the trial at Phase 4's step 9 (decision 44), until the close-out of Phase 5 narrowed it back. Only the workers hold it. It is the one exception to "no stored keys".
- **Nothing in the platform is kept.** `make aws-up` creates the network, cluster, database, queue and roles, and `make aws-down` deletes them, about 37 cents an hour while it runs. Only Terraform's state bucket and the image registry stay (decisions 24 and 26). What running it all the time, for many clusters, would take is in [Running it for real](running-for-real.md).

### On the Mac

Two local kind clusters. `ai-sre` holds the central service, with Postgres in the cluster and one password, and is team *payments*' cluster. `ai-sre-2` is team *search*'s: it has its own copies of the app, its own monitoring and its own fixer, and nothing of the central service. There is no queue on the Mac: a worker checks Postgres every 2 seconds. The programs reach Bedrock with the same key, and people decide in the same way, signed in to their cluster. The same commands drive EKS: `SRE_KUBE_CONTEXT` picks the cluster, and `make aws-connect` opens a tunnel from the Mac to the private database (decision 34).

```mermaid
flowchart LR
    subgraph a["kind cluster ai-sre: team payments, and the central service"]
        appa["shop, shop-01 to shop-10"]
        mona["Prometheus, Alertmanager,<br/>Grafana"]
        kedaa["KEDA"]
        subgraph srea["sre namespace"]
            agent["sre-agent, 2 copies"]
            worker["sre-worker, 1 to 4"]
            pg[("Postgres + pgvector")]
            fixa["sre-fixer"]
            obja["Proposals, Decisions, Fixes"]
        end
    end
    subgraph b["kind cluster ai-sre-2: team search"]
        appb["shop, shop-01, shop-02"]
        monb["Prometheus, Alertmanager"]
        fixb["sre-fixer"]
        objb["Proposals, Decisions, Fixes"]
    end
    bedrock["Amazon Bedrock<br/>through the same key"]
    pa(["payments' approvers"])
    pb(["search's approvers"])

    mona -->|"alerts, A's token"| agent
    monb -->|"alerts, B's token"| agent
    kedaa -->|how many| worker
    agent <--> pg
    worker <--> pg
    worker <--> bedrock
    worker -.->|read only| appa
    worker -.->|"read only, with<br/>B's read-only token"| appb
    agent <--> obja
    agent <-->|"with B's token for<br/>its own objects only"| objb
    pa --> obja
    pb --> objb
    fixa --> obja
    fixa --> appa
    fixb --> objb
    fixb --> appb
```

### Processes

| Process | Runs as | Copies | Does | Can change the cluster? |
| --- | --- | --- | --- | --- |
| Webhook (`sre-agent`) | `sre/investigator` | Both copies | Checks the cluster's token, which says which cluster sent the alert. Adds the alert to its service's open incident, or opens one, and queues an investigation only for news, all in one transaction | No |
| Relay (`sre-agent`, on AWS) | `sre/investigator`, AWS role `ai-sre-agent` | Both copies | Every 2 s: claims queued work that has no message yet, then sends one SQS message for each | No |
| Decisions (`sre-agent`) | `sre/investigator` | One copy at a time | For each cluster, every 2 s: records each new Decision once and answers in its status, keeps the Proposal objects in step with the fixes waiting, and copies each finished Fix object into the `fixes` table. A decision counts only in its own cluster | Only the agent's own objects: Proposals, and the answers to Decisions |
| Verifier (`sre-agent`) | `sre/investigator` | One copy at a time | After each applied fix, checks every alert of the incident every 15 s for up to 5 minutes, and records a verdict. A judged outcome becomes a memory of that team's, in the same transaction | No |
| Housekeeping (`sre-agent`) | `sre/investigator` | One copy at a time | Every minute: asks each cluster's Alertmanager what still fires and clears the rest, closes proposals nobody decided on, takes back investigations whose worker stopped, and starts a follow-up when a new kind of alert came during an investigation | No |
| `/metrics` (`sre-agent`) | `sre/investigator` | Both copies | Counts the work and its times from Postgres each time Prometheus asks | No |
| Worker (`sre-worker`) | `sre/worker`, AWS role `ai-sre-worker` | 1 to 4, set by KEDA | Takes the most urgent investigation: critical first, then the team with the fewest running. Runs it through the LangGraph graph below, holding a lock on it while it works. Carries on paused investigations once a decision is recorded. Finishes its investigation before it stops | No |
| Fixer (`sre-fixer`) | `sre/fixer` | One in each cluster | Finds approved Proposals in its own cluster, with a person's Decision for exactly that fix. Records a Fix object first, checks everything again, runs a dry run, then sends one JSON patch, and records what it did | Yes: patch deployments in `shop` of its own cluster, nothing else |
| `sre` command line | the engineer's own Kubernetes sign-in | | Lists proposals, makes decisions (approve, reject, pause, unpause, forget), shows what changed and what is remembered | No, it only makes Decision objects, which the `sre-approver` role allows |

The worker holds the model key; the agent's pods and the fixer don't. The agent's pods hold the webhook tokens; the workers and the fixer don't. Tests ask each cluster what every identity and an approver may do, and what the admission policy refuses.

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

- `gather` runs 7 checks for every alert, plus 4 for slow responses (connection pool use and wait, CPU, ready pods) and 1 for out of memory or a crash loop. It then describes the symptom, embeds it with Titan, and adds up to 3 of the same team's memories with similarity of at least 0.70 as hints M1 to M3. Other teams' memories are never searched (Phase 4, step 10).
- `act` checks every quote in a submitted diagnosis against the tool result it cites (decision 11). Memory hints have no tool result ID, so they can't be quoted.
- `propose` sees the alert, the diagnosis and the service as Kubernetes shows it now. Code checks the limits and writes the description a person approves (decision 16). It also checks the evidence: a memory raise needs a pod that was killed for using too much memory, and a rollback may not return to a revision an applied fix moved the service away from, which the database records (decision 47).
- `decide` pauses at a LangGraph `interrupt`. The Postgres checkpointer saves the state when the graph stops, and it is deleted once the investigation carries on (decision 15).
- The fixer and the verifier are not graph steps, so neither holds the worker (decisions 18 and 19). The verifier reads and writes Postgres rows; the fixer works from Kubernetes objects in its own cluster (decision 45).

### Data

| Table | Holds |
| --- | --- |
| `clusters` | Each cluster the agent looks after: its name, team, hourly cap, and a fingerprint of its webhook token. Every record below names its cluster |
| `incidents`, `alerts` | One incident per service in a cluster, with every alert about it grouped into it (decision 42). With grouping off, one per alert name on one service, as before Phase 4, step 7 |
| `investigations` | The queue and each investigation's result: the alerts it read, diagnosis, quotes, problems, model calls and cost, the model used, symptom, embedding and the memories shown |
| `tool_calls` | Every tool call with its full result, numbered E1, E2 and on |
| `approvals` | Each proposal, its 30-minute deadline, the decision, who made it and when |
| `pauses` | Every use of the stop switch, with who started and ended it |
| `decisions` | Every decision a person made in a cluster: who, which cluster, when Kubernetes accepted it, what it asked for, and the answer given. Written once, with the change it made |
| `fixes` | One row per approved fix: the patch, the service before and after, the outcome, the identity Kubernetes reported. Since Phase 4, step 10, copied by the agent from the Fix object the cluster's fixer wrote, which only that fixer may write |
| `verifications` | Every check after a fix, with what it saw, and the verdict |
| `memories` | Judged outcomes, with the symptom's embedding (`vector(1024)`) and the cluster, so they're searched only for the same team. Forgotten ones are kept, marked |
| LangGraph's 4 tables | The saved state of investigations paused for a decision. Empty when nothing is pending |

### One fix, across the processes

Since Phase 4, step 10, the fixer works only from its own cluster. Everything between the agent and the fixer passes through Kubernetes objects there.

```mermaid
sequenceDiagram
    participant W as Worker
    participant A as Agent (decisions part)
    participant D as Postgres
    participant K as The cluster's Kubernetes
    participant P as Person
    participant F as That cluster's fixer
    participant V as Verifier

    W->>D: proposal, then pause (state saved, worker released)
    A->>K: a Proposal object, for people to see
    P->>K: sre approve N (typed "yes"): a Decision under their own name
    A->>K: reads the new Decision (every 2 s), in this cluster only
    A->>D: same fix as shown? record the approval and the decision
    A->>K: answer in the Decision's status, and the Proposal marked approved
    W->>D: carry on, end the investigation, delete saved state
    F->>K: a Fix object first, so no fix is taken twice
    F->>K: a Decision approving exactly this fix, by that person, in time?
    F->>F: check it again: not paused, alert firing,<br/>unchanged, within limits, same wording
    F->>K: dry run, then JSON patch with a version test
    F->>K: the Fix finished: applied, before and after
    A->>D: copy the Fix into the fixes table
    V->>D: watch the fix
    loop every 15 s, up to 5 min
        V->>V: each alert's condition? rollout done? traffic?
    end
    V->>D: verdict, and the team's memory, in one transaction
```

## Design rules

- **Separate permissions.** The workers can only read the clusters. The agent's pods can write only the agent's own objects. Only each cluster's fixer can change that cluster's apps, and it accepts only three actions within fixed limits: roll back to an earlier revision, raise the memory limit up to 512Mi, or scale between 2 and 6 pods.
- **The thinking is shared, the power to change things stays local.** One central service investigates for every cluster, but nothing central may change any cluster, and a person's decision counts only in the cluster they decided in (decision 45).
- **Logs, alerts and memories are untrusted input.** They can contain text that tries to steer the model. The Phase 2 test showed text from a log can reach memory, so limits are enforced in code and Kubernetes permissions, not only in prompts.
- **Waiting doesn't hold a worker.** While a fix awaits approval, the agent's state is saved in Postgres and the worker is released.
- **No part runs as a single copy that matters.** The webhook and relay run in both copies of the agent, and each piece of work is claimed once. The parts that mustn't run twice are active in one copy at a time, by a Postgres lock that goes with its connection. The fixer is one per cluster: if it stops, approved fixes wait for it (decision 43).
- **Repeat delivery is safe.** SQS standard queues can deliver a message more than once. A message only names work already saved in Postgres, and the database allows one open incident per service, and one `fixes` row per approved fix, so a repeat changes nothing.
- **No standing secrets on AWS.** Programs get AWS rights through their roles and sign in to the database with short-lived tokens. The one exception is the Bedrock key from the old account, which can call only three models, in Sydney, and expires after 30 days.
- **The platform exists only while it's used.** Everything that costs by the hour is created by script and deleted by script, and a scan for leftovers follows each deletion.
- **Every change can be traced.** Each fix has a row with its patch and the identity Kubernetes reported, and the test suite matches every change Kubernetes recorded against those rows (decision 21).
