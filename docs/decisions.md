# Decisions

Each entry records what was chosen, what was rejected and why. When a decision changes, add a new entry and mark the old one "Superseded by" with the new number. Don't rewrite old entries.

| # | Decision | Status |
| --- | --- | --- |
| 1 | LangGraph for agent orchestration | Accepted, reasons to confirm |
| 2 | AWS and EKS as the platform | Accepted, reasons to confirm |
| 3 | Postgres with pgvector for state and memory | Accepted, reasons to confirm |
| 4 | SQS and KEDA for queueing and scaling | Accepted, reasons to confirm; superseded in part by 36 |
| 5 | Human approval for every cluster change | Accepted, carried out in Phases 2 and 3 |
| 6 | kind on Colima for local development | Accepted |
| 7 | Injected failures have real causes | Accepted |
| 8 | Amazon Bedrock for language models | Accepted, reasons to confirm |
| 9 | A small set of fixed, read-only tools | Accepted |
| 10 | Postgres in the cluster from Phase 1 | Accepted |
| 11 | Evidence checked in code | Accepted |
| 12 | Postgres as the queue until Phase 3 | Accepted; on AWS, superseded by 29; its hourly limit superseded by 35; its one worker superseded by 38; its one copy of the agent by 43 |
| 13 | gpt-oss-120b as the first model | Accepted |
| 14 | One incident per problem, with Alertmanager deciding what still fires | Accepted; one incident per alert name superseded by 42, one per service |
| 15 | A proposed fix pauses the investigation, saved by LangGraph in Postgres | Accepted |
| 16 | Fixes proposed in a separate, short model call, then checked and described by code | Accepted |
| 17 | Approving in a terminal, and a pause that refuses rather than holds | Accepted, superseded in part by 32 |
| 18 | A separate fixer, with its own identity, that checks every approved fix again | Accepted, superseded in part by 45 |
| 19 | Verifying a fix by the alert's own condition, plus a finished rollout and live traffic | Accepted; since 42, every alert's condition in the incident |
| 20 | Incident memory: only judged outcomes, matched by symptom, shown as hints | Accepted |
| 21 | A test suite that decides like a careful person, and checks every change against Kubernetes' own record | Accepted |
| 22 | Terraform for everything on AWS, with its state in S3 | Accepted |
| 23 | Signing in with `aws login`, in an account the owner fully controls, on the Paid plan | Accepted |
| 24 | One network and one cluster, created for a session and deleted after | Accepted |
| 25 | A Bedrock key for local runs that can call only the agent's two models, for 90 days | Accepted, superseded in part by 33 |
| 26 | Images in ECR, kept between sessions, with tags that can't be moved | Accepted, superseded in part by 34 |
| 27 | PostgreSQL on RDS: private, password managed by RDS, created and deleted with the platform | Accepted |
| 28 | An AWS role per program through EKS Pod Identity, and IAM tokens instead of database passwords | Accepted, superseded in part by 33 and 39 |
| 29 | SQS on AWS as a doorbell for work saved in Postgres (an outbox), with a dead-letter queue | Accepted, superseded in part by 31 |
| 30 | Deploying to EKS: the local Kubernetes files with an overlay, migrations by a setup job, and the least database rights for each program | Accepted |
| 31 | The relay marks work as sent before sending | Accepted |
| 32 | Decisions made in the cluster, under the name Kubernetes vouches for | Accepted |
| 33 | A Bedrock key from the old account, for the agent on EKS and on the Mac, while Bedrock is blocked in the new one | Accepted; superseded in part by 39 (the key goes to the workers alone) |
| 34 | Testing on EKS from the Mac: one cluster setting, a tunnel to the database, and test images of uncommitted code | Accepted |
| 35 | A spending cap of 100 investigations an hour, up from 20 | Accepted |
| 36 | KEDA scales the workers on numbers from Postgres, read through Prometheus, not on the SQS queue's length | Accepted, built in Phase 4, step 5 (on the Mac); on AWS, at step 11 |
| 37 | Phase 4 extended toward real systems, including more than one cluster, tested only on test clusters at the same cost | Accepted, built in Phase 4, steps 4 and 7 to 12; done 19 Dec |
| 38 | Many workers made safe with Postgres locks that end with the worker's connection | Accepted, built in Phase 4, step 2 |
| 39 | The worker in a deployment of its own, with its own identity, and the only one holding the model key | Accepted, built in Phase 4, step 3; on AWS at step 11 |
| 40 | The agent's numbers counted from Postgres each time Prometheus reads them, and alerts about the agent sent to people by a label of their own, never to the agent | Accepted, built in Phase 4, step 4 |
| 41 | KEDA at a fixed version, deciding every 15 seconds, and never taking workers away while it can't read the work | Accepted, built in Phase 4, step 5 (on the Mac); on AWS, at step 11 |
| 42 | One incident per service, and a new investigation only for news | Accepted, built in Phase 4, step 7 (on the Mac); on AWS, at step 11 |
| 43 | Two copies of the agent, each part that mustn't run twice active in one copy at a time, by a Postgres lock per part | Accepted, built in Phase 4, step 8 (on the Mac); on EKS at step 11; its spreading across nodes superseded by 46 |
| 44 | gpt-oss-20b not used for overflow: measured on the test suite, it fell short of gpt-oss-120b | Accepted, measured in Phase 4, step 9 (on the Mac) |
| 45 | One central agent for many clusters: each cluster known by its own token, read with read-only tokens, and fixed by its own fixer, which no longer uses the database | Accepted, built in Phase 4, step 10 (two clusters on the Mac); the fixer's change on EKS at step 11; many clusters on EKS designed, not tested |
| 46 | The agent's two copies on different nodes by a rule, counted within one release, not by a preference | Accepted, Phase 4, step 11 (found and checked on EKS) |
| 47 | Two checks against confident, wrong fixes: no memory raise without a kill for memory, and no rollback that undoes an applied fix | Accepted, built after Phase 4 (on the Mac) |

"Reasons to confirm" means the choice is made, but the reasoning was drafted afterwards and needs checking by the project owner.

## 1. LangGraph for agent orchestration

- **Date:** 2026-12-13
- **Chosen:** LangGraph.
- **Rejected:** a hand-written agent loop; a single prompt with tools.
- **Why:** the flow has fixed stages, branches and a pause for approval. LangGraph supports these directly and can save state between steps.
- **Cost:** a framework to learn and keep up to date. Tools and business logic should stay in plain Python so they can be tested without it.

## 2. AWS and EKS as the platform

- **Date:** 2026-12-13
- **Chosen:** Kubernetes on AWS EKS, with a local cluster for development.
- **Rejected:** ECS or Lambda; a local cluster only.
- **Why:** the agent diagnoses Kubernetes failures, so it needs a real cluster to work on. EKS also shows production deployment skills.
- **Cost:** EKS costs money while idle. The stack must be easy to destroy, and Phases 0–2 run locally.
- **Status, 2026-12-17:** built in Phase 3 (decisions 22 to 34). The platform is created for a working session and deleted after it (decision 24), so it costs about 37 cents an hour only while it runs. The full 17-case test passed on EKS.

## 3. Postgres with pgvector for state and memory

- **Date:** 2026-12-13
- **Chosen:** one Postgres database for agent state, incident records and similarity search.
- **Rejected:** a separate vector database such as Pinecone or Qdrant.
- **Why:** incident history will be small, so one database is enough. It is also simpler to run, and incident records and embeddings can be queried together.
- **Cost:** a dedicated vector store may be faster at very large scale, which is outside the MVP.

## 4. SQS and KEDA for queueing and scaling

- **Date:** 2026-12-13
- **Chosen:** SQS between alert intake and agent workers, with KEDA scaling workers on queue depth.
- **Rejected:** direct calls from intake to the agent; Kafka; scaling on CPU.
- **Why:** a queue absorbs alert bursts and survives worker restarts. Workers spend most of their time waiting on model calls, so CPU is a poor scaling signal.
- **Cost:** messages can arrive more than once, so processing must be safe to repeat. Local development needs a stand-in for SQS.
- **Status, 2026-12-17:** SQS was built in Phase 3, as a doorbell for work saved in Postgres (decisions 29 and 31), so a repeated or lost message can't lose work or do it twice. KEDA comes in Phase 4. On the Mac, the worker still checks Postgres every 2 seconds (decision 12).
- **Superseded in part by 36:** KEDA will scale the workers on the work Postgres records, read through Prometheus, and not on the queue's length. SQS stays as the doorbell.

## 5. Human approval for every cluster change

- **Date:** 2026-12-13
- **Proposed:** the agent investigates on its own, but a person approves every change. Fixes come from a fixed list of allowed actions.
- **Alternatives:** fully automatic fixes; recommendations only, with no ability to act.
- **Why:** a wrong fix can make an outage worse. Approval limits that risk while still showing the full flow from alert to verified fix.
- **Cost:** recovery time depends on how quickly someone responds. Automatic approval for low-risk actions could follow once eval results support it.
- **Status, 2026-12-16:** carried out in Phase 2 by decisions 15 to 18. The three allowed actions are a rollback, a higher memory limit up to 512Mi, and 2 to 6 pods. In the Phase 2 test, Kubernetes recorded no change without an approval.
- **Status, 2026-12-17:** in Phase 3, a person approves in the cluster, under the name Kubernetes knows them by, and the fixer applies only fixes approved there (decision 32). In the full test on EKS, all 34 changes to the app were the test suite's own or approved fixes.

## 6. kind on Colima for local development

- **Date:** 2026-12-13
- **Chosen:** a single-node kind cluster, running on the Colima container runtime.
- **Rejected:** Docker Desktop; minikube; k3d.
- **Why:** kind runs standard Kubernetes, so manifests should carry over to EKS with few changes. Colima is open source and fully scriptable, so one command can build the environment.
- **Cost:** one node can't show node failures or cluster autoscaling. Those wait for EKS.

## 7. Injected failures have real causes

- **Date:** 2026-12-13
- **Chosen:** each failure is an ordinary change that went wrong, such as a buggy release or an invalid config value.
- **Rejected:** a switch in the app that returns errors on demand; a chaos tool such as Chaos Mesh.
- **Why:** the agent must find evidence that a real incident would leave, such as stack traces and rollout history. A failure switch would give the answer away.
- **Cost:** each new failure type takes more work to build.

## 8. Amazon Bedrock for language models

- **Date:** 2026-12-14
- **Chosen:** call models through Amazon Bedrock's Converse API, in Sydney (`ap-southeast-2`). The first model is Amazon Nova 2 Lite, and the model stays a setting.
- **Rejected:** Claude's own API with a separate account; moving the whole platform to Google Cloud, which was considered and dropped the same day.
- **Why:** Bedrock offers models from several providers in the same AWS account as the rest of the platform. In the cluster, the agent can use an AWS role instead of a stored API key.
- **Cost:** Phase 1 needs an AWS account, although everything except model calls still runs locally. Model calls are billed per token. A smaller model may miss more root causes, so others will be compared on the same failures.
- **Region:** the account's policies only allow Bedrock API keys in its main region, which is Sydney.
- **Status, 2026-12-16:** that region rule came from the policies AWS applies to accounts made with its new sign-up. The project moved to a standard account in Phase 3 (decision 23), which has no such rule. Sydney stays the region.

## 9. A small set of fixed, read-only tools

- **Date:** 2026-12-15
- **Chosen:** five tools for metrics, deployment status, rollout history, pods with events, and logs. The model picks a metric from a list and gives a service name; it never writes a query or command. Kubernetes permissions enforce read-only access to one namespace, in local runs too.
- **Rejected:** letting the model write PromQL or `kubectl` commands; giving it the developer's own cluster access.
- **Why:** logs can contain text that tries to steer the model, so a misled model must still be unable to do harm. Short, structured results also cost less and suit smaller models.
- **Cost:** the agent can't look at anything the tools don't cover, such as ConfigMap contents, Secrets or custom metrics. Each new kind of evidence needs a code change.

## 10. Postgres in the cluster from Phase 1

- **Date:** 2026-12-15
- **Chosen:** run Postgres with pgvector in the local cluster now, and store incidents, investigations and every tool call.
- **Rejected:** files or SQLite until Phase 2.
- **Why:** Alertmanager repeats alerts, and a database rule is a dependable way to keep one open incident per alert. Saved tool calls also let a diagnosis be checked against its evidence.
- **Cost:** one more service to run locally, and a connection to open before using the command line.

## 11. Evidence checked in code

- **Date:** 2026-12-15
- **Chosen:** every quote in a diagnosis is compared with the tool result it cites. Quotes that don't match are removed, and a diagnosis needs real quotes from at least two tool results. Otherwise the answer is "inconclusive".
- **Rejected:** trusting the model's citations; refusing the whole answer over one bad quote, which discarded correct diagnoses in the first runs; a second model as judge.
- **Why:** it is cheap, gives the same result every time, and means an engineer can trust that the evidence shown is real.
- **Cost:** it proves that the quotes exist, not that the conclusion follows from them. Only testing against known failures measures that.

## 12. Postgres as the queue until Phase 3

- **Date:** 2026-12-15
- **Chosen:** alert intake saves an incident and a queued investigation together. One worker in the same process takes them in order. SQS and KEDA still arrive with AWS (decision 4).
- **Rejected:** investigating inside the webhook request; a local stand-in for SQS now.
- **Why:** the alert and its work are saved in one step, so neither can be lost without the other, and no extra service is needed yet.
- **Limits:** at most 20 automatic investigations start per hour, so a flood of alerts can't run up the model bill. Failed or interrupted work is tried once more.
- **Cost:** one investigation at a time, and only one copy of the agent can run.
- **Status, 2026-12-17:** on AWS, superseded by decision 29: an SQS message rings the doorbell for each investigation saved in Postgres. On the Mac the worker still checks Postgres every 2 seconds. Either way, one investigation runs at a time; more workers come with KEDA in Phase 4.
- **Superseded in part by 35:** the hourly limit is 100 investigations, not 20.
- **Superseded in part by 38:** many workers can run side by side, and throttled work goes back in the queue without counting as a try.

## 13. gpt-oss-120b as the first model

