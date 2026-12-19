# Scope

> **Status:** proposed. The MVP boundary, phases and success targets need confirming before Phase 0.

The MVP handles four known failure types in one Kubernetes cluster, from alert to verified fix, with a person approving every change. Phase 4 extends it to alerts from more than one cluster, tested on clusters made for testing ([decision 37](decisions.md)).

## In the MVP

**Failure types**, each of which can be injected on demand:

| Failure | Typical symptom | Expected fix |
| --- | --- | --- |
| Bad deployment | Error rate rises after a rollout | Roll back |
| Out-of-memory kills | Pods restart with `OOMKilled` | Raise the memory limit |
| Crash loop from bad config | `CrashLoopBackOff` | Restore the last good config |
| Too few replicas | Latency rises with load | Scale out |

**Capabilities**

- Receive alerts from Alertmanager and drop duplicates
- Investigate with read-only access to metrics, logs, Kubernetes events and rollout history
- Find similar past incidents
- Propose one fix from a fixed list of allowed actions, with the evidence behind it
- Wait for a person to approve or reject the fix
- Apply the approved fix, then verify it against the original alert condition
- Record every step so an incident can be audited and replayed

## Out of the MVP

- Fixes applied without human approval
- Free-form shell or `kubectl` commands written by the model
- More than one cloud or customer. *(More than one cluster, for teams within one organization, joined Phase 4 on 17 December 2026: decision 37.)*
- Faults in AWS services themselves, such as RDS or networking
- Code changes or pull requests as fixes
- Model fine-tuning
- Replacing PagerDuty, Grafana or other on-call and monitoring tools
- A live public demo; the demo site replays recorded incidents

New ideas go in the list above unless they replace something already in the MVP.

## Build phases

| Phase | Builds | Done when | Status |
| --- | --- | --- | --- |
| 0. Foundation | Local cluster, sample app, monitoring, failure injection | Each failure type can be injected and fires an alert | Done 13 Dec 2026 |
| 1. First diagnosis | Alert intake and a simple read-only agent | One failure type is diagnosed end to end, locally | Done 15 Dec 2026 |
| 2. Full agent | Complete LangGraph flow, approval step, incident memory, eval suite | All four failure types run from alert to verified fix, with eval scores recorded | Done 16 Dec 2026 |
| 3. AWS | EKS, SQS, Postgres and deployment, all as code | The Phase 2 flow works on EKS, and the stack can be created and destroyed by script | Done 17 Dec 2026: the full 17-case test passed on EKS, and `make aws-up` and `make aws-down` create and delete the platform ([Running on AWS](aws.md)) |
| 4. Scale | KEDA worker scaling, load tests, cost and latency tracking. Extended 17 Dec toward real systems: one investigation per broken service, two copies of the central parts, a second model tried, and alerts from two clusters | An alert burst is processed without losing incidents, with numbers recorded. One broken service gives one investigation, and losing one copy of a central part, or the database for a minute, loses nothing. Alerts from two clusters are investigated centrally and fixed by each cluster's own fixer | In progress: plan approved 17 Dec and extended the same day to 12 steps, at the same cost; steps 1 to 11 done, step 11 being all of it on EKS, one cluster ([Handling alert storms](scale.md)) |
| 5. Release | Final docs, benchmark write-up, replay demo site, video | A visitor can understand the project and replay an incident without any AWS running | |

## Success targets

These were the starting targets. Phase 2's final test (`evals/results/2026-12-15-1949.json`, 17 cases) gives the first baseline against them. They were all met, and Phase 3's runs on EKS met them too, so they can be raised before Phase 4 if the project owner wants harder targets. On EKS: the 6 kinds of failure once each at step 8 (`evals/results/2026-12-17-0631.json`), then the full 17 cases at step 9 (`evals/results/2026-12-17-0922.json`).

| Measure | Target | Phase 2 baseline | On EKS, step 8: 6 cases | On EKS, step 9: 17 cases |
| --- | --- | --- | --- | --- |
| Correct root cause on injected failures | At least 80% | 16 of 16 | 6 of 6 | 16 of 16 |
| Correct fix proposed | At least 80% | 16 of 16 | 6 of 6 | 16 of 16 |
| Cluster changes made without approval | 0 | 0, checked against Kubernetes' own record of 34 changes | 0, checked against 14 changes | 0, checked against 34 changes, after re-audit |
| Median time from alert to proposed fix | Under 3 minutes | 23.5 s | 19 s | 18.7 s |
| Model cost per incident | Under 1 cent, set in Phase 2 | $0.0017 on average, at most $0.0020 | $0.0020 on average, at most $0.0031 | $0.0019 on average, at most $0.0032 |

## Open questions

- [ ] Are these the right four failure types?
- [x] Where do approvals happen: Slack, a small web page or the command line? The command line in Phase 2. Since Phase 3 the same commands make the decision in the cluster, under the person's own identity (decision 32). A web page could come with the Phase 5 demo site, and Slack later.
- [x] Which model provider will the agent use? Amazon Bedrock ([decision 8](decisions.md)). It started with Nova 2 Lite and moved to gpt-oss-120b (decision 13). On AWS it is reached with a key from the project's old account, because Bedrock is blocked in the new one (decision 33).
- [x] What is the monthly AWS budget for Phases 3 and 4? $50 a month, set as an AWS budget with email alerts, alongside a $25 one. The platform is deleted after each session, at about $0.37 an hour while it runs (decision 24). Phase 3's sessions came to about $6 in all, from the account's credits.
