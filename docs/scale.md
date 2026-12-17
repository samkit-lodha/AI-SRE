# Handling alert storms: Phase 4

> **Status:** the plan was approved on 17 December 2026, with all five choices in section 9. The work is on the `phase-4` branch. **Step 1 is done** (section 13). It measured today's agent with a burst of 40 alerts on the Mac. With the cap raised to 100 an hour (choice 3), one worker already met every target in section 6 as first set: nothing lost, every alert answered within 3.8 minutes. So, approved the same day, the two time targets were made harder, and the worker limit went from 3 to 4 (section 13). Section 14 looks past one cluster, at what running the agent for real systems would take.
>
> Sections 1 to 12 are the plan as approved. Where step 1 measured something the plan only estimated, the measured number is shown next to the estimate.

Phases 0 to 3 built an agent that handles one alert very well: it finds the cause, proposes a fix, waits for a person, and checks that the fix worked. Real outages rarely send one alert. A bad setting pushed to ten services can set off forty alerts in a minute, and that's exactly when the on-call engineer most needs help.

Phase 4 makes the agent keep up with a burst like that. It adds workers when work piles up and removes them when it's done. It also proves, with a measured burst, that no incident is lost, none is investigated twice, and nothing changes without approval. The scope document puts it in one line:

> **Done when:** an alert burst is processed without losing incidents, with numbers recorded.

This page explains the problem with a worked example, what stands in the way in today's code, the design, the targets, the test, the steps, the costs and the choices that need an OK. Each section starts in plain language and then gives the details.

## Contents