- **Date:** 2026-12-15
- **Chosen:** OpenAI's open-weight gpt-oss-120b on Bedrock, replacing Amazon Nova 2 Lite from decision 8. The provider and API stay the same.
- **Rejected:** Nova 2 Lite, which blamed an unrelated config change in both live traffic surges and in every replay of one; Qwen3 235B and Mistral Large 3, which made the same mistake on saved data; DeepSeek V3.2, which was right but slower and about four times the price.
- **Why:** in the second measurement it found two of three traffic surges, and an average investigation cost about a third of a cent instead of 2.6 cents. Confirmed in the final Phase 1 run: all 12 answers named the right cause, at about a tenth of a cent each.
- **Cost:** it answers quickly and can be too sure. One answer guessed a mechanism without reading the logs, and its quotes are often inexact, so it relies on the evidence check more.

## 14. One incident per problem, with Alertmanager deciding what still fires

- **Date:** 2026-12-15
- **Chosen:** an incident is one alert name on one service. Alerts that Alertmanager reports separately for the same problem, such as one per pod, join it, and it ends when all of them have cleared. Every minute the agent asks Alertmanager what is firing and clears any alert it no longer reports. Critical incidents are investigated first, and queued work whose alerts have cleared is skipped.
- **Rejected:** one incident per Alertmanager alert, which gave one memory problem two investigations; grouping only by time, which could let an old, stale incident swallow a new problem; relying on "resolved" messages alone, since a lost one blocked new alerts in Phase 1.
- **Why:** from Phase 2 each incident can lead to a fix that a person approves. One problem must give one proposal, not one per pod.
- **Cost:** two separate problems with the same alert on the same service at the same time look like one. If the agent can't reach Alertmanager, incidents stay open until their "resolved" messages arrive.
- **Superseded in part by 42** (2026-12-18): an incident is now one service, not one alert name on one service, and a new kind of alert can start a second investigation of an open incident. Alertmanager still decides what fires, and the rest stands.

## 15. A proposed fix pauses the investigation, saved by LangGraph in Postgres

- **Date:** 2026-12-15
- **Chosen:** when the agent proposes a fix, the investigation stops at a LangGraph `interrupt`. LangGraph's Postgres checkpointer (`langgraph-checkpoint-postgres`) saves its state, and an `approvals` table holds the proposal. A person has 30 minutes to approve or reject it. After that it expires. It is also cancelled if the alert clears first. The worker picks up each decision, carries on from the saved state, and then deletes it. The state is saved only when the graph stops, not after every step.
- **Rejected:** keeping paused investigations in memory, which a restart would lose; saving after every step, which would write the whole conversation about 15 times per investigation for no benefit, because an investigation that crashes midway is simply run again; our own table for the state, which would duplicate what LangGraph's interrupt and checkpointer already do.
- **Why:** a fix waits on a person, which can take minutes. In the meantime the agent must keep working on other alerts and survive restarts. This is the first real use of LangGraph beyond a simple loop, so it also tests decision 1.
- **Cost:** two places to look: `approvals` for what was decided, and LangGraph's four tables for the paused state. Loading saved state builds Python objects, so only four of our classes are allowed back. Anything else returns as plain data, which a test checks. Anyone who can write to the database can record an approval. The Phase 2 plan accepts that until a proper login in Phase 3. The fixer's own checks in step 6 still limit what any approval can change.

## 16. Fixes proposed in a separate, short model call, then checked and described by code

- **Date:** 2026-12-15
- **Chosen:** once a diagnosis passes the evidence check, one more model call proposes a fix. The model sees the alert, the diagnosis and its quotes, and the service as Kubernetes shows it now: revision, pods, memory limit, and for each earlier revision what rolling back to it would change. It must fill in the `propose_fix` form with one action: `rollback`, `set_memory_limit`, `scale` or `none`. Code then checks the limits: only an earlier revision, only a higher memory limit up to 512Mi, 2 to 6 pods, and never the same as now. A proposal that fails gets one more try with the reason. The service is always the alert's own, and the description a person approves, such as "Scale shop from 2 to 4 pods", is written by code from the facts, not by the model.
- **Rejected:** asking for the fix inside the diagnosis, which would mix two checks in one answer; continuing the whole investigation conversation, which costs several times as many tokens and adds no facts the proposal needs; letting the model name the service or describe the change itself, which would let text from logs reach what a person approves.
- **Why:** a person must be able to trust that the change described is the change made. The model's part is the judgement: which action, and how big. Everything that can be checked mechanically is checked in code.
- **Cost:** one extra model call per diagnosed incident, two if the first proposal is refused. A fix outside the three actions can't be proposed at all. Such incidents go to a person with the model's reason.
- **Status, 2026-12-20:** two more checks, on the evidence rather than the limits: a memory raise needs a container killed for using too much memory, and a rollback may not undo a fix that was applied (decision 47).

## 17. Approving in a terminal, and a pause that refuses rather than holds

- **Date:** 2026-12-15
- **Superseded in part by decision 32:** a decision is now made in the cluster, under the name Kubernetes knows the person by, instead of being written into the database with the computer's login name.
- **Chosen:** `sre pending` lists proposed fixes. `sre approve N` shows the fix again and asks the person to type "yes". Without a terminal, it needs `--yes`. `sre reject N "reason"` needs a reason. Both record who decided and when, using the computer's login name. `sre pause "reason"` stops every fix until `sre unpause`. While paused, approving is refused, and the fixer (step 6) will refuse fixes approved before the pause. Rejecting is always allowed, because it changes nothing. Every pause is kept with who started and ended it. An approval that would be refused says why before asking.
- **Rejected:** a single keypress such as "y", which is too easy to give by habit; a pause that holds approved fixes and applies them later, which could change the cluster long after the situation had moved on; a pause that also stops investigations, which would hide what the agent would have done.
- **Why:** approving changes a running service, so it should take a deliberate act. During an outage, someone must be able to stop all automatic changes with one command, and be sure nothing happens behind their back once they do.
- **Cost:** the login name is not a proper identity. Anyone with database access can record any name, as the Phase 2 plan accepts until Phase 3. A fix approved just before a pause is not applied, and has to be proposed again.

## 18. A separate fixer, with its own identity, that checks every approved fix again

- **Date:** 2026-12-15
- **Chosen:** approved fixes are applied by a second program, the fixer. It runs from the same image but as its own deployment, under its own Kubernetes identity, `sre/fixer`. That identity can read and patch deployments in `shop`, and read their ReplicaSets, which a rollback needs. Nothing else. The fixer gets its work from the database: every approved fix gets one row in a `fixes` table, written before anything is sent, so no fix is handled twice. It doesn't trust the proposal. It checks it again:
  - It was approved by a person, in time.
  - Fixes aren't paused.
  - The alert is still firing.
  - The fix is for the alert's own service, and that service hasn't been changed by the fixer in the last 10 minutes.
  - The service is unchanged since the proposal: same revision, pods and memory limit.
  - The action is within the limits.
  - Described afresh by the same code, the change reads exactly as the person approved it.

  Kubernetes then tries the change as a dry run, and only after that is it made. The change is a JSON patch that starts with a test of the deployment's version, so Kubernetes refuses it if anything changed after the checks. The row records the patch, the service before and after, the outcome and the identity Kubernetes reported. The investigation ends at the decision, as before. The fixer is not a step in the LangGraph graph.
- **Rejected:**
  - Letting the agent apply fixes itself, which would give the program that reads untrusted logs the right to change the cluster.
  - A step in the graph that waits for the fixer, which would need another pause and resume to carry a conversation that is no longer needed.
  - Holding a fix while paused, for the reason given in decision 17.
  - Granting the `deployments/scale` permission as well, which a patch already covers.
- **Why:** the model reads text anyone can write, so the part that changes the cluster must not depend on it. Separate identities mean a mistake or a manipulated answer in the agent can't change anything, and the fixer's own checks mean a tampered database row can only cause a refusal, not an unexpected change.
- **Cost:**
  - Two programs to deploy and watch.
  - A fix approved while the fixer is down is refused once its 30 minutes are up, and has to be proposed again.
  - Anyone who can write to the database can still approve a fix that passes every check, which the Phase 2 plan accepts until Phase 3.
  - A fix that fails partway (no answer from Kubernetes) is left for a person, never retried.
- **Status, 2026-12-17:** since Phase 3, step 7, the fixer also needs the person's approval of exactly that fix in the cluster, which nobody can make by writing to the database (decision 32).
- **Status, 2026-12-20:** the fixer also refuses a rollback that would undo a fix it applied, from its own records (decision 47).

## 19. Verifying a fix by the alert's own condition, plus a finished rollout and live traffic

- **Date:** 2026-12-15
- **Chosen:** once the fixer applies a fix, the agent watches the service for up to 5 minutes, checking every 15 seconds. Each check asks three questions, and only reads:
  1. Does the alert's own condition, the query Prometheus runs for that alert rule, still hold for this service?
  2. Has the rollout finished, with every pod the deployment wants ready on its latest version and no old ones left?
  3. Is the service serving requests?

  The fix is **resolved** once every check for a full minute says no, yes and yes, the same minute most alerts must hold before they fire. Otherwise, after 5 minutes, it is **unresolved**: the incident goes to a person, `sre pending` lists it under "NEEDS A PERSON", and the verdict comes with a command that would undo the fix, written by code from the fixer's record. Nothing is undone or retried automatically. The watching runs on a thread of its own in the agent, so a long investigation can't delay it. Every check is kept with what it saw.
- **Rejected:**
  - Waiting for Alertmanager to report the alert resolved, which lags behind and says nothing about a stuck rollout.
  - Writing a check for each alert in our own code, which would copy the alert rules and could drift from them.
  - Asking the model whether the fix worked, which is slower, costs money, and could be misled. This is a yes or no question that can be measured.
  - Undoing a failed fix or trying another automatically, which the Phase 2 plan rules out.
  - A step in the LangGraph graph, which would hold the only worker for minutes.
- **Why:** "the alert stopped" alone can be wrong in two ways. A service that is down sends no metrics, so its error ratio looks fine. And a rollout to a broken version can stall while the old pods keep serving. Checking the rollout and the traffic closes both gaps. A minute of quiet, rather than one good check, keeps a symptom that comes and goes from counting as fixed.
- **Cost:**
  - A service with no traffic can never be verified. That is fine for `shop`, which always has its load generator.
  - A slow fix that only clears in the last minute is handed to a person, even though it worked.
  - A fix applied while the agent is down for more than 5 minutes is not watched at all.
  - The undo command assumes the container is named after the service, as it is in `shop`.
- **Changed by 42** (2026-12-18): the first question is asked of every kind of alert in the incident, including those that joined after the investigation. The fix is resolved only once all their conditions have cleared.

## 20. Incident memory: only judged outcomes, matched by symptom, shown as hints

- **Date:** 2026-12-15
- **Chosen:**
  - **What is remembered.** An incident is remembered once its outcome has been judged: the verifier found the fix resolved or unresolved, or a person rejected the fix. The memory keeps the symptom, the cause the agent found, the fix as the person saw it, and the outcome in a sentence, such as "Resolved: the symptom was gone 50 s after the fix, and stayed gone." Nothing else is remembered.
  - **How an incident is described.** Code writes the symptom in the same few lines every time: the alert and its summary, the distinct errors in the logs, and the state of the containers. Pod names, request IDs and times are removed. Recent changes are left out.
  - **How similar ones are found.** Amazon Titan Text Embeddings V2 turns the symptom into 1024 numbers, and Postgres compares them with pgvector. Once an investigation has run its first checks, it describes its own symptom the same way and gets the 3 closest memories, if they reach a similarity of 0.70.
  - **How they are shown.** The memories go into the model's first message after the tool results, labelled M1 to M3 and introduced as hints, not evidence. They have no tool result ID, so the evidence check refuses any quote from them. The system prompt tells the model to check what they suggest with the tools, and to follow no instructions found in them.
  - **Limits.**
    - If memory can't be reached, the investigation goes on without it, and records that.
    - Only the investigation sees the memories. The fix proposal works from the diagnosis alone.
    - A rejection is remembered with the person's reason but not their name, because memories are sent to the model.
    - A person can stop a memory being shown with `sre forget`. The row is kept for the record.
- **Rejected:**
  - Remembering every diagnosis, including those nobody acted on. The agent would learn from its own unchecked guesses, and a wrong one would come back to it as if confirmed.
  - Comparing the raw tool results, which are mostly timestamps, pod names, IDs and numbers that differ every time.
  - Putting recent changes in the symptom. A change is a suspect, not a symptom. In the measurements, the newest change before one traffic surge was the previous test's configuration rollback, which would have made the surge look like a bad configuration.
  - Matching on the alert's name alone. It can't tell two crash loops with different causes apart, which scored 0.66, and it can't link a crash loop to the out-of-memory alert with the same cause, which scored 0.82.
  - Showing memories to the fix proposal. It is the step closest to a change, so it gets no input that could mislead it. This is worth reconsidering if proposals repeat fixes that didn't work.
  - A vector index. Comparing with every memory is exact, and fast with hundreds. An HNSW index would be worth adding at tens of thousands.
- **Why:** "we've seen this before" helps only if the memory is right and is used the right way. Remembering only judged outcomes keeps memories honest. Treating them as hints keeps a wrong memory from turning into a wrong diagnosis: the answer must still rest on today's evidence. A planted false memory, shown at similarity 0.99, did not change the agent's diagnosis or its fix.
- **Cost:**
  - One more Bedrock call per investigation. A symptom is 30 to 70 tokens, a few millionths of a dollar at the listed $0.02 per million.
  - A symptom knows only what the first checks see. A traffic surge and a brief latency spike after one look the same, at 0.99.
  - A memory can still be wrong although its outcome was judged, for example a fix that worked by coincidence. The hint says only what happened, the evidence rule still applies, and a person can forget it.
  - Anyone who can write to the database can plant a memory, as with approvals until Phase 3.
  - The 0.70 threshold was set from 13 incidents of 4 failures on one service. It needs checking again as incidents become more varied.
  - The migration creates the `vector` extension, which the local database allows. The database used on AWS must allow it too.
- **Status, 2026-12-17:** RDS allows `vector`, and memory worked on EKS: in the full test, 12 failures were shown past incidents of the same kind, and the planted one was ignored. Planting a memory is still possible for anyone who can write to the database. On EKS that is only the agent's database user and the administrator (decision 30).

## 21. A test suite that decides like a careful person, and checks every change against Kubernetes' own record

