# Running it for real

> **Written for:** anyone deciding whether, and how, to run the AI SRE for real systems: engineers, team leads and whoever pays the bill. No Kubernetes or AI knowledge is needed; terms are explained as they come up, and the [guided tour](guide.md) explains the agent itself.
>
> **Status:** written at the end of Phase 4 (19 December 2026), as its last step. **Nothing here has been run for real.** Everything the agent does was built and tested on clusters made for testing: on the Mac, and in one EKS session on AWS ([Handling alert storms](scale.md), sections 13 to 25). This guide takes those measurements and asks what a live service would need, what it would cost, and what still has to be tried first. Every number says whether it was measured, looked up, or assumed.

Phase 4 showed that the agent keeps up with a storm of alerts, survives losing a copy of itself or its database, and works for several clusters run by different teams. It ran for about two hours at a time and was then deleted, to keep the cost to cents. A live service runs all day, every day, for many clusters, and the first failure that matters will come at 3 am. This guide is about that gap.

## Contents

1. [In short](#1-in-short)
2. [What a live service looks like](#2-what-a-live-service-looks-like)
3. [What the numbers rest on](#3-what-the-numbers-rest-on)
4. [Three sizes: 1, 10 and 50 clusters](#4-three-sizes-1-10-and-50-clusters)
5. [A worked example: 3 am, a storm across 20 clusters](#5-a-worked-example-3-am-a-storm-across-20-clusters)
6. [When each part left out is needed](#6-when-each-part-left-out-is-needed)
7. [Settings that change with size](#7-settings-that-change-with-size)
8. [What only AWS would show](#8-what-only-aws-would-show)
9. [Before running it for real: a checklist](#9-before-running-it-for-real-a-checklist)
10. [Where the numbers come from](#10-where-the-numbers-come-from)

## 1. In short

- **Most of the bill is the platform, not the AI.** Kept running all month, the platform tested in Phase 4 costs about $270. Made sturdier for real use, with a standby database and a way out to the internet in each of two zones, about **$340 a month for one cluster**. Ten clusters cost about **$410**, and fifty about **$600**, before the network links to each cluster. The model's share is about $1.20 a month per cluster, assuming 20 investigations a day each.
- **The network links to the clusters can cost more than the service.** A private link from each team's network to the central service costs about $19 a month per cluster: about $950 a month for fifty. A public address protected by the token costs next to nothing but is open to the internet. That's a choice to make first (section 4).
- **The ceiling is the model's request limit, not the servers.** gpt-oss-120b allows 100 requests a minute in each AWS region, and the limit can't be raised. That's about 25 to 50 investigations a minute per region. More capacity means calling the model in more regions, which sends incident data out of Sydney (section 6).
- **The database, the nodes and memory search aren't limits at these sizes.** Measured on the Mac, each investigation takes about 17 KB, the programs held 13 database connections at the busiest moment of a burst, and searching 10,000 memories takes 20 milliseconds. The parts Phase 4 left out (RDS Proxy, adding nodes automatically, deleting old records, a search index for memory) are needed well beyond 50 clusters, or for other reasons than size (section 6).
- **Some things only AWS would show, and weren't tested** to keep the costs as approved: the workers signing in to a second EKS cluster, the standby database taking over, a node lost without warning, and the model called from other regions (section 8).
- **Seven things to do before any real use,** from Bedrock in the platform's own account to a pager for the agent's own alerts (section 9).

## 2. What a live service looks like

**The thinking is shared, the power to change things stays local.** One central service receives every cluster's alerts, investigates them and keeps the records. Each cluster keeps its own fixer, which can change only that cluster's apps, and its own approvers. This is how step 10 of Phase 4 works, tested with two clusters on the Mac (decision 45).

```mermaid
flowchart LR
    subgraph central["Central service: its own EKS cluster, one AWS account"]
        direction TB
        lb["private load balancer<br/>for the webhook"]
        agent["sre-agent, 2 copies<br/>webhook, decisions,<br/>verifier, housekeeping"]
        workers["sre-worker<br/>4 per model region,<br/>set by KEDA"]
        db[("RDS Postgres<br/>with a standby<br/>in a second zone")]
        lb --> agent --> db
        workers <--> db
    end
    subgraph team1["Cluster of team 1"]
        am1["Alertmanager"]
        api1["Kubernetes API"]
        fx1["its own fixer"]
        apps1["apps"]
    end
    subgraph team2["Cluster of team 2, and so on"]
        am2["Alertmanager"]
        api2["Kubernetes API"]
        fx2["its own fixer"]
        apps2["apps"]
    end
    model["Bedrock gpt-oss-120b<br/>100 requests a minute<br/>per region"]
    p1(["Team 1's on-call"])
    p2(["Team 2's on-call"])

    am1 -->|"alerts, with the<br/>cluster's own token"| lb
    am2 -->|alerts| lb
    workers <--> model
    workers -.->|read only| api1
    workers -.->|read only| api2
    agent -->|"posts proposals,<br/>reads decisions"| api1
    agent --> api2
    p1 -->|approves in<br/>their cluster| api1
    p2 --> api2
    fx1 -->|"reads the approval,<br/>changes only these apps"| apps1
    fx2 --> apps2
```

What each part costs, and what needs a decision:
- **The central cluster** costs the same whether it serves 1 cluster or 50: its control plane, its nodes and its way out to the internet are fixed costs. Only the database and the model grow with use.
- **Each member cluster** runs one more small program, its fixer, which asks for 0.02 CPU and 128 MiB, and keeps two read-only accounts for the central service. It costs that team nothing noticeable.
- **The links between them** need designing. Alertmanager in every cluster must reach the central webhook, and the central workers must reach every cluster's Kubernetes API. Each direction can be private, through AWS PrivateLink, or public, protected by tokens and allowed addresses. Private links are paid per cluster (section 4).

## 3. What the numbers rest on

**Measured** in Phase 4, on the Mac or on EKS:

| What | Measured | Where |
| --- | --- | --- |
| One investigation | 5 to 8 s for a false alarm; about 9 s for a real fault | Bursts on EKS and the Mac, 19 Dec |
| Alert to proposed fix | Median 17 to 18 s, including Alertmanager's 10-second wait | `loadtest faults` on EKS, 19 Dec |
| Model requests per investigation | 1.4 on average for a false alarm, at most 4; 2 to 3 for a real fault | The Mac's burst of 19 Dec, 17:30 UTC; step 1 |
| Model cost per investigation | $0.001 for a false alarm, $0.002 for a real fault | The bursts; the 17-case run on EKS |
| Workers per model region | 4. One worker sends about 20 requests a minute, so 4 stay about 20% under the limit of 100 | Steps 1, 2 and 5 |
| A second worker started | 28 to 34 s after the first alert | KEDA, on the Mac and on EKS |
| Back to one worker | About 5 minutes after the work is done | KEDA's wait |
| The other copy of the agent taking over | 1.6 s on the Mac; 5.6 s and 4.4 s on EKS, with its node emptied | Steps 8 and 11 |
| Work resuming after the database restarts | 1.3 s on the Mac; 0.3 s on EKS, after an RDS reboot that took 18.5 s | Steps 8 and 11 |
| Storage per investigation | About 17 KB, with its tool results, alerts and share of memories: 584 investigations took 10 MB. The tool results are 40% of it | The Mac's database, 19 Dec |
| Database connections | Each agent copy holds 3, one per part that works alone. A worker holds 2: one for its work, one for LangGraph's saved state. The webhook opens one as it needs it. At the busiest moment of a burst with 3 workers, the programs held 13 in all | The Mac, 19 Dec, sampled every second |
| Searching memory | 2 ms for 1,000 memories, 20 ms for 10,000, 102 ms for 50,000, 275 ms for 100,000 | The Mac's database, 19 Dec (section 6) |

**Looked up** on 19 December 2026, with read-only calls:

| What | Found |
| --- | --- |
| Prices in Sydney | From AWS's Price List API: in section 4's tables |
| gpt-oss-120b's limits | 100 requests and 100 million tokens a minute, **neither adjustable**, in each of Sydney, N. Virginia and Oregon. The old account's organization doesn't let it read its limits in the other regions |
| Where gpt-oss-120b is offered | 11 regions the old account can read: Sydney, Tokyo, Mumbai, Frankfurt, Stockholm, Ireland, London, São Paulo, N. Virginia, Ohio and Oregon. Only on demand: no reserved capacity, and no cross-region profile that spreads calls by itself |
| Titan embeddings' limit | 60 requests a minute in Sydney, not adjustable (read 17 December). Each investigation makes one; a memory saved from it reuses it |

**Assumed,** because nothing real has been measured:
- **20 investigations a day per cluster, on an ordinary day,** after grouping alerts by service. That's 600 a month. A noisy cluster could have far more, a quiet one far fewer. The model's cost grows in step, at $0.002 each: $1.20 a month per cluster at this rate.
- **Storms happen, and sometimes in many clusters at once,** when something they share breaks: a DNS service, a cloud region, a common library. Section 5 works one through.
- **About 1 investigation in 9 ends with a memory,** as on the Mac (65 memories from 584 investigations). A memory is saved when a proposed fix is judged. The tests broke things far more often than real systems do, so real numbers are likely lower.

## 4. Three sizes: 1, 10 and 50 clusters

**What runs at each size:**

| | 1 cluster | 10 clusters | 50 clusters |
| --- | --- | --- | --- |
| Where the central service runs | In the cluster it looks after, as in the tests | A cluster of its own | A cluster of its own |
| Teams | 1 | About 5 | About 25 |
| Investigations a day, assumed | 20 | 200 | 1,000 |
| Model regions | 1 (Sydney) | 1 | 3: Sydney and two more (section 6) |
| Workers | 1 to 4 | 1 to 4 | 1 to 12 |
| Agent copies | 2 | 2 | 2 |
| Nodes | 2 × t4g.large, in 2 zones | 2 × t4g.large | 3 × t4g.large, so a node lost still leaves two |
| Database | db.t4g.micro, with a standby | db.t4g.small, with a standby: twice the memory, for room | db.t4g.medium, with a standby, 50 GB |
| Ways out to the internet (NAT) | One per zone: 2 | 2 | 2 |
| Webhook from other clusters | Not needed: Alertmanager is in the same cluster | A private load balancer | A private load balancer |
| Overall hourly cap (section 7) | 100 | 300 | 1,000 |

**The monthly cost of the central service,** at Sydney's prices, 730 hours a month:

| Part | Price | 1 cluster | 10 clusters | 50 clusters |
| --- | --- | --- | --- | --- |
| EKS control plane | $0.10 an hour | $73 | $73 | $73 |
| Nodes, t4g.large | $0.0848 an hour each | $124 | $124 | $186 |
| Node disks, 20 GB gp3 | $0.096 per GB-month | $4 | $4 | $6 |
| NAT gateways, with their public addresses | $0.064 an hour each | $93 | $93 | $93 |
| Database with a standby | micro $0.051, small $0.102, medium $0.203 an hour | $37 | $74 | $148 |
| Database disk, gp3 with a standby | $0.276 per GB-month | $6 | $6 | $14 |
| Private load balancer for the webhook | $0.0252 an hour, plus about one capacity unit at $0.006 | | $23 | $23 |
| The database administrator's password | $0.40 a month | under $1 | under $1 | under $1 |
| The queue | Within AWS's free million requests a month | $0 | $0 | $0 |
| Model calls, at the assumed rate | $0.002 an investigation | $1 | $12 | $60 |
| **Total** | | **about $340** | **about $410** | **about $600** |

For comparison, the platform exactly as tested, kept running, costs about $270 a month: one NAT gateway and no standby database ([Running on AWS](aws.md#15-what-it-costs)). The two additions are what make it worth calling a live service: a standby database (+$20), and a second way out, so losing a zone doesn't cut the agent off from the model (+$47).

**Not in these totals:**
- **The links to each cluster's network,** if they're private. An interface endpoint costs $0.013 an hour in each zone, so about **$19 a month per cluster** in two zones: about $190 a month for 10 clusters and **$950 for 50**. A public webhook, protected by the cluster's token and a list of allowed addresses, costs almost nothing. The workers' reads of each cluster's API need the same choice.
- **Data through the NAT gateways,** $0.059 per GB. A model call sends about 30 KB, so even 1,000 investigations a day come to about 1 GB a month: 6 cents. Calls to other regions add AWS's charge for data between regions, also cents.
- **The member clusters' own costs.** Their fixers fit on nodes they already run.
- **People:** building approvals in Slack or a web page, keeping it up to date, and being on call for the agent itself.
- **Reserved prices.** A one- or three-year commitment for the nodes and the database would cut those lines, at the cost of flexibility.

**What grows and what doesn't.** Going from 1 cluster to 50 multiplies the work by 50 and the bill by less than 2. The fixed parts (control plane, nodes, NAT gateways, the webhook's load balancer) are nearly nine tenths of the cost at one cluster, and still about two thirds at fifty. Per cluster, that's about $340 a month alone, $41 each in a group of ten, and $12 each in a group of fifty, plus the links.

```mermaid
flowchart LR
    subgraph s1["1 cluster: about $340 a month"]
        a1["fixed platform<br/>$294"] --- b1["database<br/>$43"] --- c1["model<br/>$1"]
    end
    subgraph s10["10 clusters: about $410"]
        a10["fixed platform<br/>$317, with the webhook's<br/>load balancer"] --- b10["database<br/>$80"] --- c10["model<br/>$12"]
    end
    subgraph s50["50 clusters: about $600"]
        a50["fixed platform<br/>$381, with a third node"] --- b50["database<br/>$162"] --- c50["model<br/>$60"]
    end
    s1 --> s10 --> s50
```

## 5. A worked example: 3 am, a storm across 20 clusters

This works one storm through, from the measured rates. It wasn't run.

**The setup.** Fifty clusters, 25 teams. At 3:00 am a DNS service that 20 of the clusters share starts failing. In each of those 20 clusters, 10 services begin timing out, and each sets off 4 alerts: 800 alerts in about two minutes.

1. **3:00.** The 800 alerts arrive through the load balancer. Each cluster's token says which cluster sent it. Grouping by service turns them into **200 incidents**, one per broken service, each listing its 4 alerts.
2. **3:00 to 3:01.** The overall hourly cap decides what starts. At the tested setting of 100 an hour, **half of the 200 would wait up to an hour**. At 1,000, set for this size (section 7), all 200 are let through, and so is every cluster's own cap of 100.
3. **3:00:30.** KEDA sees the pile within about 30 seconds and adds workers: up to 4 for each model region.
4. **The order.** Critical alerts go first. Among equally urgent ones, the team with the fewest investigations running goes next, so no team's 10 services wait behind another team's.
5. **How long:**

| | One model region, 4 workers | Three model regions, 12 workers |
| --- | --- | --- |
| Investigations a minute | about 25 to 30, as these are real faults | about 75 to 90 |
| Every incident answered | about 7 to 8 minutes after the first alert | about 2.5 to 3 minutes |
| Model cost of the storm | about 40 cents | about 40 cents |

6. **What people see.** Most of the 200 investigations would likely find the same cause, the DNS failures, in their logs. The fixer's three actions (roll back, more memory, more copies) don't fix DNS, so most end without a proposal and go to a person with the evidence. Grouping saved 600 investigations; it can't tell that 200 services share one cause. That needs grouping across services, which Phase 4 didn't build (section 6).

```mermaid
sequenceDiagram
    participant DNS as Shared DNS service
    participant C as 20 clusters
    participant S as Central service
    participant K as KEDA
    participant M as Model, 1 to 3 regions
    participant P as 20 teams' on-call

    DNS-->>C: 3:00 lookups fail
    C->>S: 800 alerts in 2 minutes, each with its cluster's token
    S->>S: 200 incidents, one per service
    K->>S: 3:00:30 work is piling up
    K->>S: up to 4 workers per model region
    S->>M: critical first, then by team
    M-->>S: 25 to 30 investigations a minute per region
    S->>P: "DNS failures in the logs", no fix in the rules
    Note over S,P: one region: all answered by about 3:08<br/>three regions: by about 3:03
```

## 6. When each part left out is needed

Phase 4 left several things out, because they weren't limits at the sizes tested ([Handling alert storms](scale.md#15-extending-phase-4-for-real-systems)). Here is when each would be needed, from the measurements:

| Part | Needed when | Why, from the numbers |
| --- | --- | --- |
| **A standby database** (RDS Multi-AZ) | **From the first real use** | Losing the database stops everything until it's back. The restart drills showed the agent picks up its work within seconds of the database returning, so a standby taking over should be handled the same way. That is still to be tried (section 8). +$20 a month at the smallest size |
| **Approvals where people already are** (Slack, a web page), with a notice when a fix is proposed | **From the first real use** | Today a proposal waits in the cluster until someone runs `sre pending`. It expires after 30 minutes, and in a real night nobody would be looking |
| **More model capacity** | When storms routinely need more than about 25 to 50 investigations a minute: roughly when many clusters can break together, as in section 5 | 100 requests a minute per region, not adjustable. Each region adds about 4 workers' worth. Calling other regions sends logs and alert details out of Sydney, which needs the data owners' agreement, and the key's policy must name each region. Titan's 60 embeddings a minute binds next, at about 60 investigations a minute |
| **Grouping across services** | When storms with one shared cause are common | Grouping by service turned 40 alerts into 10 investigations. A shared cause across 200 services still gives 200 |
| **Adding nodes automatically** (Karpenter or EKS Auto Mode) | Beyond about 20 workers, which takes five model regions | A worker asks for 0.05 CPU and 192 MiB and may use 512 MiB. Two t4g.large nodes hold the monitoring, both agent copies, and about 20 workers at their limit. The workers wait on the model, not on the CPU |
| **RDS Proxy**, which shares connections | When connections near the database's limit: beyond about 30 workers on db.t4g.micro, and never within these sizes on db.t4g.medium | Measured: 13 connections at the busiest, with 3 workers: 3 for each agent copy, 1 for the webhook and 2 for each worker. So 12 workers would hold about 31. db.t4g.micro allows about 80, and AWS's default rises with the database's memory: about 190 for small, about 400 for medium. $0.036 an hour for any of these sizes, about $26 a month |
| **Deleting old records** | For storage: after about 3 years at 50 clusters on 20 GB. **For privacy: from the first real use** | 17 KB per investigation: about 6 GB a year at 1,000 a day. But tool results hold real log lines, which can contain people's details, so how long to keep them is a question for the data owners before it is one of space |
| **A search index for memory** (pgvector's HNSW) | When one team has about 50,000 memories, at which a search takes a tenth of a second | Searched per team. Measured: 20 ms at 10,000 memories, 102 ms at 50,000, 275 ms at 100,000. With an index, 10,000 took 2.9 ms. At 1 memory in 9 investigations, 50 clusters make about 40,000 a year in all, spread over 25 teams. An index finds close matches, not always the closest, and took over 5 minutes to build over 100,000 on the Mac's small database |
| **Separate customers** (other companies) | Not planned | Part 3 is for teams within one organization. Other companies would need separate data, billing and agreements |
| **Fixes without approval** | Not planned | Out of the MVP by design. A deliberate later decision, if ever |

## 7. Settings that change with size

Most settings stay as tested. These grow with the number of clusters:

| Setting | Tested | 10 clusters | 50 clusters | Why |
| --- | --- | --- | --- | --- |
| Overall cap on investigations an hour (`SRE_MAX_INVESTIGATIONS_PER_HOUR`) | 100 | 300 | 1,000 | It covers all clusters together. It's a spending guard: 1,000 an hour costs at most about $2 an hour. At 100, the storm in section 5 would hold half its work back for an hour |
| Each cluster's own cap (the clusters table) | 100 | 100 | 100 | So one cluster's storm can't use up the overall cap |
| Most workers (KEDA's `maxReplicaCount`) | 4 | 4 | 12 | 4 per model region |
| Model regions (the worker's settings, and the key's or role's policy) | Sydney | Sydney | Sydney and two more | Section 6 |
| AWS budgets | $25 and $50 a month | About $500 | About $700 | The project's budgets would alarm in the first two days |
| Database size and disk | micro, 20 GB | small, 20 GB | medium, 50 GB | Section 4 |

## 8. What only AWS would show

These weren't tested in Phase 4, to keep its costs as approved. Each needs AWS, and most need a few dollars:

| What | Why it matters | How to test it | Rough cost |
| --- | --- | --- | --- |
| **The workers signing in to a second EKS cluster with their AWS role** | On the Mac, the agent reads a second cluster with a stored token. On EKS, it would use an access entry that puts the workers' AWS role in a read-only group there, with nothing stored. Designed, not tried | A second small EKS cluster for an hour: the faults test run against it | About $1 |
| **The standby database taking over** | RDS switches to the standby and changes the database's address. The agent reconnects after a restart, but a switch takes longer, and the address must move | `make aws-up` with Multi-AZ on, then a reboot with `--force-failover` during a burst, as in step 11's database drill | About $1, plus the session |
| **A node lost without warning** | Emptying a node, as tested, stops copies politely. A copy cut off with its node gives up its locks only through the keepalives, within about 25 s by design | Stop a node's EC2 instance abruptly during a burst | Minutes of a session |
| **A zone lost** | Nodes, NAT gateways and the database are in two zones, but losing one at once wasn't tried | AWS's Fault Injection Service can cut a zone's network for a test | A few dollars |
| **The model in other regions** | Each region's limit is its own, but calls from Sydney to the US take longer, and the data leaves Australia | Point a worker at another region and run the 17 cases | About 4 cents of model calls |
| **The webhook from other networks** | Private links, a load balancer and two-way rules between accounts weren't built | Build it for two accounts and send a test alert | A few dollars |
| **Running for days** | Every session lasted under 10 hours. Not seen: credentials renewed over days, the 30-day key expiring, logs and Prometheus filling up, KEDA on Kubernetes 1.37 for weeks | Leave a small platform running for a week with the load test once a day | About $65 a week |
| **Real alerts** | Every alert in Phase 4 was made by the tests. Real ones are noisier, and in the tests 5 of 40 false alarms were taken for faults (scale.md, section 25) | Send a real cluster's alerts to the agent with fixes switched off, and compare its answers with what people found | Model calls only |

## 9. Before running it for real: a checklist

1. **Call the models from the platform's own account.** Today the agent uses a Bedrock key from the project's old AWS account, because Bedrock is blocked in the new one (decision 33). It's the platform's one stored secret, and it expires on **16 January 2027**. Its policy also still allows gpt-oss-20b, left from the trial at step 9.
2. **The two kinds of unsafe proposal seen at step 11: done on 20 December.** On EKS, false alarms got memory raises for pods that were only warming up, and one proposed rolling a service back to a bad release, undoing an approved fix. Code now refuses both: no memory raise without a kill for memory on record, and no rollback to a revision an applied fix moved the service away from (decision 47). Other kinds of wrong fix for a false alarm are still possible, which is what testing with real alerts would find (section 8).
3. **Approvals with a notice,** where on-call engineers already are, keeping the rule that Kubernetes checks who approves (decision 32).
4. **A pager for the agent's own alerts.** The six alerts about the agent go to a stand-in receiver in the tests. They must reach a person, never the agent itself (decision 40).
5. **A standby database, a NAT gateway in each zone, and nodes in at least two zones** (section 4).
6. **A base image without Perl.** The registry's scan finds 2 critical and 7 high findings in Debian's packages with no fix yet; the agent never uses Perl, but a live service shouldn't carry it.
7. **Agreed rules for the data:** how long tool results and memories are kept, and whether incident data may leave the region (section 6).

Then run the full 17-case suite and the load test on the real setup, as at the end of Phases 3 and 4, before the first real alert.

## 10. Where the numbers come from

- **Prices:** AWS's Price List API, Sydney, read on 16 December (the tested platform, [Running on AWS](aws.md#15-what-it-costs)) and 19 December 2026 (larger databases and nodes, RDS Proxy, the load balancer and private links).
- **The model's limits and regions:** Service Quotas and Bedrock in the old account, read-only, 17 and 19 December 2026.
- **Times, costs and counts of investigations:** the results files in `evals/results/`, described in [Handling alert storms](scale.md), sections 13 to 25.
- **Storage, connections and memory search:** measured on the Mac's database on 19 December 2026. Memory search was timed on a temporary table of random embeddings, gone when the measurement ended, with the agent's own query. Random embeddings are the slowest case for building an index.
- **The dashboard during a burst:** [Handling alert storms](scale.md#5-tracking-time-and-cost), section 5.