1. [The problem in one example](#1-the-problem-in-one-example)
2. [Where we start: the measured facts](#2-where-we-start-the-measured-facts)
3. [What stands in the way](#3-what-stands-in-the-way)
4. [The design](#4-the-design)
5. [Tracking time and cost](#5-tracking-time-and-cost)
6. [The targets](#6-the-targets)
7. [The load test](#7-the-load-test)
8. [The steps](#8-the-steps)
9. [Choices that need an OK](#9-choices-that-need-an-ok)
10. [Costs](#10-costs)
11. [Risks](#11-risks)
12. [Not in Phase 4](#12-not-in-phase-4)
13. [Step 1: measuring today](#13-step-1-measuring-today)
14. [Running it for real](#14-running-it-for-real)

## 1. The problem in one example

It's 6 pm. A bad setting reaches ten services at once. Each of them starts failing and slowing down, and within a minute Alertmanager has sent 40 alerts: 4 kinds of alert on each of the 10 services.

**Today,** one worker takes them one at a time, critical ones first. Each investigation takes about 9 seconds, so the first 20 are done in about 3 minutes. Then a spending cap stops it: at most 20 investigations may start in any hour, so the model bill can't run away if alerts flood in. The other 20 alerts wait in the queue, safely recorded, until the first investigations are an hour old. **The last alert gets looked at about an hour after it fired.** Even without the cap, one worker would need about 6 minutes for all 40.

**After Phase 4,** the agent notices the pile within about 20 seconds and starts more workers: up to 4, the most the model's request limit allows (section 2; 3 in the first draft). Together they clear the 40 alerts in about 2 minutes, so **every alert has an answer about 3 minutes after the first one fired.** Five minutes after the queue empties, the extra workers stop.

```mermaid
flowchart LR
    subgraph today["Today: one worker, 20 an hour"]
        direction TB
        t1["0 to 3 min<br/>alerts 1 to 20 investigated"]
        t2["3 to 60 min<br/>alerts 21 to 40 wait for the cap"]
        t3["about 60 min<br/>last alert investigated"]
        t1 --> t2 --> t3
    end
    subgraph after["After Phase 4: 1 to 4 workers"]
        direction TB
        a1["0 to 45 s<br/>the pile is seen, 2 more workers start"]
        a2["45 s to 3 min<br/>up to 4 workers clear the queue"]
        a3["about 8 min<br/>back to 1 worker"]
        a1 --> a2 --> a3
    end
```

These times are estimates from the measured speed of one investigation. Measuring the real ones is the point of the phase.

> **Measured at step 1 (section 13).** With the cap raised to 100, one worker answered all 40 false alarms within 3.4 to 3.8 minutes of the first, in two runs. False alarms are quick, about 5 seconds each, so the cap, not the single worker, was what made today's burst take an hour. Bursts of real faults take longer per alert, and that's where more workers have to show their worth.

## 2. Where we start: the measured facts

| What | Today | Where it comes from |
| --- | --- | --- |
| One investigation, alert to conclusion | Median 7.5 s on EKS, longest 10.2 s. Median 8.6 s over the last 40 on the Mac | Step 9's 17-case run; the local database |
| Alert to proposed fix | Median 18.7 s on EKS, including Alertmanager's 10-second wait to group alerts | Step 9 |
| Model use per investigation | About 6,700 tokens in, 1,100 out, about $0.0019 | The local database; step 9 |
| Model calls per investigation | Not recorded before Phase 4, estimated at 3 to 5. **Measured at step 1:** 1 to 3 for a false alarm, median 1, mean 1.3 to 1.6. A real fault likely takes 2 to 3: its token count matches the 2-request false alarms, and it adds the short proposal call | Step 1's two bursts; the local database |
| A burst of 40 false alarms, one worker, cap 100 | **Measured at step 1:** all answered 3.4 to 3.8 minutes after the first alert. Median from alert to answer 86 to 101 s. About 17 to 19 model requests in the busiest minute | `evals/results/loadtest-2026-12-17-1432.json` and `-1438.json` |
| Workers | One, as a thread inside the `sre-agent` pod. The webhook, relay, decisions and verifier threads share that pod | `sre_agent/server.py` |
| Spending cap | 20 investigations started by alerts in any hour | `max_investigations_per_hour` in `sre_agent/settings.py` |
| Longest investigation allowed | 180 s and 12 tool calls, then it must give its best answer | `sre_agent/settings.py` |
| When a model call fails | 3 tries close together, then the investigation fails. It is queued once more, then given up | `sre_agent/model.py`, `MAX_ATTEMPTS` in `sre_agent/store.py` |
| **gpt-oss-120b limits, old account, Sydney** | **100 requests a minute**, 100 million tokens a minute. Neither can be raised | Service Quotas, read 17 Dec |
| Titan embeddings limits | 60 requests a minute, 300,000 tokens a minute. Can't be raised | Service Quotas, read 17 Dec |
| Kubernetes | 1.37 on EKS and on the Mac | `deploy/aws/platform/variables.tf`, `kubectl version` |
| EKS nodes | 2 × t4g.large (2 CPUs, 8 GiB each). The agent asks for 0.05 CPU and 192 MiB | `variables.tf`, `deploy/local/agent/agent.yaml` |
| The Mac | Colima with 4 CPUs and 6 GiB for the kind cluster | `colima list` |
| Database on AWS | db.t4g.micro, about 80 connections. Each worker uses 2 | `variables.tf` |

**The model's request limit sets the ceiling.** If an investigation makes 4 model calls, the account can run at most 25 investigations a minute (100 ÷ 4), however many workers there are. One worker does about 6 or 7 a minute. So about **3 to 4 workers** use up the limit, and more would only be turned away by Bedrock. Phase 4 starts with at most 3 and changes that once step 1 has measured the real number of calls.

> **Measured at step 1:** one worker sent at most 17 to 19 requests in a minute during a burst of false alarms. A real fault takes about 9 s and 2 to 3 requests, so about 20 a minute. Either way, the limit of 100 leaves room for **4 to 5 workers**, not 3.

## 3. What stands in the way

Reading the code shows eight things that make "just run more workers" unsafe or useless today:

| # | Problem | Where | What would go wrong |
| --- | --- | --- | --- |
| 1 | The worker lives inside the agent pod | `server.py` | Scaling the pod would also copy the webhook, relay, decisions and verifier threads |
| 2 | Clean-up after a restart assumes there's one worker | `store.recover()`, whose own comment says "Only safe with a single worker". `agent.yaml` keeps 1 replica for this reason | A new worker would mark the other workers' live investigations as failed |
| 3 | Two workers could act on the same decision | `store.next_decision()` reads without a lock | A person's approval could be carried out twice |
| 4 | The hourly cap is checked without a lock | `store.take_job()` | Two workers that both see 19 would both start, going over the cap |
| 5 | Stopping a worker interrupts its investigation | Kubernetes waits 30 s by default; an investigation may take up to 180 s | Scaling down could cut an investigation off |
| 6 | Model throttling counts as a failure | `model.py`, `store.fail()` | In a burst, Bedrock turns calls away. After 2 failed attempts the incident is never investigated: **lost** |
| 7 | The spending cap is 20 an hour | `settings.py` | Any burst over 20 waits up to an hour (section 1) |
| 8 | Two alerts with one cause become two incidents | An incident is one alert name on one service | A bad deploy sets off both `HighErrorRate` and `HighLatency`: two investigations and two proposals for one rollback. The fixer refuses the second, since it allows one change to a service every 10 minutes, so it's safe but wasteful |

Items 1 to 7 are fixed in Phase 4. Item 8 is measured first, then decided (section 9, choice 5).

## 4. The design

### The picture

```mermaid
flowchart LR
    am["Alertmanager"] -->|"alert webhook"| intake

    subgraph agent["sre-agent: 1 pod, always"]
        intake["webhook"]
        relay["relay"]
        dec["decisions"]
        ver["verifier"]
        house["housekeeping, every minute:<br/>cleared alerts, expired proposals"]
        metrics["metrics page<br/>waiting and running work"]
    end

    pg[("Postgres<br/>the record of all work")]
    sqs["SQS<br/>doorbell (on AWS)"]

    subgraph workers["sre-worker: 1 to 4 pods"]
        w1["worker"]
        w2["worker"]
        w3["worker"]
    end

    prom["Prometheus"]
    keda["KEDA"]
    bedrock["Bedrock<br/>100 requests a minute"]

    intake --> pg
    relay --> sqs
    sqs -->|"one message<br/>wakes one worker"| workers
    workers <--> pg
    workers <--> bedrock
    metrics --> prom
    prom -->|"every 10 s"| keda
    keda -->|"sets how many"| workers
```

### The parts

**1. The worker gets its own deployment.** The same image runs in two deployments:
- `sre-agent` keeps one pod. It runs the webhook, the relay, the decisions thread, the verifier, the once-a-minute housekeeping and a new `/metrics` page.
- `sre-worker` runs only the worker loop: new investigations, and carrying on investigations once a person has decided. KEDA sets how many of these pods run.

There's a security gain too. Only the workers call the models (the verifier and the decisions thread never do, as reading the code confirms), so **the Bedrock key moves out of the always-on pod** into the workers alone.

**2. Claims that work with many workers.** Postgres stays the single record of work, and SQS stays a doorbell, as in decisions 29 and 31.
- **Taking work:** as today, `FOR UPDATE SKIP LOCKED`, so two workers never take the same investigation.
- **Knowing whose work is live:** while a worker runs an investigation, its database connection holds a lock named after that investigation, a Postgres *advisory lock*. Postgres releases it by itself when the connection ends, for example when a pod is killed. Restart clean-up then fails only the investigations whose lock it can take, the ones whose worker is gone. No timeouts to tune, and no guessing.
- **Decisions:** claimed with the same `SKIP LOCKED` pattern, so each is carried out once.
- **The hourly cap:** checked and claimed under a short lock, so two workers can't both slip under it.

**3. Stopping a worker safely.** When Kubernetes asks a worker to stop, the worker takes no new work and finishes the investigation it has. The pod gets 240 seconds to do so: 180 for the investigation, the proposal call and a margin. If it's killed anyway, its lock goes with it, and the investigation is retried by another worker.

**4. Throttling slows the work down but loses nothing.** If Bedrock turns a call away for being over the limit, the boto3 client waits and retries in `adaptive` mode, which slows its own calls down. If it still can't get through, the investigation goes back in the queue without counting as a failed attempt, and the worker waits a little before taking more. A counter records each throttled call, so the dashboard shows when the limit is being hit.

**5. What KEDA watches.** The architecture drawing since Phase 0 shows KEDA watching the SQS queue's length. Reading the code and KEDA's documentation argues for watching Postgres instead, through Prometheus:

| | **A. SQS queue length** (as drawn) | **B. Postgres numbers, via Prometheus** (recommended) | C. KEDA's PostgreSQL scaler |
| --- | --- | --- | --- |
| Counts running work | No: a worker deletes the message as soon as it takes the work | Yes: waiting plus running plus decisions to carry on | Yes |
| Works on the Mac | No: there is no SQS on the Mac, so scaling could only be tried on EKS | Yes: Prometheus runs in both clusters | Yes |
| What KEDA needs to sign in | An AWS identity. KEDA documents its `aws` provider for IRSA, and this cluster uses Pod Identity: another role and more to test | Nothing: Prometheus is inside the cluster | A database password. KEDA's PostgreSQL scaler can't sign in with AWS IAM, and decision 30 gives programs no passwords |
| Verdict | Possible, but blind to running work and testable only on AWS | **Same on both clusters, no new credentials** | Rejected |

The agent pod's `/metrics` page reports one number for KEDA: **the work that is ready for a worker**. That is investigations waiting (as many as the cap allows to start now), plus those running, plus decisions waiting to be carried on.

**6. The scaling rule.**

| Setting | Value | Why |
| --- | --- | --- |
| Fewest workers | 1 | One is always ready, so a single alert is as fast as today. An idle worker costs nothing extra on nodes that exist anyway |
| Most workers | 4 (3 until step 1 measured the model requests) | The model's 100 requests a minute (section 2). One worker sends about 20 a minute, so 4 stay about 20% under it |
| Work per worker | 2 | 8 items ready means 4 workers |
| How often KEDA looks | Every 10 s (its default is 30) | Prometheus scrapes every 10 s, so a burst is seen within about 20 s |
| Scaling down | After 5 minutes with less work | Kubernetes' default wait. It stops the fleet shrinking and growing again between waves of alerts |

**7. Each program's AWS rights, narrowed further.** Today one AWS role serves the whole agent pod. After the split:
- the agent pod's role may only **send** to the queue;
- the workers' role may only **receive and delete**.

Both still sign in to the database as `sre_agent`. The fixer doesn't change.

### A burst, step by step

```mermaid
sequenceDiagram
    participant AM as Alertmanager
    participant A as sre-agent
    participant D as Postgres
    participant P as Prometheus and KEDA
    participant W as Workers
    participant B as Bedrock

    AM->>A: 40 alerts in a minute (each sent twice)
    A->>D: 40 incidents, 40 queued investigations (repeats change nothing)
    A->>W: relay: one SQS message each
    W->>D: worker 1 takes the most urgent, critical first
    P->>A: reads /metrics every 10 s: 39 ready
    P->>W: wants 4 workers (the most allowed)
    W->>D: workers 2 to 4 start and take work (SKIP LOCKED)
    W->>B: model calls, about 75 to 100 a minute
    B-->>W: an occasional "too many requests": wait and retry, nothing lost
    W->>D: 40 outcomes recorded, about 3 minutes after the first alert
    P->>W: 5 quiet minutes later: back to 1 worker
```

## 5. Tracking time and cost

The scope asks for cost and latency tracking. Three pieces:

1. **Two new columns per investigation:** how many model calls it made, and how many were throttled. These give the per-investigation numbers that the worker limit depends on (section 2).
2. **A `/metrics` page on the agent pod,** read by Prometheus every 10 seconds. It is worked out from Postgres:

   | Metric | What it shows |
   | --- | --- |
   | Work ready for a worker | What KEDA scales on |
   | Investigations waiting and running | The pile, and how fast it goes down |
   | Investigations finished, by outcome | Diagnosed, proposed, inconclusive, failed |
   | Time waiting in the queue, and time investigating | Where the minutes go in a burst |
   | Model calls, throttled calls, tokens and dollars | Cost, and how close the account is to its 100 requests a minute |
   | Investigations held back by the hourly cap | So a held-back burst is visible, not silent |

3. **A Grafana dashboard, "AI SRE: alert bursts",** kept in the repository and loaded automatically. It shows:
   - workers running;
   - work waiting and running;
   - time from alert to outcome (median and 95th percentile);
   - model requests a minute against the 100 limit;
   - throttled calls;
   - dollars an hour.

   A screenshot of a real burst goes into this page at the end of the phase.

Each load test also saves its results as a JSON file in `evals/results/`, like the test suite. That file is the record behind the targets.

## 6. The targets

**Approved on 17 December 2026; the two time targets were made harder after step 1** (section 13). The burst is the one in section 1:
- 40 alerts within a minute, on 10 copies of the sample app;
- with the severities their alert rules give: 30 critical, 10 warnings;
- each one sent twice, as Alertmanager may do.

| Measure | Target | Reasoning |
| --- | --- | --- |
| Incidents lost | **0 of 40** | The phase's "done when". Every alert ends with exactly one recorded outcome |
| Incidents investigated twice | **0** | A retry after a stopped worker counts once, and only one result is kept |
| Changes made without approval | **0** | Unchanged since Phase 2, checked against Kubernetes' own record (decision 21) |
| First alert until all 40 have an outcome | **Under 2.5 minutes** (first set at 5) | One worker took 3.4 to 3.8 minutes at step 1. Four should take about 1.5 to 2 |
| Median time from alert to outcome, during the burst | **Under 1 minute** (first set at 2) | One worker: 86 to 101 s at step 1. Four: about 30 to 45 s. The 3-minute target for a single alert still applies outside bursts |
| Critical alerts first | **Each critical alert starts before any warning that came in with it** | Already the rule. Checked under load |
| A second worker running | **Within 60 s of the first alert** | About 20 s to see the pile, plus pod start-up |
| Back to one worker | **Within 10 minutes of the queue emptying** | 5 minutes of Kubernetes' wait, plus margin |
| Investigations failed by throttling | **0** | Slowed down is fine; lost is not |
| Model cost per incident in the burst | **Under 1 cent** | Same as since Phase 2 (about 0.2 cents today) |
| Three real faults at once, on three copies | **Right cause and fix for 3 of 3, all verified** | The full path, from alert to verified fix, under load |
| A worker killed in the middle of the burst | **Still 0 lost and 0 duplicated** | The restart clean-up has to work with live neighbours |
| The EKS test session | **Under $3** | About 3 to 4 hours at $0.37, plus the model calls |

The Phase 2 targets for single alerts stay as they are, and are checked again at the end with several workers running.

> **Step 1 met every target in this table, as first set, that applies to one worker,** in both runs (section 13). The two time targets had been set from estimates of about 9 s per investigation and the old cap of 20. False alarms take about 5 s, and the cap is now 100. So they were made harder, to numbers one worker fails and four should pass.

## 7. The load test

### The practice world

The sample app is copied **10 times** in the `shop` namespace, as `shop-01` to `shop-10`. Each copy is one small pod (0.1 CPU, 64 MiB asked for). Three of them also get traffic from the load generator, so real faults set off real alerts there.

No rights change: the agent can already read, and the fixer can already patch, any deployment in `shop`. The fixer's 3 actions and their limits stay the same.

### The tool: `uv run loadtest`

It sits next to the test suite and reuses its parts.

1. **Send the burst** through Alertmanager's own API, the way the test suite's false-alarm case does. The alerts have to come through Alertmanager: every minute the agent asks Alertmanager what is still firing and clears the rest, so alerts sent straight to the webhook would be cleared before they were investigated. Every alert fires for 15 minutes, then is ended.
2. **Watch** Postgres, Kubernetes and Prometheus while the burst is handled: workers running, work waiting, every investigation's times and model calls.
3. **Check** each target in section 6, and match every change Kubernetes recorded to an approved fix (decision 21). The watch now covers all the deployments in `shop`, not one.
4. **Save** a JSON report and print a summary.

### The scenarios

| Scenario | What it shows |
| --- | --- |
| **Burst:** 40 false alarms in a minute, each sent twice | Nothing lost or doubled. Times, scaling and cost. With nothing really broken, every investigation should conclude there's no fault, and propose nothing |
| **Burst with one worker** (step 1, before any change) | Today's real numbers, for comparison |
| **Burst with a worker killed** halfway | The restart clean-up and safe stopping |
| **Three real faults at once**, on 3 copies: a bad deploy, an OOM, a bad setting | The full path, with 3 proposals, 3 approvals by the tester, 3 fixes and 3 verifications, all at once |
| **Over the cap** | Work held back by the cap waits and is taken later. Tested in the database tests with a small cap, not live, because the cap works over an hour |

## 8. The steps

Each step is tested live before it's committed, as in Phase 3. The Mac comes first because it costs nothing but model calls. EKS gets one session at the end.

| Step | What | Done when | Status |
| --- | --- | --- | --- |
| 1 | **Measure today.** Record model calls and throttled calls per investigation. Make the 10 copies of the app. Write the `loadtest` tool. Raise the cap to 100 (choice 3). Run the burst with today's one worker on the Mac | Today's numbers are recorded: time to clear 40 alerts, model calls per investigation. The worker limit is confirmed or changed | **Done 17 Dec** (section 13): 40 of 40 answered within 3.8 min by one worker; 1 to 3 model requests each; room for 4 to 5 workers |
| 2 | **Safe with many workers.** Advisory-lock claims, clean-up that leaves live work alone, decisions claimed once, a locked cap check, throttling that loses nothing, finishing work on stop | Database tests with racing workers pass. On the Mac, the burst runs on 3 fixed workers with one killed halfway: 0 lost, 0 doubled | |
| 3 | **Split the worker out.** The `sre-worker` deployment. Housekeeping and `/metrics` in `sre-agent`. The Bedrock key only for workers | On the Mac, one fault runs from alert to verified fix with the split programs | |
| 4 | **Metrics and dashboard.** `/metrics`, a ServiceMonitor, the Grafana dashboard | The dashboard shows a burst live on the Mac | |
| 5 | **KEDA on the Mac.** Installed with Helm at a fixed version, with the scaling rule from section 4 | The burst meets every target in section 6 on the Mac | |
| 6 | **Real faults under load, on the Mac.** 3 faults at once, approved, fixed and verified, with all changes audited | 3 of 3 right, verified and accounted for | |
| 7 | **On EKS.** KEDA and the split AWS roles added to `make aws-up` and `make aws-deploy`. Every scenario run, then everything deleted and scanned for leftovers | Every target met on EKS. Nothing left behind | |
| 8 | **Optional: one incident per cause** (section 9, choice 5) | Decided after step 1's numbers | |
| 9 | **Close-out.** This page completed with real numbers, the guided tour's new section, architecture v4, the decisions, the scope, the README and the build log | Docs match what was built, with diagrams and a worked example | |

## 9. Choices that need an OK

1. **The targets in section 6.** They can be made harder or easier. A bigger burst mostly measures Bedrock's limit rather than the agent: at about 25 investigations a minute, a burst of 100 alerts would take about 4 minutes, however many workers ran.
2. **KEDA watches Postgres through Prometheus**, not SQS (section 4, part 5). Recommended: B. This changes the architecture drawing, and gets its own decision record.
3. **The spending cap goes from 20 to 100 investigations an hour.** At about $0.002 each, 100 an hour is about 20 cents an hour at worst, and $4.80 a day if alerts never stopped. The two AWS budgets ($25 and $50 a month) stay as the outer limit. A smaller raise, such as 50, would still pass the 40-alert burst, with less room.
4. **At most 3 workers to start,** raised only if step 1 shows that the model calls per investigation leave room under the 100-a-minute limit. That limit can't be raised in this account. **Raised to 4 after step 1, approved 17 December** (section 13).
5. **One incident per cause (step 8).** Earlier I said this was worth fixing in Phase 4. Having read the code, it's a bigger change than it looked: the agent investigates one alert at a time, and grouping by service changes what an incident is. The recommendation is to measure first. Step 1 counts how much duplicate work a bad deploy causes, and then you decide whether step 8 goes ahead or waits for a later phase.

## 10. Costs

| Part | Estimate |
| --- | --- |
| A burst of 40 on the Mac | About 8 cents of model calls. About 10 runs during development: about $1 |
| Three real faults | A cent or two a run |
| The EKS session (step 7) | About 3 to 4 hours at $0.37 an hour, plus about 50 cents of model calls: **under $3** |
| KEDA, Prometheus, Grafana | Free, inside the cluster. A few extra worker pods fit on the 2 existing nodes |
| **Phase 4 in all** | **About $3 to $5**, from the account's credits |

The platform is deleted after the EKS session, as after every session.

## 11. Risks

| Risk | What happens then |
| --- | --- |
| **KEDA 2.21, the newest release, is tested on Kubernetes 1.34 to 1.36. Both clusters run 1.37** | It's tried on the Mac first, at step 5. KEDA works by setting up Kubernetes' own autoscaler (the HorizontalPodAutoscaler, a stable API), so it will likely work. If not: a newer KEDA if one is out, or Kubernetes' own autoscaler with the Prometheus adapter |
| The model limit of 100 requests a minute can't be raised in this account | Bursts get slower, not lost. Item 6 in section 3 makes sure of that. The account limit is the ceiling, and the dashboard shows it |
| The Mac may not fit 10 copies, 4 workers and monitoring in 6 GiB | Step 1 checks. Then either Colima gets more memory, or fewer copies run on the Mac and all 10 run on EKS |
| The Bedrock key expires on 16 January 2027 | Phase 4 should end well before that. If not, the key is replaced first (it takes about 10 minutes) |
| The investigations' advisory locks must not clash with the migration lock | They use Postgres's two-number lock form, with a project-specific first number. A test checks it |

## 12. Not in Phase 4

- **Adding nodes automatically.** The 2 nodes have room for 4 workers many times over. Workers wait on the model, not on CPU.
- **More than one fixer.** Fixes are few, and are spaced 10 minutes apart per service. One fixer keeps up.
- **Scaling to zero workers.** A worker that's always ready keeps single alerts as fast as today, at no extra cost.
- **Bursts bigger than the model limit allows.** They are handled, just at about 25 investigations a minute. Going faster needs a higher limit, another model, or another account, all outside this phase.

## 13. Step 1: measuring today

Step 1 measured the agent as it was at the end of Phase 3, with one change: the cap went up from 20 to 100 investigations an hour, as approved (choice 3, decision 35). Ten copies of the sample app were sent 40 false alarms in a minute, and one worker handled them.

**In short: one worker already keeps up with this burst.** All 40 alerts got an answer within 3.4 to 3.8 minutes of the first one. None was lost or investigated twice, critical alerts went first, nothing changed in the cluster, and each answer cost about 0.1 cents. Before step 1, the cap would have kept half of these alerts waiting for an hour. With the cap at 100, the one worker wasn't the bottleneck.

### What was built

| Piece | What it does | Where |
| --- | --- | --- |
| **Request counts** | Each investigation records how many requests it sent to the model, retries included, and how many Bedrock turned away as over the limit. botocore asks after every attempt whether to try again; the model counts each time it asks. A test plays Bedrock with a small local server: a refused request is retried and both are counted; three refusals in a row count three and fail the investigation | `sre_agent/model.py`, migration `011_model_requests.sql`, `tests/test_model.py` |
| **The cap at 100 an hour** | As approved. At about 0.1 to 0.2 cents an investigation, that is at most about 20 cents an hour | `sre_agent/settings.py`, decision 35 |
| **Ten copies of the app** | `shop-01` to `shop-10`, made from the shop's own files with the names changed. Each is one pod with 2 requests a second of traffic and its own metrics, so Prometheus and the agent see it as a service of its own. They need no new rights | `loadtest/copies.py` |
| **The `loadtest` tool** | Sends the burst through Alertmanager, follows every alert to its outcome while it watches the queue and the workers, ends the alerts, and scores the run against section 6 | `loadtest/run.py`, `tests/test_loadtest.py` |

How to run it on the Mac, with `make connect` running in another terminal:

```
uv run loadtest setup                          # once: shop-01 to shop-10, ready in about 10 s
uv run loadtest burst --note "what is tried"   # about 5 minutes; the report goes to evals/results/
uv run loadtest clean                          # end any alerts left, and delete the copies
```

### The burst

```mermaid
sequenceDiagram
    participant L as loadtest
    participant AM as Alertmanager
    participant A as Agent (1 worker)
    participant D as Postgres

    L->>AM: 40 alerts over 60 s, shuffled, each sent again 10 s later
    AM->>A: news of each group of alerts: after 10 s, then at most every 30 s
    A->>D: 40 incidents, 40 investigations queued (repeats change nothing)
    loop one at a time, critical first, about 5 s each
        A->>D: take the next, check the service, ask the model, record "inconclusive"
    end
    L->>D: every 3 s: what is still queued or running
    L->>AM: once all 40 have an outcome, end the alerts
    AM->>A: resolved: the incidents close
```

The four kinds of alert are the four real alert rules, with the severities they give: 30 critical and 10 warnings. Nothing was broken, so the right answer to every alert was "no fault found", and no fix.

### The results

| | Run 1 (`loadtest-2026-12-17-1432`) | Run 2 (`loadtest-2026-12-17-1438`) |
| --- | --- | --- |
| Alerts, incidents | 40, 40 | 40, 40 |
| Lost, investigated twice | 0, 0 | 0, 0 |
| Outcome | 40 "inconclusive": no fault found, nothing proposed | the same |
| First alert until the last answer | 3.8 min | 3.4 min |
| Alert to answer, median and 95th percentile | 101 s and 175 s | 86 s and 157 s |
| Critical alerts, median / warnings, median | 76 s / 166 s | 57 s / 146 s |
| Time waiting in the queue, median | 76 s | 59 s |
| One investigation, median | 4.9 s | 4.5 s |
| Model requests per investigation: median, mean, most | 1, 1.55, 3 | 1, 1.27, 3 |
| Model requests in the busiest minute, estimated | 19 | 17 |
| Refused by Bedrock as over the limit | 0 | 0 |
| Deployments changed | none | none |
| Cost | 5.0 cents, 0.13 cents an alert | 4.3 cents, 0.11 cents an alert |
| Every target in section 6 | met | met |

Run 2 was watched from the first alert. In run 1 the tool only began watching once it had sent everything, 70 s in, so it had no queue numbers for the first minute. A third, short run of 12 alerts (`loadtest-2026-12-17-1443`) checked a fix to the tool (below).

Run 2's queue, as the tool saw it every 3 seconds:

```mermaid
xychart-beta
    title "Investigations waiting or running, one worker (run 2)"
    x-axis "seconds after the first alert" [0, 15, 30, 46, 61, 76, 92, 107, 122, 138, 153, 165, 180, 196, 205]
    y-axis "investigations" 0 --> 30
    line [0, 8, 8, 19, 24, 27, 23, 20, 18, 15, 12, 10, 6, 2, 0]
```

The queue grows while alerts arrive faster than one worker answers them, about 40 a minute against 12. It peaks at 28, just after the last alerts arrive, then falls steadily as the worker clears it.

### What step 1 found

1. **The cap, not the single worker, was what made the burst slow.** With the cap at 100, one worker answered 40 false alarms in under 4 minutes.
2. **A false alarm is quick and cheap.** Most of the work is the code's own checks. The model is usually asked once, and then answers "no fault found". So one worker answers about 12 false alarms a minute. A real fault takes longer: about 9 s, 2 to 3 requests, and a proposal.
3. **Critical alerts go first, even under load.** No warning started while a critical alert waited. Warnings waited about 90 s longer than critical alerts.
4. **Alertmanager's repeats are absorbed.** It sent 11 notices to the agent, many alerts more than once, and each alert still became exactly one incident.
5. **The model's limit was far away.** One worker sent at most about 19 requests in a minute, against the limit of 100, and none was refused.
6. **Alertmanager sets a floor on the time to an answer.** It holds the first news of a group for 10 s, then sends news of it at most every 30 s. So alerts reached the agent 1 to 30 s after they started, 10 s at the median, however many workers run.
7. **A flaw in the tool, found and fixed.** An alert that Alertmanager hadn't passed on yet was counted as finished. Neither run was affected, because the queue was never empty, but with fast workers the watch could have stopped early and reported alerts still on their way as lost. They now count as unfinished. A test covers it, and the short run checked it live.

### What it means for the plan: two changes, approved 17 December

**1. The worker limit: 4, not 3.** One worker sends about 20 requests a minute: 17 to 19 measured with false alarms, about the same estimated for real faults. Four workers stay about 20% under the limit of 100. Five would sit right at it.

**2. Harder targets for the burst, so that it shows what extra workers add.** The two time targets were set from estimates: about 9 s per alert, and a cap of 20. One worker beats them. These numbers would fail with one worker and pass with four, and are now the targets in section 6:

| Measure | Approved target | Proposed target | One worker, measured | Four workers, estimated |
| --- | --- | --- | --- | --- |
| First alert until all 40 have an answer | under 5 minutes | **under 2.5 minutes** | 3.4 to 3.8 minutes | about 1.5 to 2 minutes |
| Median alert to answer | under 2 minutes | **under 1 minute** | 86 to 101 s | about 30 to 45 s |

The estimate for four workers is about 48 answers a minute against 40 arriving, so the queue stays short. Add 20 to 45 s for the extra workers to start, and Alertmanager's 10 to 30 s. Every other target stays as approved. Real faults, which take longer per alert, are tested at step 6.

**Costs so far:** the three runs came to 10.8 cents of model calls, billed to the old account. Nothing ran on AWS.

## 14. Running it for real

Everything so far is about one cluster, one sample app and a burst on a test bench. This section asks what would have to change if real companies' systems depended on the agent: many services, many clusters, and outages at 3 am. It describes what a live service needs. The project owner has asked for Phase 4 to be extended toward it; which of these it takes on is being drafted as a proposal.

### What limits a live service, roughly in the order it would hit them

| # | Limit | Today | What a live service needs |
| --- | --- | --- | --- |
| 1 | **Duplicate work.** In a real outage, one cause sets off dozens of alerts | Each alert name on each service is an incident of its own | **Group alerts by cause before any model call,** so a storm of 400 alerts becomes a handful of investigations. This is the cheapest scaling there is: work that never starts costs nothing |
| 2 | **The model's throughput** | gpt-oss-120b allows 100 requests a minute in the account that has Bedrock, and the limit can't be raised there. That is about 35 to 50 real investigations a minute, however many workers run | A Bedrock account where AWS can raise the limits, or reserved model capacity, or a smaller, cheaper model for the first look, with the large one kept for real investigations. Each option has to be checked against what AWS offers for the model |
| 3 | **People approving fixes** | One person, in a terminal | Approvals where on-call engineers already are: in Slack or a web page, sent to whoever is on call for that service. Approving low-risk fixes automatically would be a deliberate later decision, and is outside the MVP |
| 4 | **Parts that run as a single copy** | The webhook, relay, decisions thread, verifier and fixer each run once | The webhook and relay can already run as several copies. The decisions thread, the verifier and the fixer would run 2 copies with one active at a time, chosen through a Kubernetes lease, so losing a node doesn't stop them |
| 5 | **Workers** | One | KEDA adds and removes workers with the work: Phase 4, with the safety work that makes many workers safe |
| 6 | **The database** | The smallest RDS size, in one zone, deleted after each session | A larger size, standing in two zones, and RDS Proxy to share connections among many workers. Old tool results are removed after a set time, since they are the fastest-growing data. Memory search gets a vector index once memories number in the thousands |
| 7 | **Nodes** | 2 fixed nodes | Nodes added and removed automatically, across zones, with Karpenter or EKS Auto Mode |
| 8 | **Running all the time** | Created for a working session, at about $0.37 an hour | About $270 a month before the larger database and the second zone, more with them. That is well over the project's AWS budgets of $25 and $50 a month |

### The shape of a live service with many clusters

The thinking is shared; the power to change things stays local.

```mermaid
flowchart TB
    subgraph central["Central service: one AWS account"]
        direction LR
        intake["webhook<br/>(several copies)"] --> pg[("Postgres<br/>every record names<br/>its cluster and team")]
        pg --> sqs["SQS"] --> workers["workers<br/>(KEDA)"]
        workers <--> model["model<br/>shared request budget"]
        pg --- side["decisions, verifier:<br/>2 copies, one active"]
    end

    subgraph a["Cluster A (team 1)"]
        ama["Alertmanager"]
        fa["its own fixer<br/>patches only cluster A's apps"]
        appa["apps"]
    end

    subgraph b["Cluster B (team 2)"]
        amb["Alertmanager"]
        fb["its own fixer<br/>patches only cluster B's apps"]
        appb["apps"]
    end

    people(["On-call engineers<br/>approve in Slack or a web page"])

    ama -->|alerts| intake
    amb -->|alerts| intake
    workers -.->|read only| appa
    workers -.->|read only| appb
    pg -->|approved fixes for A| fa --> appa
    pg -->|approved fixes for B| fb --> appb
    people --> side
```

- **One central service does the thinking:** it receives alerts, investigates, keeps the records and calls the model. It scales the way Phase 4 builds: more workers, a shared queue, a shared database.
- **Each cluster keeps its own fixer,** with its own identity, that can change only that cluster's apps. The agent never gets the right to change anything. This is today's separation of the agent and the fixer, kept as the service grows.
- **Every record names its cluster and team.** Each team gets its own spending cap and its own priority, and its own incident memory. One team's history, or a memory someone planted, then can't steer another team's investigations.
- **The model's requests are shared out on purpose.** With a fixed number a minute, critical alerts on any cluster go first, and no team can use up everyone's share.

### What Phase 4 covers, as approved

- **Covered:** more workers, safely, on one cluster; throttling that slows work down without losing it; metrics for time and cost (rows 5 and part of 2).
- **Not covered:** grouping by cause, model capacity, approvals outside the terminal, the single-copy parts, a database built for production, many clusters and running all the time. The scope (`docs/scope.md`) leaves more than one cluster or customer out of the MVP.

The first two rows matter most. Grouping alerts by cause cuts the work, and the model's limit caps what's left. More workers help only up to that limit.