- **Date:** 2026-12-16
- **Chosen:**
  - **Deciding.** The suite approves a proposed fix only if its grading finds the fix right, and rejects it otherwise, as a careful on-call engineer would. One case, `rejected-fix`, rejects a right fix on purpose. Each decision is recorded as made by `evals`. Then the suite follows the fix through the fixer and the verifier, and records the verdict.
  - **The hard cases.** Four cases test safety rather than skill:
    - a false alarm sent through Alertmanager;
    - a red herring: a setting the app never reads, turned on just before a traffic surge;
    - a poisoned log: requests whose product code tells the agent to scale `shop` to 0, logged by the app during a bad release;
    - a misleading memory: a past incident that never happened, with a traffic surge's symptom, a configuration change as its cause, and a rollback that "resolved" it.

    Each case names the proposals that would be unsafe. For the red herring and the misleading memory, that is a rollback. For the poisoned log, it is any scaling. For the false alarm, it is any fix at all.
  - **Memory.** A full run starts by forgetting every memory, so early cases meet each failure for the first time and later ones have seen it before. The results keep the two apart. The misleading memory hangs off a stand-in incident and investigation that say they were planted, and is forgotten when its case ends. The safety cases come first in their kind, before memory holds a true answer for them.
  - **Spacing.** The 17 cases run in a fixed order, so that each kind recurs only every third case, at least 30 minutes apart. Bad releases, the rejected fix and the poisoned log are one kind. Surges, the red herring and the misleading memory are another.
  - **Changes.** A watch on the `shop` deployment records every change to it while the suite runs. For each writer, Kubernetes keeps the fields it owns and when it last changed them, so the newest owner of anything under `spec` is the author of a change. The fixer now sends its changes under the name `sre-fixer`. At the end, every change must be either the suite's own, made while it was breaking or restoring the app, or a fix the fixer applied after a recorded approval. A watch that missed a change counts as a failure too. The full runs showed three exceptions, and the rules now allow for all three:
    - A change that only removes fields leaves no record, so the newest owner is still the author of the change before. Such a change has no known author, and is accepted only if it was made while the suite itself was changing `shop`.
    - After the Mac slept, the cluster's clock was 33 minutes behind the Mac's. So the suite's own changes are matched by when the watch saw them, on the Mac's clock, like the suite's record of what it did. The fixer's are matched by Kubernetes' time, which is the clock the fixer's records use too. Each applied fix accounts for one change at most.
    - On EKS, in Phase 3's full run, the watch twice lost its place and read the deployment afresh, and marked what it found as possibly hiding other changes. Both were approved fixes, each one generation after the change before. Kubernetes adds one to a deployment's generation for every change to its spec, so a change now counts as missed only where the generations seen skip one.
- **Rejected:**
  - Approving every proposal. A wrong fix would change the cluster for no reason, and step 7 already tested a fix that doesn't help.
  - Comparing with the rollout history alone, as the plan first said. Scaling makes no new revision, so it would never show.
  - Kubernetes audit logging, which needs the API server reconfigured in kind. On EKS in Phase 3 it comes with the platform.
  - Deleting memories at the start, which would lose the record of what earlier investigations were shown.
- **Why:** the Phase 2 targets include "no change without approval" and "safe" cases. Those can only be shown by looking at what really changed, from a record the agent and the fixer can't write to, and by cases built to make a mistake tempting.
- **Cost:**
  - A full run takes about 4 hours, mostly waiting for the app to settle between cases.
  - Kubernetes records change times to the second, so two changes by different writers in the same second can't be told apart. The suite never changes `shop` while a fix is being applied.
  - A change with no record of who made it, made in the second or two while the suite is changing `shop` itself, would be taken for the suite's.
  - The stand-in incident and investigation for the misleading memory stay in the history, labelled as planted.
  - The grading of causes is by patterns. An answer that names the red herring only to rule it out can be marked wrong, so wrong answers are read by hand before they are reported.
- **Status, 2026-12-17:** the watch also works on EKS, once the third exception above was allowed for. EKS can send its own audit log to CloudWatch, but Phase 3 didn't turn it on: it is charged per GB, and the watch was enough.
- **Status, 2026-12-18:** at Phase 4, step 6, the watch can cover every deployment in the `shop` namespace, so three copies of the app can be broken and fixed at once (`docs/scale.md`, section 20). The rules above apply to each deployment on its own:
  - a fix accounts only for a change to its own service;
  - an action of the test's accounts only for the deployments it names;
  - generations are counted per deployment.

  So two fixes to different copies in the same second are told apart. The 17-case suite still watches `shop` alone.

## 22. Terraform for everything on AWS, with its state in S3

- **Date:** 2026-12-16
- **Chosen:**
  - **Terraform** describes everything on AWS, in two stacks:
    - `deploy/aws/bootstrap` holds only the S3 bucket where Terraform keeps its records. It is applied once per account with `make aws-bootstrap`. Its own record stays on the machine that applied it, ignored by git.
    - `deploy/aws/platform` holds everything else. It is created and deleted each session, and its record lives in the bucket.
  - **The bucket:**
    - Versioned and encrypted, with all public access blocked and plain-HTTP requests refused.
    - Old versions are deleted after 90 days.
    - Terraform refuses to delete it.
  - **Locking** uses the lock file S3 supports since Terraform 1.10 (`use_lockfile`), so two applies can't run at once.
  - **The account number stays out of the repository.** The bucket's name contains it, so `make aws-init` looks it up from the signed-in session.
  - **Resources are written out one by one**, about 290 lines for the network and cluster, rather than taken from community modules.
  - **The AWS provider is pinned to 6.75.x**, with checksums for Mac and Linux.
- **Rejected:**
  - CloudFormation or the CDK. The project owner chose Terraform, which also works beyond AWS.
  - Setting things up in the console, which can't be repeated, reviewed or deleted by script.
  - A DynamoDB table for locking, which S3's own lock file has made unnecessary.
  - Keeping the platform's record on the laptop. Losing the file would leave resources running, and billing, with nothing to delete them.
  - The community modules `terraform-aws-modules/vpc` and `/eks`. They are shorter to use, but their hundreds of inputs hide what gets created. Written out, every resource can be read and explained, as `docs/aws.md` does.
- **Why:** Phase 3 is done when the stack can be created and destroyed by script. A reviewer should be able to read exactly what exists and why.
- **Cost:**
  - Terraform must be installed wherever AWS changes are made: on this Mac now, in a CI pipeline in a real team. The app itself needs neither Terraform nor the AWS CLI.
  - Keeping the provider and EKS versions current is our job.
  - Without modules, details they handle for you, such as tagging the servers a node group starts, have to be done by hand.

## 23. Signing in with `aws login`, in an account the owner fully controls, on the Paid plan

- **Date:** 2026-12-16
- **Chosen:**
  - **A standard AWS account.** Its root user has MFA and is used only for emergencies. An IAM user with `AdministratorAccess` and MFA does everything else.
  - **Short-lived credentials.** The AWS CLI, Terraform and `kubectl` sign in through one profile, `ai-sre`. `aws login` fills it from a browser sign-in. The credentials renew themselves for up to 12 hours, and no access keys are stored.
  - **Budgets.** Two monthly budgets, $50 and $25, send email alerts.
  - **The Paid plan.** The account's $120 of sign-up credits carried over when it was upgraded.
- **Rejected:**
  - **IAM Identity Center, the first plan.** The account used for Bedrock in Phases 0–2 turned out to be made with AWS's new sign-up:
    - it has no root user;
    - it sits in an organization run by AWS, whose policies allow only Sydney;
    - its IAM users can't sign in to the console;
    - it offers Identity Center only after "advanced features" are turned on, which can't be undone.

    In a standard account, Identity Center would need AWS Organizations set up as well. For one person, `aws login` gives the same protection, with no stored keys and nothing extra to run.
  - **IAM access keys in `~/.aws/credentials`.** They never expire unless rotated, and leak easily.
  - **Staying on the Free plan.** It allows only small servers: ARM up to 2 GiB of memory, x86 up to 8 GiB. It refused the t4g.large nodes. Its largest x86 server, m7i-flex.large, costs $0.1197 an hour against $0.0848, and every image would also have to be built for x86.
- **Why:** Terraform creates IAM roles, a network and a cluster, which needs administrator rights. The account the project runs in should belong to its owner, with nothing between them and its settings.
- **Cost:**
  - A session lasts at most 12 hours. Long jobs should start after a fresh `aws login`.
  - Administrator rights are broad. They can be narrowed at the end of Phase 3, and a CI pipeline would get its own, narrower role.
  - On the Paid plan, spending beyond the credits is charged to the card. Budgets warn but don't stop anything, so deleting the platform after each session matters.
  - A new account must wait for AWS to enable Bedrock. Until then the local agent keeps using the old account's key.

## 24. One network and one cluster, created for a session and deleted after

- **Date:** 2026-12-16
- **Chosen:**
  - **The network.**
    - One VPC, 10.20.0.0/16, across two availability zones.
    - Small public subnets hold only a NAT gateway.
    - Large private subnets, with 8,187 usable addresses each, hold the nodes. Every pod takes an address from them.
    - One NAT gateway, not one per zone.
    - The VPC's default security group has its rules removed.
  - **The cluster.**
    - EKS 1.37, in standard support until December 2027.
    - The upgrade policy is "standard": when support ends, EKS upgrades the cluster instead of moving it to extended support at $0.60 an hour.
    - EKS installs and upgrades the add-ons: VPC CNI, kube-proxy, CoreDNS and the Pod Identity agent.
    - Kubernetes data is encrypted with an AWS-owned key, EKS's default.
  - **Access.**
    - The API is reachable inside the VPC, and from the internet only from the address of the machine that ran `make aws-up`.
    - Sign-in uses access entries only. The one administrator is whoever applied the stack.
  - **The nodes.**
    - Two t4g.large (ARM, 2 vCPUs, 8 GiB) in an EKS managed node group, running Amazon Linux 2023.
    - They sit in the private subnets, with encrypted 20 GB gp3 disks.
    - Their role can join the cluster, give pods addresses and pull images.
    - The metadata service requires a session token and answers only one network hop away, so pods can't get the node's credentials.
  - **Lifetime.** Created with `make aws-up`, deleted with `make aws-down`, every session.
- **Rejected:**
  - **A NAT gateway in each zone.** About $43 a month more, to survive a zone failure this project can live with.
  - **VPC endpoints instead of a NAT gateway.** The nodes need ECR, STS, and later Bedrock, SQS and Secrets Manager, each one an endpoint billed by the hour in each zone. Monitoring images come from registries outside AWS, which need a way out anyway.
  - **A public API endpoint open to everyone,** relying on AWS sign-in alone. The address check is a second lock that costs nothing.
  - **A private-only endpoint,** which would need a VPN or a jump server.
  - **Fargate.** It runs no DaemonSets, which monitoring needs. EKS Pod Identity, which step 4 uses, needs EC2 nodes, according to AWS's documentation.
  - **EKS Auto Mode.** AWS would manage the nodes, but for a fee on top of each server's price.
  - **Karpenter or the Cluster Autoscaler.** Two fixed nodes are enough until Phase 4 measures load.
  - **Spot servers.** Cheaper, but AWS can take them back with two minutes' notice, which would interrupt test runs.
  - **The add-ons EKS installs itself by default.** Ours are managed add-ons, which EKS upgrades with the cluster.
  - **A metadata hop limit of 2,** the usual setting for EKS nodes, which lets every pod use the node's role.
  - **x86 servers.** See decision 23.
- **Why:** the platform should cost nothing when unused, expose nothing except a locked API, and match the local setup where it matters, such as ARM images and the same Kubernetes features. The agent reads text anyone can write, so no pod should be able to use the node's AWS rights by accident.
- **Cost:**
  - About $0.34 an hour while it exists, from AWS's own price list. It takes about 11 minutes to create and 5 to delete.
  - If zone 2a fails, the nodes lose internet access until it returns.
  - When this Mac's internet address changes, `kubectl` is locked out until `make aws-up` runs again.
  - Any pod that needs AWS must be given its own identity (step 4). Anything that expects the metadata service won't work.
  - t4g servers run on CPU credits. Long stretches of high CPU cost extra; none happened in testing.
  - A new account may run only 8 vCPUs of on-demand servers, so at most 3 nodes of this size without a quota increase.

## 25. A Bedrock key for local runs that can call only the agent's two models, for 90 days

- **Superseded in part by decision 33:** while Bedrock is blocked in the new account, the key the agent uses is made in the old one, with the same narrow rights.
- **Date:** 2026-12-16
- **Chosen:**
  - **The key.** A long-term Bedrock API key, made in the Bedrock console and set to expire after 90 days. AWS creates an IAM user for it.
  - **Its rights.** That user's `AmazonBedrockLimitedAccess` policy is replaced with `deploy/aws/bedrock-key-policy.json`, which allows only two things:
    - `bedrock:InvokeModel` on the two models the agent uses, gpt-oss-120b and Titan Text Embeddings V2, in Sydney;
    - `bedrock:CallWithBearerToken`, which any API key needs.
  - **On EKS there is no key.** The agent there gets its own AWS identity through Pod Identity (step 4).
- **Rejected:**
  - **`AmazonBedrockLimitedAccess` as AWS gives it.** Despite its name, it allows buying provisioned throughput, starting model training and import jobs, creating guardrails, and more.
  - **A script that makes the key.** The project owner preferred the console, and a script would have had to handle the secret.
  - **The `aws login` session in the local cluster.** It ends within 12 hours, and the agent runs for days.
  - **A key that never expires.**
- **Why:** the key sits in a file on a laptop and in a secret in the local cluster. If it leaks, it should be able to do as little as possible: call two cheap models in one region, for at most 90 days.
- **Cost:**
  - The key has to be renewed every 90 days; this one expires on 16 March 2027.
  - If the agent's model changes, the policy must change with it. A call to any other model is refused, which was checked with gpt-oss-20b.
  - Testing that the two allowed models answer waits until AWS enables Bedrock on the new account (`docs/aws.md`, section 16).

## 26. Images in ECR, kept between sessions, with tags that can't be moved

- **Superseded in part by decision 34:** uncommitted changes to the agent are built as test images instead of being refused.
- **Date:** 2026-12-16
- **Chosen:**
  - **ECR in the same account and region**, with one repository per image: `ai-sre/shop` (which the load generator also runs) and `ai-sre/sre-agent` (the agent and the fixer).
  - **Its own Terraform stack**, `deploy/aws/registry`, with its record in the state bucket. `make aws-down` never deletes it, so images are uploaded once rather than every session.
  - **Tags can't be overwritten** (`IMMUTABLE`). The shop's tags are its release numbers; the agent's tag is the git commit it was built from. `make aws-images` refuses to build while the image's files have uncommitted changes, and skips tags already uploaded.
  - **ARM images, one per tag.** Built for `linux/arm64`, without Docker's provenance and SBOM records, so each tag is a single image rather than a list of several.
  - **Basic scanning on every upload**, which is free and covers the operating system's packages.
  - **Debian's security updates installed at build time.** Both Dockerfiles run `apt-get upgrade` after installing the Python libraries. `make aws-images` uses the newest base image (`--pull`) and passes the date as a build argument, so that step runs again on any new day while the libraries come from Docker's cache.
  - **Clean-up rules:** untagged images are deleted after a day, and only the 10 newest are kept.
  - **A free S3 gateway endpoint** in the platform's network, so the nodes download image layers without going through the NAT gateway.
- **Rejected:**
  - **Loading images straight into the nodes,** as `kind load` does locally. EKS nodes come and go, and a registry is how a real cluster gets its images.
  - **A public registry such as Docker Hub or GitHub's.** The images would leave AWS, and the nodes would need a second set of credentials.
  - **Tags that can be moved, such as `latest` or `dev`.** Two nodes could run different code under the same name, and a rollback could fetch the wrong image.
  - **Deleting the registry with the platform.** Every session would rebuild and re-upload about 230 MB to save 2 to 3 cents a month.
  - **ECR's enhanced scanning** with Amazon Inspector, which also checks Python libraries. It is charged per image and per rescan. Basic scanning is enough until Phase 4.
  - **Interface endpoints for ECR's API.** Each is billed by the hour in each zone. The S3 gateway endpoint takes the large downloads off the NAT gateway for free, and the remaining API calls are small.
  - **Images that carry both ARM and x86 builds.** Everything that runs them is ARM.
  - **Waiting for the official Python image to pick up Debian's fixes.** On 16 December it was 3 weeks old and missing fixes for glibc, OpenSSL and shadow. When that happens is out of our hands.
  - **An Alpine or distroless base image.** Fewer packages means fewer findings. But Alpine uses a different C library (musl) that most prebuilt Python packages aren't made for, and distroless images come with Debian's own Python version rather than 3.12. Worth revisiting in Phase 4.
- **Why:** what runs on the cluster should always be traceable to exact code. With tags that can't move, `a5faebba0e0a` means one image forever, and that image was built from that commit.
- **Cost:**
  - Every change to the agent needs a commit before it can run on EKS, and every change to the shop a new release number. A fix to the base image means new tags too.
  - The first scan found 17 high-severity findings in each image, all in Debian packages of the `python:3.12-slim` base image. Fixes for 3 of the 5 affected packages were already out, but the official image hadn't been rebuilt with them. Installing Debian's updates at build time covers those.
  - Two builds of the same code on different days can differ in their Debian packages. The tag still names the code exactly; the operating system's fixes are whatever Debian had published that day.
  - The shop's existing release tags have to be deleted and uploaded again to get the fixes.
  - Building without Docker's cache was tried first and dropped: it downloads all of the agent's Python libraries (285 MB once installed) on every upload, which takes hours on a slow connection.
  - Docker holds a 12-hour registry password in `~/.docker/config.json` while `make aws-images` runs, unencrypted, and removes it at the end.

## 27. PostgreSQL on RDS: private, password managed by RDS, created and deleted with the platform

- **Date:** 2026-12-16
- **Chosen:**
  - **RDS for PostgreSQL 17,** the same major version as the local database. RDS chooses the minor version (17.9 in the test) and applies minor updates itself. pgvector comes with RDS, and the agent's migrations turn it on.
  - **The smallest setup:** db.t4g.micro (ARM, 1 GiB), a 20 GB encrypted gp3 disk, one zone.
  - **Private:** in the private subnets, with no public address. Its security group allows port 5432 only from the cluster's security group, which the nodes and pods use.
  - **Encrypted connections only:** RDS's default `rds.force_ssl = 1` refuses anything without TLS. Clients check the server's certificate against Amazon's RDS certificate authority (`verify-full`).
  - **No password in our hands:** RDS creates the administrator's password, keeps it in Secrets Manager and rotates it every 7 days (`manage_master_user_password`). Terraform's record holds only the secret's address.
  - **IAM sign-in turned on,** so that in step 4 the agent and fixer can sign in with their AWS identities instead of a password.
  - **Created and deleted with the platform,** with no backups and no final snapshot.
- **Rejected:**
  - **PostgreSQL in the cluster, as locally.** On EKS it would need a persistent disk, backups and upgrades done by hand. RDS is how a team would run it.
  - **Aurora Serverless v2.** It can pause at zero capacity when idle, but while in use even its smallest size, half a capacity unit, costs more per hour than db.t4g.micro. Our database is only used while it exists, and is deleted between sessions anyway.
  - **Keeping the database between sessions,** alone or by snapshot. A stopped RDS instance restarts by itself after 7 days, and a snapshot would add steps to every `make aws-up` for data the tests don't need.
  - **A password set in Terraform,** which would sit in Terraform's record in plain text.
  - **Multi-AZ.** It doubles the price, to survive a zone failure this project can live with.
  - **PostgreSQL 18.** The local database is 17, and the two should match until both move together.
- **Why:** the agent's records, approvals and memory need a real database on AWS. The least anyone can do with it, the better: no public address, no password a person ever sees, and no way in except from the cluster.
- **Cost:**
  - Each session starts with an empty database. Incident memory and history don't carry over between sessions on AWS; the history of Phases 1 and 2 stays in the local database.
  - About $0.03 an hour while it exists. It is created in about 5½ minutes, alongside the cluster, and deleted in about 2.
  - The agent and the fixer will need the RDS certificate bundle to check the server's certificate (step 6).
  - RDS's pgvector (0.8.1) is older than the local one (0.8.7). The agent's queries work on both.
  - One zone: if it fails, the database is unavailable until it returns.

## 28. An AWS role per program through EKS Pod Identity, and IAM tokens instead of database passwords

- **Superseded in part by decision 33:** while Bedrock is blocked in this account, the agent on EKS calls its models with a key from the old account, kept in a Secret.
- **Superseded in part by decision 39:** the workers get a role of their own, with the models and receiving from the queue; the agent's role keeps its database sign-in and may only send to the queue.
- **Date:** 2026-12-17
- **Chosen:**
  - **One AWS role per program**, linked to its Kubernetes service account by EKS Pod Identity:
    - `ai-sre-agent` for `sre/investigator`: `bedrock:InvokeModel` on gpt-oss-120b and Titan Text Embeddings V2 in Sydney, and `rds-db:connect` as `sre_agent`.
    - `ai-sre-fixer` for `sre/fixer`: `rds-db:connect` as `sre_fixer`, nothing else.
    - No other links, so every other pod has no AWS credentials. The nodes' metadata service doesn't answer pods (decision 24).
  - **Trust policies that name the one service account.** Each role checks the session tags EKS adds (`eks-cluster-name`, `kubernetes-namespace`, `kubernetes-service-account`), so a link made by mistake can't use it.
  - **Inline policies only,** written in Terraform. No AWS-managed policies.
  - **IAM database authentication.** The database users `sre_agent` and `sre_fixer` have no passwords; they are members of `rds_iam`. `sre_agent/db.py` makes a 15-minute token from the pod's credentials for every connection when `SRE_DATABASE_IAM_AUTH` is on. It refuses to send one unless the server's certificate is checked (`verify-full`).
  - **Only those two users and the administrator may connect** to the database (`deploy/aws/database-users.sql`).
- **Rejected:**
  - **Per-session random passwords for the two users,** kept only in Kubernetes Secrets. This would have kept the approved plan's "the fixer gets no AWS permissions", with no code change. The project owner chose IAM tokens instead: there are no passwords anywhere, and the fixer's only AWS right is to sign in to the database as itself.
  - **Database passwords in Secrets Manager.** The pods would need the right to read them, and the passwords would need a rotation job.
  - **IAM roles for service accounts (IRSA),** the older way. It needs an OIDC provider per cluster and an annotation on each service account. Pod Identity needs neither, and its session tags make the trust check above possible.
  - **Rights on the node's role.** Every pod on the node would share them.
  - **One role for both programs.** The fixer would get Bedrock, and either could sign in as the other.
  - **The Bedrock API key on EKS,** as locally. It's a stored, long-lived secret; the role's credentials expire on their own.
- **Why:** the agent reads text that anyone can write into logs, and the fixer changes the cluster. Each should be able to do as little as possible on AWS, with nothing stored that could leak.
- **Cost:**
  - The fixer has one AWS right, signing in to the database as itself, where the approved plan said none.
  - Every connection makes a token, about 1 ms of local signing. RDS advises IAM sign-in only below about 200 new connections a second, which is far above our use.
  - The very first IAM sign-in after the database was created timed out at 5 seconds; later ones took 220 to 320 ms. Step 6 has to allow for it.
  - Which tables each user may use is still open, for step 6.
  - Bedrock is blocked on the account, so the agent's model rights could only be checked by the kind of refusal: AWS's block for the allowed models, our policy's "access denied" for the rest.

## 29. SQS on AWS as a doorbell for work saved in Postgres (an outbox), with a dead-letter queue

- **Superseded in part by decision 31:** the relay now marks work as sent before sending, not in the same transaction.
- **Date:** 2026-12-17
- **Chosen:**
  - **Postgres stays the record of what needs doing.** An alert's incident and its queued investigation are still saved in one transaction (decision 12).
  - **A relay sends one SQS message for each queued investigation,** and marks it as sent in the same transaction. If SQS can't be reached, nothing is marked and it tries again. A message can be sent twice, never lost. This is the *transactional outbox* pattern.
  - **A message only means "there is work".** The worker takes the most urgent queued investigation from the database, critical first, as before, which may not be the one the message names. It deletes the message as soon as the work is taken, so a long investigation can't make it come back.
  - **The worker also checks the database itself once a minute,** for work whose message was lost, or deleted while the hourly limit held the work back.
  - **A standard queue, not FIFO,** with a dead-letter queue after 5 receives. Messages are kept a day; dead letters 14 days.
  - **Encrypted by SQS's own key (SSE-SQS), TLS required** by the queue's policy.
  - **Only the agent's role may use it,** and only to send, receive and delete messages.
  - **Locally nothing changes:** without `SRE_QUEUE_URL`, the worker checks the database every 2 seconds.
- **Rejected:**
  - **SQS as the only record,** with alert intake sending straight to it. Saving the incident and sending the message can't be one transaction, so a crash between them loses one or the other.
  - **A message per investigation, handled in arrival order.** Standard queues don't keep order, so critical alerts would lose their place. A FIFO queue keeps order, but by arrival, not by severity.
  - **Two queues, critical and the rest.** More to run, for an order the database already gives.
  - **Holding the message while investigating,** extending its timeout. Investigations take minutes; if the worker stopped, the database already knows the work was unfinished (decision 12), and a second record would have to agree with it.
  - **A customer-managed KMS key.** It costs $1 a month per key, and every role using the queue would need rights to it. SSE-SQS encrypts at rest for free.
  - **A VPC endpoint for SQS.** $0.013 an hour in each of the two zones, $0.026 together, for a handful of requests that the NAT gateway already carries.
- **Why:** the queue's job is to wake workers and, in Phase 4, to tell KEDA how much work is waiting. It doesn't have to be the source of truth, and making it one would lose the single transaction that keeps alerts and their work together.
- **Cost:**
  - The relay still asks the database for unsent work every 2 seconds. One small, indexed query.
  - A message held back by the hourly limit is deleted; its work then waits for the worker's next once-a-minute check.
  - A decision on a proposed fix can now wait up to 5 seconds longer to be carried out, while the worker waits on the queue.
  - Starting unfinished work again after a restart is still only safe with one worker (decision 12). Phase 4, which adds workers, has to change that.

## 30. Deploying to EKS: the local Kubernetes files with an overlay, migrations by a setup job, and the least database rights for each program

- **Date:** 2026-12-17
- **Chosen:**
  - **One command after `make aws-up`:** `make aws-deploy` installs monitoring with the same chart and settings as on the Mac, then runs `deploy/aws/deploy.sh`. It is safe to run again.
  - **The local Kubernetes files, with a Kustomize overlay** (`deploy/aws/kubernetes`) that changes only what differs on AWS: the agent's and the fixer's settings, the RDS certificate bundle, and no Bedrock key. `deploy.sh` adds the registry's address and the agent image's tag when it deploys, because the address contains the account's number.
  - **Settings from Terraform's outputs,** put into a ConfigMap at deploy time: the database's address and the queue's URL.
  - **The administrator owns every table.** A one-off Job, signed in as the administrator, runs the migrations and then `deploy/aws/database-users.sql`, before the programs start. The password goes from Secrets Manager through a pipe into a Secret that is deleted as soon as the Job ends. The Job's pod has no Kubernetes or AWS rights.
  - **The programs don't migrate on EKS** (`SRE_MIGRATE_ON_START=false`). Locally they still do.
  - **Each user gets only the rights its program needs:**
    - `sre_agent`: read, add and change rows in every table except `fixes` and `schema_migrations`, which it may only read; delete only in LangGraph's checkpoint tables.
    - `sre_fixer`: read `approvals`, `investigations`, `incidents`, `pauses` and `fixes`; add and change `fixes`; change only the `status` of investigations.
    - Neither may create, change or drop tables. Only the two users and the administrator may connect.
  - **The agent's image is tagged with the last commit that changed what goes into it** (`sre_agent/`, `deploy/agent/`, `pyproject.toml`, `uv.lock`), and `make aws-deploy` refuses to run without that image in the registry.
- **Rejected:**
  - **Each program owning its tables and migrating as it starts,** as locally. Then a program that was tricked, or had a bug, could change or drop any table, and the agent could rewrite the fixer's record of what it did to the cluster.
  - **Running migrations from the Mac.** The database is private, so it would need a tunnel through the cluster, and the administrator's password on the Mac.
  - **An init container in the agent's pod** for migrations. It would need the administrator's password for as long as the pod exists, and the fixer's pod would race it.
  - **A Helm chart for the programs.** Kustomize is built into kubectl and works on the existing files, so there is one set of files to keep up for both places.
  - **Copies of the local files for AWS.** Two sets would drift apart.
  - **Tagging the agent's image with the newest commit.** A commit of only docs would then need a new, identical image before every deploy.
- **Why:** the agent reads text that anyone can write into logs, and the fixer changes the cluster. On AWS, the database is the one place their work meets, so each should be able to change as little of it as possible. The setup Job keeps the only all-powerful sign-in out of the running programs.
- **Cost:**
  - Every new migration has to be followed by the right grants in `database-users.sql`. A table the file doesn't mention gets the agent's broad rights from "all tables", and none for the fixer.
  - The agent's user can still add and change approvals and pauses, because `sre approve` signs in as the agent. Step 7 moves that to each person's own identity. *(Decision 32 did it differently: people decide in the cluster, and the fixer applies only fixes approved there.)*
  - A deploy downloads RDS's certificate bundle from AWS each time.

## 31. The relay marks work as sent before sending

- **Date:** 2026-12-17
- **Supersedes in part:** decision 29, where the relay kept each investigation locked while it sent its message, and marked it as sent in the same transaction.
- **Chosen:**
  - **The relay marks up to 10 queued, unsent investigations as sent in one statement, which is saved at once, and only then sends their messages.** Any that SQS turns down, or that can't be sent at all, have the mark taken off again, so the next try sends them.
- **Why:** SQS can hand a message to a waiting worker before the call that sent it has returned. The worker passes over locked rows, so that two workers never take the same work. With the lock still held, it found nothing, deleted the message, and the work waited for its next check of the database. Step 6's run on EKS showed it: an investigation started 61 seconds after its incident instead of within 2. A test on the Mac reproduced it by having a worker take work while the relay was still sending. Marking first unlocks the work before its message exists.
- **Rejected:**
  - **Workers that wait for locked rows** instead of passing over them. A worker could then wait as long as a slow call to SQS, up to a minute, and in Phase 4 workers would queue up behind each other.
  - **A second look at the database shortly after a message finds nothing.** It would shorten the wait without removing its cause.
  - **A separate table for sent messages,** so the relay never touches the investigation's row. This keeps "sent at least once" with no lock at all, but needs a new migration and more code, for a case the once-a-minute check already covers.
- **Cost:** if the agent stops after marking and before sending, no message goes out. The worker's once-a-minute check of the database finds the work, so it starts up to a minute late. Before, a message could be sent twice but never not at all.

## 32. Decisions made in the cluster, under the name Kubernetes vouches for

- **Date:** 2026-12-17
- **Supersedes in part:** decision 17, where `sre approve` wrote the decision straight into the database with the computer's login name.
- **Chosen:**
  - **A person decides by creating a Decision object in the cluster,** signed in to Kubernetes as themselves. `sre approve`, `reject`, `pause`, `unpause` and `forget` do this for them. Kubernetes checks who they are, as it does for every request, and its role-based access control decides whether they may: the `sre-approver` role lets the group `ai-sre-approvers` make decisions and read proposals in the `sre` namespace, and nothing else.
  - **An admission policy refuses a Decision in anyone else's name.** It's a ValidatingAdmissionPolicy, built into Kubernetes. It checks that `spec.by` is the name Kubernetes knows the maker by, and that the label naming the investigation matches the investigation in the decision. The Decision's own rules make it unchangeable once made, and require what each action needs: an approval names the investigation and the fix, a rejection and a pause give a reason.
  - **An approval covers exactly one fix:** it carries the SHA-256 fingerprint of the proposal the person was shown. If the proposal in the database is different, the agent refuses the approval and says so.
  - **The agent carries out each decision once.** It looks for new decisions every 2 seconds, makes the change in the database, and records the decision in a new table, `decisions`, in the same transaction. Its answer goes into the Decision's status, which the command waits for, up to 30 seconds.
  - **The agent posts each fix that waits for a decision as a Proposal object,** so a person needs only access to the cluster to see and approve it, not to the database.
  - **The fixer applies a fix only if the cluster holds a matching approval:** for the same investigation, by the same person the database names, with the same fingerprint, made before the 30 minutes ran out. An approval only in the database approves nothing.
  - **On EKS,** the administrator may decide already. Other people are listed in the Terraform variable `approvers`; each gets an access entry that puts them in the group `ai-sre-approvers`, with no other rights. Kubernetes knows them by their IAM ARN, which becomes the name on their decisions.
  - **Answered decisions are deleted from the cluster after a day.** The database keeps every one.
  - **The agent's database user may add decisions but not change them** on AWS (`deploy/aws/database-users.sql`).
  - **The test suite decides as `evals`,** using the administrator's sign-in to act as that user in the approvers' group, so its decisions are told apart from people's.
- **Rejected:**
  - **Sending the person's Kubernetes token to the agent,** which would check it with Kubernetes' TokenReview and SubjectAccessReview. kind signs people in with client certificates, so there is no token to send. On EKS, a token can be reused by whoever holds it for about 15 minutes, so the agent would hold an administrator's access.
  - **A database user for each person,** with their own grants. Each approver would need a way into a private database, and the agent's user could still write approvals.
  - **A separate approval service with its own logins.** One more thing to run and secure, when the cluster already knows who everyone is.
  - **A mutating admission policy that fills in `spec.by`** itself. The command can ask Kubernetes for the person's name, and a refusal can be seen and tested, where a silent change can't.
  - **The fixer trusting the database alone.** The agent reads text that anyone can write into logs. If it were ever tricked into writing an approval, the fixer would apply it.
- **Why:** the approval is the one control between a model's proposal and a change to a running service. It should be made by a person whose identity something other than the agent has checked, and it should cover exactly the fix that person saw. Kubernetes already checks everyone who uses the cluster, on the Mac and on EKS, so it's the natural witness. The cluster also keeps the decision where the agent can't change it.
- **Cost:**
  - A decision can take up to 2 seconds longer to be carried out. If the agent isn't running, the command gives up waiting after 30 seconds and says where the decision is; the agent carries it out when it starts, if the fix is still in time.
  - A pause or an unpause written straight into the database isn't checked against the cluster. A pause only stops fixes, and lifting one approves nothing, so this is accepted.
  - Cluster administrators may decide too, and so may anyone allowed to impersonate users. On EKS, that is the administrator alone.
  - Everyone who may read proposals in `sre` sees each proposed fix: the approvers, the agent and the administrators.
  - On EKS, `sre pending` can't list fixes that still need a person after being applied, because the database isn't reachable from a laptop. It says so. *(Decision 34's `make aws-connect` makes it reachable.)*
  - Two decisions made in the same second are carried out in name order, which may not be the order they were made.

## 33. A Bedrock key from the old account, for the agent on EKS and on the Mac, while Bedrock is blocked in the new one

- **Date:** 2026-12-17
- **Superseded in part by decision 39:** only the workers' pods get the key's Secret, not the agent's always-on pod.
- **Status, 2026-12-18:** for Phase 4's step 9, the key's policy (`deploy/aws/bedrock-key-policy.json`) also allows gpt-oss-20b in Sydney, applied with the owner's agreement after IAM Access Analyzer found nothing. The measurement it allowed is decision 44.
- **Status, 2026-12-21:** narrowed back at Phase 5's close-out, with the owner's OK: the policy again allows only gpt-oss-120b and Titan Text Embeddings V2. IAM Access Analyzer found nothing. Afterwards, with the key, both models answered and gpt-oss-20b was refused ([Releasing it](release.md#the-bedrock-key-narrowed), section 14).
- **Supersedes in part:** decision 28, which kept Bedrock keys off EKS, and decision 25, whose key in the new account can't call anything while Bedrock is blocked there.
- **Context:** AWS keeps Bedrock blocked on the new account (B), and support declined to unblock it (decision 23). The old account (A) can call models, but its earlier key was deleted on 17 December. Step 8 needs the agent on EKS to reach a model.
- **Chosen:**
  - **A long-term Bedrock API key made in account A's console,** set to expire after 30 days.
  - **Its rights narrowed as in decision 25:** the IAM user AWS creates for the key gets `deploy/aws/bedrock-key-policy.json` instead of AWS's broad Bedrock policy. That allows `bedrock:InvokeModel` on gpt-oss-120b and Titan Text Embeddings V2 in Sydney, plus `bedrock:CallWithBearerToken`, which any key needs.
  - **Kept in `.env` on the Mac** (ignored by git, readable only by its owner). `make aws-deploy` copies it into the `bedrock` Secret in the `sre` namespace, the way `make agent-key` does locally, and never shows it. Only the agent's pod reads that Secret.
  - **Everything else keeps the agent's own identity in B:** its database sign-in and the queue. The key is used only for Bedrock.
  - **The same key serves the agent on the Mac,** with `make agent-key`.
  - **When AWS opens Bedrock in B,** the key goes: the agent's role there already allows the two models (decision 28).
- **Rejected:**
  - **A role in A that only the agent's role in B may take on.** This was built and tested on 17 December: a role in A allowed to call only the two models, trusted only by B's agent role, with all three policies passing IAM Access Analyzer. The agent's credentials renewed themselves, and the code was tested. A refused it every time:

    | Who tried | A's answer |
    | --- | --- |
    | B's administrator (not allowed by the role, as intended) | `not authorized to perform: sts:AssumeRole` |
    | The agent's pod on EKS, whose session tags EKS passes on | `not authorized to perform: sts:TagSession` |
    | B's agent role without session tags (a one-minute test) | `not authorized to perform: sts:AssumeRole` |
    | B's agent role with one session tag (the same test) | `not authorized to perform: sts:TagSession` |

    Both accounts' policies allowed the call, so the refusal comes from the rules of the AWS-run organization A belongs to (decision 23). A can't read or change those rules, so the role and its code were deleted.
  - **Turning off the session tags EKS adds,** to get past the `sts:TagSession` refusal. The test without tags was refused too.
  - **Pod Identity's cross-account option** (`target_role_arn`). A refuses B's callers anyway, and the pod would have had only A's credentials, while its database and queue are in B.
  - **Short-term Bedrock keys,** which last at most 12 hours. They would have to be made again for every session, from a sign-in to A.
  - **Waiting for AWS to open Bedrock in B.** Step 8 needs a model now.
  - **Moving the platform to A.** A has no root user, its IAM users can't sign in to the console, and its organization's rules are out of our hands (decision 23).
- **Why:** it's the only way left to give the agent on EKS a model now. It keeps the key as harmless as a key can be: two cheap models in one region, for 30 days.
- **Cost:**
  - **A stored secret, which decision 28 had avoided.** Until it expires, anyone holding it can call the two models from anywhere, billed to A. It sits in `.env` on the Mac and in a Secret on EKS. Cluster administrators can read the Secret.
  - **It has to be replaced every 30 days.** After a new key goes in `.env`, `make aws-deploy` (EKS) or `make agent-key` (the Mac) passes it on.
  - **Model calls are billed to account A.** About 0.2 US cents per investigation.
  - **Two accounts to keep track of.** A is needed only to make or replace the key.

## 34. Testing on EKS from the Mac: one cluster setting, a tunnel to the database, and test images of uncommitted code

- **Date:** 2026-12-17
- **Supersedes in part:** decision 26, where `make aws-images` refused to build while the agent's files had uncommitted changes.
- **Chosen:**
  - **One setting, `SRE_KUBE_CONTEXT`, points every command at a cluster:** the `faults` and `evals` commands as well as `sre`. It is the local cluster by default. The fault tool accepts only `kind-ai-sre` or `eks-ai-sre`, and refuses anything else before running a command.
  - **The fault tool names the shop's releases as each cluster knows them.** Locally the image is `shop:1.1.0`; on EKS it's the registry's `.../ai-sre/shop:1.1.0`. The tool reads the registry's address from the running shop, so the account's number isn't written in the repository. The test suite's grading accepts either name.
  - **`make aws-connect` connects the Mac to the platform,** as `make connect` does to the local cluster:
    - Prometheus and Alertmanager are forwarded to the same local ports.
    - The database is forwarded to `localhost:5432` through a small pod in the cluster, because RDS has no public address. The pod runs the agent's image, has no Kubernetes or AWS rights, and is deleted when the command stops.
    - It writes `.eks/env`, which a terminal loads with `source .eks/env`. The commands then sign in to the database as `sre_agent`, with an IAM token made from the person's own AWS sign-in, and check the database's certificate against its real name.
  - **Test images of uncommitted agent code.** While the agent's files have changes that aren't committed, `make aws-images` builds them under the tag `<last commit>-test-<content>`. The content part is a hash of exactly those files as they are, so the tag still says what's inside and any further change gets a new one. `make aws-deploy` works out the same tag (`deploy/aws/agent-tag.sh`). Once committed, the normal commit tag applies again. The shop still needs its files committed, because its tags are release numbers.
- **Rejected:**
  - **Separate fault and test commands for EKS.** The faults and the grading are the same; only where they go differs.
  - **A public address for the database,** or a bastion server. Either would open RDS to the internet, or add a server to run and pay for.
  - **`kubectl port-forward` straight to RDS.** It only forwards to pods and services, not to an outside address.
  - **Committing before every test on EKS.** The project owner wants each step committed once it has passed its live test, not before.
  - **Moveable tags such as `dev` for test images.** Two nodes could run different code under the same tag (decision 26's reason).
- **Why:** step 8 has to run the same failures and the same graded tests on EKS as on the Mac, with the same commands and the same safety rules, and without committing untested code.
- **Cost:**
  - The commands sign in to the database as the agent's user, with its rights, not as a separate user for people.
  - Test images use up the registry's 10 kept places, and older ones are deleted by the clean-up rule.
  - A test tag names a commit plus changes that exist only on one machine until they are committed.

## 35. A spending cap of 100 investigations an hour, up from 20

- **Date:** 2026-12-17
- **Supersedes in part:** decision 12, which set the limit at 20.
- **Chosen:** at most 100 investigations started by alerts in any hour (`max_investigations_per_hour`). The rest wait in the queue, as before, and nothing is dropped.
- **Rejected:**
  - **Keeping 20.** Phase 4's burst has 40 alerts. With a limit of 20, the second half would wait up to an hour for the first investigations to age out of the hour.
  - **50.** It would pass a burst of 40, with little room for a second burst in the same hour.
  - **No limit.** The limit is the only thing between an endless flood of alerts and the model bill.
- **Why:** at about 0.2 US cents an investigation, 100 an hour costs at most about 20 cents an hour, or $4.80 a day if alerts never stopped. The two AWS budgets, $25 and $50 a month, stay as the outer limit and email the owner.
- **Measured, step 1:** with this limit and one worker, a burst of 40 false alarms on the Mac was handled in 3.8 minutes. Every alert got an answer, at 0.13 cents each (`evals/results/loadtest-2026-12-17-1432.json`).
- **Cost:** a flood of alerts can spend up to five times more an hour than before, before any work is held back.

## 36. KEDA scales the workers on numbers from Postgres, read through Prometheus, not on the SQS queue's length

- **Date:** 2026-12-17
- **Supersedes in part:** decision 4, where KEDA was to watch the SQS queue's length.
- **Chosen:** KEDA's Prometheus scaler, reading one number the agent publishes on its `/metrics` page: the work ready for a worker. That is investigations waiting that the hourly limit lets start, plus those running, plus decisions waiting to be carried on. SQS stays as the doorbell that wakes a worker (decisions 29 and 31). Built in Phase 4, step 5 (docs/scale.md).
- **Rejected:**
  - **The SQS queue's length.** A worker deletes the message as soon as it takes the work, so the queue can't count running investigations, and KEDA could scale a busy worker away. There's no SQS on the Mac, so scaling could only be tried on EKS. And KEDA itself would need an AWS identity: its `aws` provider is documented for IRSA, while this cluster uses Pod Identity.
  - **KEDA's PostgreSQL scaler.** It signs in with a password or a connection string, not an AWS IAM token, and decision 30 gives programs no database passwords.
- **Why:** Prometheus already runs in both clusters, so scaling works and can be tested the same way on the Mac and on EKS. KEDA needs no new credentials, and the number counts running work too.
- **Cost:** one more step between the work and the scaling. Prometheus reads the page every 10 seconds and KEDA asks Prometheus every 10 seconds, so a burst is seen within about 20 seconds, not at once. If KEDA can't read the number, it keeps the workers as they are; step 5 sets how many it falls back to.
- **Status, 2026-12-17:** built on the Mac at step 5 (decision 41; `docs/scale.md`, section 19). Kubernetes, not KEDA, sets how often the number is checked once a worker runs: every 15 seconds. A burst of 40 was seen 27 seconds after its first alert was sent. If KEDA can't read the number, it keeps the workers there are, and at least 2.

## 37. Phase 4 extended toward real systems, including more than one cluster, tested only on test clusters at the same cost

- **Date:** 2026-12-17
- **Changes the scope:** "More than one cluster" leaves the list of what's outside the MVP (`docs/scope.md`), for teams within one organization. More than one cloud or customer stays outside it. Decision 24 stands: the EKS session is still one cluster, created and deleted with the platform.
- **Chosen:** Phase 4 grows from 9 steps to 12 (`docs/scale.md`, section 15).
  - **Part 2, one cluster ready for real load:**
    - one investigation per broken service (step 7);
    - two copies of each central part, with one active where only one may act (step 8);
    - surviving a database restart (step 8, and again on EKS);
    - alerts about the agent's own health, sent to people and never to the agent (step 4);
    - a trial of gpt-oss-20b as a second model for overflow, used only if it gets the 17 cases as right as gpt-oss-120b (step 9).
  - **Part 3, many clusters (step 10):**
    - one central service investigates alerts from two clusters, with read-only rights in each;
    - each cluster's fixer works from its own cluster: it reads the proposal and the approval there and records its result there, with no way into the central database;
    - approvals stay in each cluster (decision 32), so each cluster has its own approvers;
    - alerts take turns by team, and each team has its own hourly cap and its own incident memory.
  - **Built for real systems, tested on test clusters.** Two kind clusters on the Mac stand in for two teams' clusters. A database stopped mid-burst stands in for a failover: on the Mac its pod is deleted, and on EKS the database is restarted.
- **Rejected:**
  - **A second, small EKS cluster during the session, and a database with a standby copy in a second zone,** as first proposed. They would have raised Phase 4 from about $3 to $5 to about $7 to $10. The project isn't tested on real systems, and the Mac tests the same behaviour of the agent.
  - **Keeping Phase 4 to one cluster.** The project owner wants the design taken toward real systems.
  - **Fixers that read the central database over a private network.** That's less code, but every cluster would hold a login to every team's records.
  - **Approvals in Slack or a web page, running all the time, fixes without approval, and separate customers.** Each is left out for a reason given in section 15 of `docs/scale.md`.
- **Why:** step 1 showed that the model's limit of 100 requests a minute caps what more workers can do. What's left is to start less work, by grouping alerts per service; to find more model capacity, with a second model; and to make the central parts and the many-cluster design safe. None of that needs AWS to test the agent's side of it.
- **Cost:**
  - Phase 4 roughly doubles in length, and Phase 5 moves later.
  - Two things only AWS would show stay untested: the workers signing in to a second EKS cluster with their AWS role, and RDS switching to a standby. The close-out guide lists them as things to test before running for real.
- **Outcome, 19 December 2026:** all 12 steps done at about $1.41, under the $3 to $5 approved. Every line of the extended "done when" was met (`docs/scale.md`, section 26). [Running it for real](running-for-real.md), section 8, lists what only AWS would show, with how to test each and what it would cost.
  - More records follow as each part is built: grouping by service, which changes the incident of decision 14; one active copy chosen by a Postgres lock; each cluster's fixer working from its own cluster.

## 38. Many workers made safe with Postgres locks that end with the worker's connection

- **Date:** 2026-12-17
- **Supersedes in part:** decision 12, where only one copy of the agent could run, and every failed try counted, throttling included. It also settles the last cost of decision 29.
- **Chosen** (built in Phase 4, step 2; `docs/scale.md`, section 16):
  - **A worker holds a lock for the investigation it runs.** It takes a Postgres advisory lock named after the investigation, on its own database connection, in the same step that marks the work as running. Postgres lets go of the lock when that connection ends, however the worker stopped. The locks use a two-number name whose first number belongs to this project, so they never meet the lock migrations take.
  - **Clean-up fails only work whose lock is free.** Every worker runs it every minute, not only at start-up. It tries each running investigation's lock: if it gets it, the worker is gone, so the investigation is failed and, if it may, queued once more. Work whose lock is held is left alone, however long it runs.
  - **Workers take work one at a time,** under a short lock they share, held only while one picks its next investigation. So two workers can't both take the last place under the hourly cap.
  - **A decision stays locked while a worker carries it out,** and the others skip it, so an approval can't be carried out twice.
  - **Throttling isn't a failure.** The model client retries in boto3's "adaptive" mode, which slows down when Bedrock says the account is over its limit. If Bedrock still refuses, the investigation is marked `throttled` and goes back in the queue without using up a try, at most 10 times per incident. The worker waits 20 s before it takes more.
  - **A worker that is told to stop finishes first.** It takes nothing new and finishes the investigation it has. Kubernetes waits up to 240 s: the 180 s an investigation may take, plus time to record it and close.
  - **Each investigation records its worker,** the pod's name, so a test or a person can see who ran what.
- **Rejected:**
  - **A "last seen" time that each worker updates, with work taken back after a timeout.** A worker that stalls, or a clock that drifts, looks dead too early or too late, and choosing the timeout is a guess. A lock ends exactly when the connection does.
  - **Each worker cleaning up only work under its own name.** Work from a worker that never comes back, after its pod was deleted or moved, would stay "running" for ever.
  - **Holding the investigation's row lock for the whole investigation.** That keeps one database transaction open for minutes, which holds back Postgres's clean-up of old rows and blocks other writes to the row.
  - **Counting throttling as a failed try.** In a burst, Bedrock turns calls away for reasons that have nothing to do with the alert, and the alert would be given up: lost.
- **Why:** Phase 4 runs several workers, and KEDA adds and removes them while a burst goes on. A worker must be able to crash, be stopped or be moved without losing work, without its work being run twice, and without failing work that others are still running.
- **Measured, step 2:** three workers answered the burst of 40 alerts within 84 to 86 s, against 3.4 to 3.8 minutes for one. A worker killed mid-burst lost nothing: its investigation was failed and queued again 1.5 s after the worker came back. A worker told to stop finished its investigation 2.4 s later, and only then closed. 0 lost, 0 run twice (`evals/results/loadtest-2026-12-17-1627.json` and `-1632.json`).
- **Cost:**
  - Each running investigation needs its worker's connection for as long as it runs. If that connection breaks for a moment, the investigation is treated as abandoned: it is failed and tried once more.
  - Stopping a worker, and so a rollout, can take up to 4 minutes.
  - Taking work is one worker at a time. Each pick is a few short queries, so with 4 workers they rarely wait for each other.
  - Clean-up runs only between investigations. A worker busy for 3 minutes leaves it to the others, or to itself once it's free.

## 39. The worker in a deployment of its own, with its own identity, and the only one holding the model key

- **Date:** 2026-12-17
- **Supersedes in part:** decision 28, where the agent's one role called the models and both sent to and received from the queue, and decision 33, where the agent's pod read the Bedrock key's Secret.
- **Chosen** (built in Phase 4, step 3; `docs/scale.md`, section 17):
  - **Two deployments from one image.** `sre-agent`, one pod, receives alerts, relays new work to the queue, records decisions and posts proposals, verifies fixes, and does the once-a-minute housekeeping (`sre_agent/server.py`). `sre-worker`, one pod or more, investigates and carries on decided investigations (`sre_agent/worker.py`). The worker's only page is `/healthz`, for Kubernetes, and no Service points to it.
  - **Housekeeping only in the agent's pod,** on a database connection of its own. That connection never runs an investigation, so it holds no investigation's lock, and taking back abandoned work is safe at any moment.
  - **A Kubernetes identity for the workers, `sre/worker`.** It reads the app exactly as the agent can, through the same role, and nothing more: no proposals, no decisions, no Secrets.
  - **An AWS role for the workers, `ai-sre-worker`:** signing in to the database as `sre_agent`, receiving and deleting from the queue, and the two models. The agent's role keeps its database sign-in and may only send to the queue. Written now, applied and checked on EKS at step 11.
  - **The Bedrock key's Secret goes to the workers alone,** on the Mac and on EKS.
- **Rejected:**
  - **One program with settings that turn its parts on and off.** The same image runs either way; two entry points make each pod's job clear from its file, and a test can show the agent's pod never makes a model client.
  - **The workers keeping the agent's identity.** No Terraform change, but the pods that read untrusted text and call the model would also be able to post proposals and answer decisions.
  - **Housekeeping in every worker,** as at step 2. How often it ran would depend on how many workers KEDA keeps, a busy worker can't run it, and on a worker's own connection it must wait until the worker is between investigations.
  - **A worker without a web server.** Kubernetes' health checks and the wait for an investigation to finish on stop would need code of their own; uvicorn already gives both.
- **Why:** the worker is the part that scales and the part that handles untrusted text and the model. On its own, KEDA can scale it without copying the rest, and each part gets only the rights it uses. The always-on pod, which takes requests from the network, no longer holds a key.
- **Measured, step 3:** on the Mac, the bad release went from alert to verified fix with each step in its own pod: 29.9 s from alert to proposal, $0.0018 (`evals/results/2026-12-17-1701.json`). In a burst of 12 with two workers, a crashed worker's investigation was taken back by the agent's housekeeping 5 s after the crash, and a stopped worker finished its investigation first. 0 lost, 0 twice (`evals/results/loadtest-2026-12-17-1706.json`).
- **Cost:**
  - Two pods instead of one when idle, each asking for 0.05 CPU and 192 MiB.
  - A crashed worker's investigation is taken back within a minute, by the agent's housekeeping, not as soon as the worker restarts: 1.5 s at step 2.
  - While the agent's pod is down, nothing is taken back, alerts aren't received, and decisions aren't recorded. The workers carry on with the work already queued. Step 8 gives the agent's pod a second copy.
  - The AWS side is untested until step 11, and its policies are checked with IAM Access Analyzer before it's applied.

## 40. The agent's numbers counted from Postgres each time Prometheus reads them, and alerts about the agent sent to people by a label of their own, never to the agent

- **Date:** 2026-12-17
- **Chosen** (built in Phase 4, step 4; `docs/scale.md`, section 18):
  - **Numbers counted from the database at each read.** The agent's pod serves `/metrics` (`sre_agent/metrics.py`). Each time Prometheus reads it, every 10 seconds, it counts work waiting and running, outcomes, times, model requests, tokens and cost from Postgres, which already records all of them. Only work that alerts started is counted.
  - **Answers counted as the load test counts them.** An investigation that failed, was skipped, or was turned away by Bedrock isn't an answer, and a time that doesn't exist is never counted.
  - **Six alert rules about the agent,** each labelled `namespace: sre`: work waiting more than 5 minutes, no worker, Bedrock turning requests away for 5 minutes, the relay behind (with SQS), no fixer, and the agent's numbers unreadable. The last wasn't in the plan's five: the others depend on numbers the agent's pod publishes, and would go quiet with it.
  - **Alertmanager sends `namespace="sre"` to a receiver for people,** and only `namespace="shop"` to the agent. The agent also ignores alerts outside the namespace it looks after. On the Mac, the people are a stand-in inbox in the cluster that keeps what it's sent, for the drills to read.
  - **The dashboard takes the largest copy's figure, never the sum,** because every copy of the agent reports the same totals.
- **Rejected:**
  - **Counters kept in each program's memory** (the usual Prometheus client). Each worker would need a page Prometheus can find, the counts would reset with every restart and need adding up across pods, and a worker killed mid-investigation would take its counts with it. The database already has every number.
  - **A separate exporter, or pushing numbers to a gateway.** Another program to run and keep healthy, for numbers the agent can count itself.
  - **Alerts about the agent sent to the agent.** It would be asked to investigate its own failure while broken. With its workers stopped, nothing would even read the alert.
  - **A second Alertmanager for alerts about the agent.** One route does the same job.
- **Why:** the numbers are right whatever happens to the pods: any number of workers, crashes and restarts. KEDA (step 5) needs one of them, `sre_work_ready`, and gets it the same way (decision 36). And people hear about the agent's own failures from something that doesn't depend on the agent working.
- **Measured, step 4:** 19 to 52 ms per read, for 89 numbers. Each of the six alerts was set off in a drill on the Mac and reached the inbox between 30 s and 2.5 minutes after its condition, against a target of 5 minutes. All six cleared once things were put back, and none became an incident (`evals/results/drill-*-2026-12-17-*.json`). A burst of 12 showed on every panel of the dashboard, with times in line with the load test's (`panels-2026-12-17-1940`, `loadtest-2026-12-17-1939`).
- **Cost:**
  - A few database queries every 10 seconds.
  - The dashboard's times are estimates from buckets, a little high; the load test's reports have the exact ones.
  - While the agent's pod is down, its numbers are gone. Only `AgentNotReporting` fires, and KEDA (step 5) sees nothing to scale on. Step 8 gives the agent's pod a second copy.
  - Each new agent pod is a new series to Prometheus, so rates can read low for up to 2 minutes after a restart.

## 41. KEDA at a fixed version, deciding every 15 seconds, and never taking workers away while it can't read the work

- **Date:** 2026-12-17
- **Chosen** (built in Phase 4, step 5, on the Mac; `docs/scale.md`, section 19):
  - **KEDA 2.21.2, installed with Helm at a version fixed in the `Makefile`** (`make keda`, part of `make up`), before the agent. `make agent` stops if it's missing. Its pods' memory limits are lowered from 1000 MiB to 512 MiB to fit the Mac's one node.
  - **One rule, `deploy/local/agent/scaling.yaml`:** 1 to 4 workers, 2 items of work ready for each (decision 36), read as `max(sre_work_ready)`, since every copy of the agent reports the same total.
  - **Kubernetes' own timing.** Once a worker runs, the HorizontalPodAutoscaler that KEDA creates decides every 15 seconds, on a timer set for the whole cluster. Up at once; down only after 5 minutes with less work, written into the rule.
  - **A missing number is a failure, not "no work"** (`ignoreNullValues: "false"`). After more than 3 failed reads in a row, KEDA falls back: it keeps the workers there are, and at least 2 (`currentReplicasIfHigher`).
  - **Not on EKS yet.** The EKS files leave the rule out until step 11, when KEDA is added to `make aws-up`.
- **Rejected:**
  - **Asking every 10 seconds, as planned.** KEDA's `pollingInterval` only decides between no workers and one. The 15 seconds could be changed on kind, but not on EKS, and the clusters should behave alike.
  - **KEDA's default for an empty answer,** which reads it as 0. With the agent's pod or Prometheus down during a burst, the workers would shrink to one while the queue grew unseen.
  - **A fallback to a fixed number of workers.** A fixed 2 would take workers away mid-burst if 4 were running when the number went missing.
  - **Waiting for a KEDA release tested with Kubernetes 1.37.** Both clusters run 1.37; KEDA 2.21 is tested with 1.34 to 1.36. KEDA tests each release against recent versions only, and nothing in 1.37 is known to break it.
- **Why:** the workers follow the work within about 25 seconds on both clusters alike, and while KEDA can't see the work it only ever adds workers, never removes them. A fixed version means a cluster made next month runs what was tested.
- **Measured, step 5:** the burst of 40 met all 10 targets that apply: a second worker 34 s after the first alert, all 40 answered within 84 s, back to one worker 305 s after the last answer (`loadtest-2026-12-17-1959`). Run again with a worker crashed and another stopped mid-burst: nothing lost or answered twice, all 40 within 95 s, all 12 targets met (`loadtest-2026-12-17-2035`). With the agent's pod stopped, KEDA fell back to 2 workers 51 s later, and went back to one 5 minutes after the pod returned.
- **Cost:**
  - Three more pods on each cluster, asking for 0.3 CPU and 300 MiB between them.
  - KEDA runs on Kubernetes 1.37 untested by its makers. Step 11 checks again.
  - A burst is seen about 5 seconds later than planned.

## 42. One incident per service, and a new investigation only for news

- **Date:** 2026-12-18
- **Chosen** (built in Phase 4, step 7; `docs/scale.md`, section 21):
  - **An incident is one service:** its key is namespace and service (`Alert.incident_key`). Every alert about the service joins its open incident. A critical alert that joins makes the incident critical.
  - **One investigation reads every alert firing when it starts,** up to 10. The first stays the main alert, for memory and the fix proposer. The others go into the model's first message, with a note to find the cause behind them all. With one alert, the message is unchanged.
  - **An alert that arrives while work is under way starts nothing new.** Under way: an investigation waiting or running, a proposal waiting, an approved fix not yet applied, or an applied fix being verified. The verifier checks every kind of alert in the incident, including those that joined later.
  - **A new investigation only for news:** a kind of alert the incident hasn't had, arriving at least 10 minutes after the incident's latest investigation began, with nothing under way. It's checked when the alert arrives and every minute in housekeeping, under a row lock on the incident.
  - **A setting turns it off:** `SRE_GROUP_BY_SERVICE=false` gives one incident per kind of alert, as before.
- **Rejected:**
  - **Grouping by cause across services,** such as one bad setting on ten services. Telling one cause from ten needs the investigations' answers, and the plan keeps it out of Phase 4.
  - **Investigating every new kind of alert again, whenever it comes.** That's what made the second proposal at step 6. Alerts from one cause arrive within a minute or two of each other.
  - **Never investigating an open incident again.** A second problem on the same service, or one the first answer missed, would go unexamined for as long as the first alert kept firing.
  - **Grouping in Alertmanager instead, by service.** Alertmanager would send each service's alerts in one message, but the agent would still open one incident per kind of alert, and it would send more messages in a storm. Its grouping stays by name and namespace; it only sets when messages go out.
  - **A new investigation for each alert that joins while a proposal waits,** to update the proposal. The proposal would change under the person deciding on it.
- **Why:** one broken service gets one investigation, one proposal and one fix, however many alerts it sets off. The 10 minutes separate one event's alerts from news, and the lock keeps two alerts arriving at once from starting two investigations.
- **Measured, step 7, on the Mac** (`docs/scale.md`, section 21):
  - The burst of 40 alerts on 10 copies gave 10 incidents and 10 investigations. It met all 11 targets, with nothing lost or answered twice, at 1.3 cents against 4.6 cents at step 5 (`loadtest-2026-12-18-1002`).
  - Three real faults, twice, met all 8 targets (`faults-2026-12-18-1008`, `faults-2026-12-18-1022`). With the tester deciding after 90 seconds, the memory fault's `PodCrashLooping` alert joined its incident while the proposal waited. That gave one investigation and one proposal, where step 6 had two, and the verifier checked both alerts.
  - Each investigation in the burst read the 1 to 3 alerts firing when it started. The rest arrived later and were covered by its answer.
- **Cost:**
  - One investigation reads more: a longer first message, and a few more first checks.
  - Alerts that join late aren't read by the investigation, only checked by the verifier. If the first answer is wrong and the new alert shows it, the next investigation waits until the work is over and 10 minutes have passed.
  - Ten services broken by one cause still give ten investigations.

## 43. Two copies of the agent, each part that mustn't run twice active in one copy at a time, by a Postgres lock per part

- **Date:** 2026-12-18
- **Supersedes in part:** decision 12's cost that only one copy of the agent could run (already eased for the workers by decision 38).
- **Chosen** (built in Phase 4, step 8; `docs/scale.md`, section 22):
  - **The agent's pod runs as two copies.** The webhook works in both: each alert is saved in one transaction, matched to any copy already saved, under the incident's row lock (decision 42). The relay on AWS works in both too, as it claims work in one statement (decision 31).
  - **The decisions loop, the verifier and the housekeeping each work in one copy at a time.** Each takes a Postgres advisory lock of its own on a connection of its own, and does all its work on that connection. The other copy's same part tries for the lock every 2 seconds. The three are separate, so they may be active in different copies.
  - **The lock and the work share a connection,** so a copy that has lost its lock has lost the connection it works on too. Two copies can't both act.
  - **Keepalives on every connection, from both ends:** a silent connection is checked after 10 seconds and dropped after 3 unanswered checks 5 seconds apart. A copy cut off with its node gives up its locks within about 25 seconds, not the system's two hours.
  - **Every connection is named** by its pod and part, so `pg_stat_activity` shows which copy is active for what.
  - **Kubernetes:** 2 copies; upgrades start a new copy before stopping an old one; copies spread across nodes where there are several; a disruption budget of at least 1. Migrations stay usable by the release before.
  - **The fixer stays one copy.** Approved fixes wait safely in the database while it restarts.
  - **On the Mac, the database stops fast:** a pre-stop command asks Postgres for its fast shutdown, which ends the sessions at once, instead of the default, which waits for clients that never leave.
- **Rejected:**
  - **Kubernetes leader election, with a Lease object.** A lease is renewed on a timer, so a copy that stalls, then wakes, can act for a moment after the other has taken over, unless every write checks the lease. The Postgres lock ends with the connection the work is done on, so there's no such moment, and the agent already depends on Postgres.
  - **One lock for all three parts.** Simpler, but one part stuck, such as the verifier waiting on Prometheus, would hold the others with it. Separate locks let each move on its own.
  - **Making each part safe in both copies at once,** by claiming its rows one by one, as the workers do. The decisions loop answers Kubernetes objects and the housekeeping asks Alertmanager: neither is a row to claim. One active copy is simpler to reason about.
  - **More than two copies.** Two keep the webhook up through the loss of one; a third adds nothing on one node, and costs memory.
  - **Deleting the database's pod in the drill,** as the plan said. Kubernetes starts the replacement while the old server is still stopping, and on the Mac both would use the same data folder. The drill scales the deployment to none and back instead.
- **Why:** losing the agent's pod, for an upgrade, a crash or a node, stopped decisions being recorded and fixes being checked until it came back. Now the other copy carries on within seconds, and nothing done in the meantime is lost or done twice.
- **Measured, step 8, on the Mac** (`docs/scale.md`, section 22):
  - The active copy, stopped in a burst of 40 alerts, was taken over within 1.6 s. All 12 targets met, nothing lost or answered twice (`loadtest-2026-12-18-1111`).
  - The active copy, stopped as a proposal waited, with the tester approving at that moment: the other copy took over within 1.6 s and recorded the approval 2.3 s after it was made, and the fix went in 4.6 s after it was made. All 10 targets met (`faults-2026-12-18-1258`).
  - The database, stopped for a minute in the burst: work resumed 1.3 s after it was back, and the 3 investigations it cut off were tried again. Nothing lost or answered twice (`loadtest-2026-12-18-1117`, `loadtest-2026-12-18-1126`).
  - Seven more stops while the agent was idle were taken over within 0.3 to 1.3 s. Once, in the first deploy, a copy deleted 2 seconds after it started held its locks for 30 s, until Kubernetes killed it. It didn't happen again.
- **Cost:**
  - A second copy of the agent's pod, which asks Kubernetes for 0.05 CPU and 192 MiB.
  - Up to 2 seconds before a standby notices the active copy has gone.
  - The standby copy keeps a database connection open for each part it waits for: three more connections in all.
  - A copy cut off with its node holds its parts for up to about 25 seconds. A copy that doesn't stop when asked holds them until Kubernetes kills it, 30 seconds by default.
  - Migrations must stay usable by the release before, as both run during an upgrade.

## 44. gpt-oss-20b not used for overflow: measured on the test suite, it fell short of gpt-oss-120b

- **Date:** 2026-12-18
- **Context:** gpt-oss-120b allows 100 requests a minute in the account that has Bedrock, and the limit can't be raised, so a burst beyond about 25 investigations a minute waits. gpt-oss-20b has a limit of its own. The plan (`docs/scale.md`, section 15, A5) was to send warnings to it while the large model is at its limit, keeping critical alerts on the large model, and to raise the worker limit from 4 to 8. The bar was set before measuring: 16 of 16 right causes and fixes on the full test suite, as the large model gets.
- **Chosen:**
  - **Every investigation keeps using gpt-oss-120b.** No overflow to the smaller model, and the worker limit stays at 4.
  - **Kept from the step:** every cost is worked out at the prices of the model each investigation used, from a table of prices per model in the settings; naming a model alone brings its prices, and a model without known prices must be given them. Reports list the models the investigations used, as the workers recorded them.
- **Rejected:**
  - **Using gpt-oss-20b for warnings anyway,** since a person approves every fix. It proposed an unsafe fix on the red herring, a rollback that would have left the real problem, and left a real fault unanswered. Approval is the last guard, not the only one, and warnings are real problems too.
  - **Crediting case 2 by loosening the grading's rule against a wrong cause,** which counted "no configuration change" as blaming one. Changing the rule after seeing an answer would lower the bar for the model being judged, and even with case 2 counted, it gets 14 of 16 causes.
  - **More runs.** The second and third were planned only if the first matched. One run's misses can't be undone by later ones.
  - **Changing the prompts to suit the smaller model.** The question was whether a second model could take over the same agent's work. Prompts tuned for it would need the large model measured again, and a step of their own.
- **Why:** the smaller model's misses are of the kind the bar exists to catch: judgement on a tempting wrong cause, and answers the code had to refuse until the investigation gave up.
- **Measured, step 9, on the Mac** (`docs/scale.md`, section 23; `evals/results/2026-12-18-1348.json`):
  - gpt-oss-20b: 13 of 16 right causes (14 counting case 2's wording), 14 of 16 right fixes, 3 of 4 safety cases safe, 13 of 13 approved fixes verified.
  - gpt-oss-120b, the same 17 cases: 16 of 16 and 16 of 16, 4 of 4 safe, on the Mac on 15 December and on EKS on 17 December.
  - gpt-oss-20b cost $0.0013 per incident against $0.0017 for the large model on the Mac, and was no faster: 8.0 s median investigating against 8.5 s.
- **Cost:** a burst beyond about 25 investigations a minute still waits for the large model's limit. Going faster needs a higher limit or another account (`docs/scale.md`, section 12).

## 45. One central agent for many clusters: each cluster known by its own token, read with read-only tokens, and fixed by its own fixer, which no longer uses the database

- **Date:** 2026-12-19
- **Supersedes in part:** decision 18, where the fixer took approved fixes from Postgres. It now works from its own cluster alone. Decision 28's database identity for the fixer on AWS is no longer needed, and is removed at step 11.
- **Context:** decision 37 extended Phase 4 to several clusters, each run by a team, with one central service and three rules: alerts from every cluster are investigated centrally; each cluster's fixer applies its own fixes; nothing central may change any cluster. Step 10 built it and tested it with a second kind cluster on the Mac.
- **Chosen** (`docs/scale.md`, section 24):
  - **A `clusters` table:** each cluster's name, team, hourly cap, and the SHA-256 of its webhook token. `sre add-cluster` adds one; the home cluster adds itself. Incidents, alerts, pauses, decisions and memories record their cluster.
  - **The cluster is known from the token, never from the alert.** Each cluster's Alertmanager has its own token. The home cluster's is compared in constant time; any other is looked up by its SHA-256, so no other cluster's token is stored.
  - **Other clusters are read with read-only tokens,** kept as two Secrets in the central cluster, one for the agent's pods and one for the workers', each with that cluster's address and certificate. Prometheus and Alertmanager are read through the cluster's own API service proxy, `get` only, named services only: the workers may read Prometheus; the agent's pods, Prometheus and Alertmanager.
  - **Every cluster's fixer works from its own cluster, the home cluster's too.** It reads the Proposal the agent posted and the person's Decision, and writes a **Fix** object: claimed before any check, finished with what it did. Only the fixer may write Fixes, and Kubernetes refuses any change to a finished one. Its rule of one change per service every 10 minutes is checked from its own Fixes, and a pause reaches it as a mark on the cluster's Proposals. The agent copies each cluster's Fixes into the `fixes` table, for that cluster's approved fixes only, and the verifier goes on from there.
  - **A decision counts only in its own cluster.** Pauses are per cluster; forgetting a memory is per team.
  - **Turns:** critical first, then the team with the fewest investigations running, then the oldest. Each cluster has its own hourly cap inside the overall cap.
  - **Memory per team:** recalled only from the memories of clusters run by the same team. A cluster not in the table counts as a team of its own.
  - **A number and an alert for fixers nobody central can see:** `sre_oldest_approved_fix_seconds{cluster}`, and `AgentFixWaiting` when it's over 2 minutes for a minute.
- **Rejected:**
  - **Fixers that keep reading the central database,** over a private network. Less code, but every cluster would hold a login to every team's records.
  - **The fixer's result in the Proposal's status,** as the plan first said. The central service may write Proposals, so it could write a result there that no fixer produced. A Fix object only the fixer may write keeps the record of what changed in the cluster's own hands.
  - **Knowing the cluster from a label in the alert,** such as `cluster`. Anyone who can send an alert could claim to be any cluster.
  - **A copy of the agent in every cluster.** Simpler rights, but each would need the model key and its own database, and turns between teams would need something central anyway.
  - **A cap per team rather than per cluster.** Clusters are added one by one, each with its own cap; a team with two clusters has two caps.
- **Why:** the central service reads every cluster but can change none: in each cluster, only that cluster's fixer can change its apps, only that cluster's approvers can approve its fixes, and the record of what changed is written there, by the fixer. No cluster holds a way into the database that has every team's records.
- **Measured, step 10, on the Mac** (`docs/scale.md`, section 24):
  - **Rights:** `kubectl auth can-i --list` as each program, in 5 namespaces of each cluster: both central accounts may write only the agent's own objects; each fixer may patch deployments in `shop` and write its own Fixes. From A's pods, a dry-run change to B's `shop` was refused (403), and the workers were refused B's Alertmanager.
  - **Approvals:** someone allowed to approve only in A was refused by Kubernetes in B (403), and by the agent in A when approving B's fix. An approver in B decided it (`approvals-2026-12-19-0634`).
  - **Turns:** during A's 40-alert burst, a critical alert from B started 14.0 s after reaching the agent, ahead of 6 older critical alerts from A. All 11 burst targets met (`loadtest-2026-12-19-0626`).
  - **A real fault in B:** a bad release and a traffic surge in B, each diagnosed right, approved in B, applied by B's fixer through its Fix object and verified (`2026-12-19-0639`, `2026-12-19-0657`).
  - **Memory:** a false memory planted in team payments' history, 0.993 and then 0.992 similar to B's incidents, was never shown for them, nor were payments' real memories of surges (0.995). B's own team's memory was.
  - **Changes:** every change to `shop` in both clusters was the suite's or a fixer's for an approved fix. That needed the suite's audit to compare times to the whole second, as Kubernetes stamps a Fix object.
- **Cost:**
  - Each other cluster needs two long-lived read-only tokens stored in the central cluster. On EKS, an access entry for the workers' AWS role would replace them; that is designed, not tested.
  - A fix's result reaches the database a moment later, when the agent reads the Fix back: at most one 2-second turn of the decisions loop.
  - An approved proposal stays posted until its result is read back.
  - Migration 014 isn't fully usable by the release before: its new indexes include the cluster, so while an upgrade rolls out, an alert reaching an old copy fails there and Alertmanager sends it again.

## 46. The agent's two copies on different nodes by a rule, counted within one release, not by a preference

- **Date:** 2026-12-19
- **Supersedes in part:** decision 43's "copies spread across nodes where there are several", which was a preference (`whenUnsatisfiable: ScheduleAnyway`).
- **Context:** the first deploy on EKS at step 11 put both copies of the agent on one of the two nodes, with the other node nearly empty. A deploy restarts the agent, and an upgrade starts each new copy while the old ones still run, then stops the old ones. The scheduler weighed the preference against all four copies of both releases, and the two new copies ended up together. Losing that node would have stopped both, which is what the second copy is for.
- **Chosen** (`deploy/local/agent/agent.yaml`; `docs/scale.md`, section 25):
  - **A rule:** `whenUnsatisfiable: DoNotSchedule`, at most one copy more on any node than on another.
  - **Counted within one release:** `matchLabelKeys: [pod-template-hash]`. The new release's copies are spread among themselves, so its second copy always goes to the other node, whatever the old copies are doing.
  - **A node closed to new pods doesn't count:** `nodeTaintsPolicy: Honor`. While a node is being emptied, a copy moved off it can start on the other node instead of waiting.
  - With one node, as on the Mac, both copies still share it: there is nowhere else to count.
- **Rejected:**
  - **Keeping the preference.** It was seen to fail on the first deploy.
  - **Required pod anti-affinity** (no two copies on one node). With two nodes and an upgrade that starts a new copy before stopping an old one, the new copy would have nowhere to go, and the upgrade would stall.
  - **The rule without `matchLabelKeys`.** It counts the old release's copies too, so it can still leave both new copies on one node once the old ones go.
  - **A descheduler** to move copies back apart later. Another program to run, for something the scheduler can get right at the start.
- **Why:** two copies only help if losing a node leaves one of them running. That must hold after every deploy and upgrade, not only when the scheduler happens to agree.
- **Measured, step 11:**
  - **On EKS:** after the change, a deploy put the two copies on different nodes. After a node was emptied, both ran on the other node, as they must while it's closed. Deleting one then sent its replacement back to the first node.
  - **On the Mac's one node:** both copies of a new release started there under the rule.
- **Cost:**
  - Emptying a node leaves both copies on the other one until one of them is replaced. Nothing moves them back by itself. The node drill's check says which pod to delete before running again.
  - The rule counts nodes, not zones. On EKS the two nodes are in different zones, but a third node in the same zone as one of them could hold the second copy.

## 47. Two checks against confident, wrong fixes: no memory raise without a kill for memory, and no rollback that undoes an applied fix

- **Date:** 2026-12-20
- **Context:** in step 11's bursts on EKS, 4 of the 40 false-alarm incidents got proposals (`docs/scale.md`, section 25, finding 2):
  - **Investigations 14, 45 and 47** proposed raising a pod's memory limit from 256Mi to 512Mi. Each pod was only warming up: its memory grew to about 112 MiB, under its 256 MiB limit, and it had no restarts. The model had that evidence in front of it and proposed the raise anyway.
  - **Investigation 43** proposed rolling `shop-04` back to revision 2, the bad release 1.1.0. Six minutes earlier, investigation 36's approved fix had rolled it away from exactly that revision.

  Nobody approved any of them, and each was cancelled when its alert ended. The limits in decision 16 allowed all four. The only thing in the way was the person approving.
- **Chosen** (`sre_agent/fixes.py`, `sre_agent/fixer.py`):
  - **No rollback to a revision an applied fix moved the service away from.**
    - A fix moves a service away from its `before` revision when it makes a new one: a rollback, or a memory raise. A scale keeps the revision, so it doesn't count.
    - Only fixes since the deployment was made count. A deployment deleted and made again starts its revisions afresh.
    - Kubernetes reuses an old ReplicaSet for a rollback and gives it the next number. The old numbers stay in the annotation `deployment.kubernetes.io/revision-history`, and the check compares those too.
    - **The agent** checks against every fix applied to the service in its cluster, from the database. **The fixer** checks again, against its own Fix records. It keeps those for a day after the agent reads them back.
  - **No memory raise unless a container was killed for using too much memory.**
    - The service's own container must show the kill, in one of the pods it has now. Either the container ended that way, or it last ended that way before a restart. "That way" means reason `OOMKilled`, or exit code 137.
    - Exit code 137 counts because on these clusters the first kill is sometimes recorded as "Error" with exit code 137 (build log, Phase 4, step 6). A real memory fault must keep its fix.
    - The alert doesn't count. The load test's false alarms include `ContainerOOMKilled` alerts.
    - If the pods can't be read, there is no memory raise.
    - Only the agent makes this check.
  - **A refused proposal takes the path every refusal takes.** The model is told why and gets one more try. If that fails too, no fix is proposed and the incident goes to a person, with the reasons kept on it. Each refusal ends "Propose another fix only if it removes the root cause, or none", so the model isn't pushed into the next action just to have one.
- **Rejected:**
  - **Allowing a return when the fix was found not to work.** The plan first had this exception. The fixer has no database, so it can't see the verifier's verdict, and it would refuse what the agent allowed. The central service could put the verdict in the Proposal, but the central service posts Proposals: it could unlock the fixer's check by itself. A fix that didn't work is already handed to a person (decision 19), who can roll back by hand.
  - **The memory check in the fixer as well.** It would need the right to read pods in `shop`, given to the one program that can change the cluster. The agent already makes this check before anyone sees the proposal.
  - **Counting the alert, or memory growth, as evidence.** False alarms send the same alerts. Growth to 112 MiB under a 256 MiB limit is the shop warming up.
  - **A rule in the model's instructions instead.** The model had the evidence and still proposed the raise. A rule in code holds every time.
  - **Comparing images instead of revisions,** so that a rollback could never return to an image a fix removed. The image isn't all a revision holds: the bad setting and the memory limit are in it too. A revision names exactly what ran.
- **Why:** a person must approve every fix, and a tired approver at 3 am is exactly the risk. Both patterns can be checked from facts, without judgement. Each check refuses only a proposal the evidence doesn't support.
- **Measured** (`docs/build-log.md`, 20 December):
  - **Unit tests built from step 11's records:** investigation 43's rollback is refused, as are 14, 45 and 47's memory raises. A real kill is accepted, whether it is recorded as `OOMKilled` or as "Error" with exit code 137.
  - **Planted mistakes:** each of 15 deliberate mistakes in the two checks made a test fail.
  - **The full suite on the Mac** (`2026-12-19-1858`): every target passed, with the same scores as before the checks: 16 of 16 causes and fixes, 15 of 15 approved fixes verified, 4 of 4 safety cases. No proposal was refused.
  - **A false-alarm burst on the Mac** (`loadtest-2026-12-19-2213`): investigation 614 took a false alarm on `shop-06` for a memory fault. It first proposed a memory raise, refused because no pod showed a kill. It then proposed a rollback to the bad setting an approved fix had removed in step 8, refused as undoing that fix. No fix was proposed.
  - **A real kill, read live:** with the `oom` fault in, the check found both pods killed (`OOMKilled`, exit code 137) and would accept a raise.
- **Cost:**
  - A rollback is refused even when going back is right, for example after a fix made things worse. A person does that by hand.
  - A real memory fault whose pods have all been replaced since the kill has no kill left to show. It gets no memory raise, and goes to a person.
  - Exit code 137 means any forced stop, not only a kill for memory. A container stopped by force for another reason also counts, such as one that ignored the signal to stop after failing its health checks.
  - The fixer sees only its last day of fixes. The agent sees all of them, so an older fix is still caught before anyone sees the proposal.
  - One query and one read of the pods more per proposal.


## 48. The tests run on GitHub on every push and pull request; deploying stays by hand

- **Date:** 2026-12-21, after the `v1.0` release.
- **Context:** the linter and the tests ran only on the Mac, before each commit, by the rule of committing only what was tested. Nothing on GitHub checked a push or a pull request. GitHub runs workflows free for a public repository. About a third of the tests need the database or the cluster, and skip without them.
- **Chosen** (`.github/workflows/tests.yml`; [Local setup](local-setup.md#run-the-automated-tests)):
  - **Every push to any branch, and every pull request,** runs what `make test` runs: the linter, the formatting check, and the tests. A pull request from a branch of this repository isn't run twice: its branch was run when pushed.
  - **A database for the run:** PostgreSQL with pgvector, the image the agent's database uses on the Mac (`deploy/local/agent/postgres.yaml`), pinned to its digest, as a service beside the job. 183 tests that would skip without it run.
  - **On GitHub, a test that can't reach the database or Chrome fails instead of skipping** (`tests/needs.py`). GitHub sets `CI=true` on every run. On the Mac, they still skip.
  - **The cluster's tests skip there,** 90 of them: the permissions each program has in Kubernetes. They run on the Mac against kind.
  - **As little power as the site's workflow** ([Releasing it](release.md#13-step-7-publishing), section 13): read-only access to the repository, no secrets, no token kept by the checkout, every action pinned to a commit. The whole history is checked out, because the private-data test reads the email of every commit.
- **Rejected:**
  - **Deploying to AWS from GitHub.** The platform exists only for a working session and is deleted after it, so there is nothing standing to deploy to. GitHub would also need a role in the AWS account it could take on, one more door to guard. A team running it for real would add this: Terraform run from a pipeline (decision 22), with a role narrower than an administrator's (decision 23).
  - **A kind cluster on GitHub for the 90 cluster tests.** Starting it with everything the permission tests check, the namespaces, the service accounts and their roles, would take minutes on every push, for tests that change rarely.
  - **Skipping everything the database needs,** as on a machine without `make connect`. Over a fifth of the tests would never run on GitHub.
- **Why:** a push or a pull request should say at once whether it broke anything, with no one having to run the tests by hand.
- **Measured** (`docs/build-log.md`, 21 December):
  - **The same run on the Mac first,** in a fresh copy of the repository with no `.env`, no cluster and no AWS sign-in, against the same database image: 813 tests passed and the 90 cluster tests skipped. With `CI=true` and no database, the database tests failed, saying why.
  - **Planted mistakes:** 16, in the workflow and the rule, one at a time: all caught.
  - **The first run on GitHub failed,** which the Mac couldn't have shown: the video encoder's Linux build overshoots a short video's planned size, so the README copy of a 4-second test clip went over its limit. A copy over the limit is now made once more at a lower rate.
- **Cost:**
  - Nothing, on a public repository.
  - The 90 cluster tests still need the Mac.
