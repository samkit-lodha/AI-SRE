# Releasing it (Phase 5)

> **Status:** started on 20 December 2026. Step 1, the release check, is done. Steps 2 to 8 are next.

Phases 0 to 4 built the agent and tested it, on a laptop and on AWS. Phase 5 turns that work into something a stranger can understand in a few minutes, and try without an AWS account. The scope says when it is done:

> A visitor can understand the project and replay an incident without any AWS running.

This page is Phase 5's plan, and the record of each step as it is done, like [Handling alert storms](scale.md) was for Phase 4.

## Contents

1. [Who it's for, and what they'll get](#1-who-its-for-and-what-theyll-get)
2. [The plan: eight steps](#2-the-plan-eight-steps)
3. [How a replay will work](#3-how-a-replay-will-work)
4. [Decisions along the way](#4-decisions-along-the-way)
5. [What it costs](#5-what-it-costs)
6. [Not in Phase 5](#6-not-in-phase-5)
7. [Step 1: the release check](#7-step-1-the-release-check)

---

## 1. Who it's for, and what they'll get

Three kinds of visitor, with different amounts of time:

| Visitor | What they want to know | Where they'll find it |
| --- | --- | --- |
| A curious engineer, with 5 minutes | What it does, and whether it works | The README, then one incident in the replay |
| An SRE weighing up the approach | How it was tested, the numbers, and where it falls short | The benchmark write-up, and the limits in the guide |
| Someone who wants to run it | How to start it on a laptop and break things on purpose | [Local setup](local-setup.md), then the [guided tour](guide.md) |

The way through, from the first page:

```mermaid
flowchart LR
    readme["README<br/>what it is, in 2 minutes"] --> replay["Replay site<br/>watch a real incident,<br/>make the decision yourself"]
    replay --> bench["Benchmark write-up<br/>how it was tested,<br/>results and limits"]
    replay --> guide["Guided tour<br/>the whole story,<br/>step by step"]
    bench --> setup["Local setup<br/>run it on a laptop"]
    guide --> setup
    readme --> video["Video<br/>2 to 4 minutes"]
    video --> replay
```

Nothing on that path needs AWS, a server or a login. The replay site is a set of files a browser opens.

## 2. The plan: eight steps

| Step | What it builds | Done when | Cost |
| --- | --- | --- | --- |
| 1. Release check | A scan of every version of every file, and every commit message, for anything private. A test that keeps it out from now on | Nothing private in the files, and the owner has what's left to decide | Nothing |
| 2. Incidents exported | `sre export`, which writes one investigation's whole record to one file, with private details masked | About 8 chosen incidents exported, and tests show the masking holds | Nothing: the records already exist |
| 3. The replay site | Static pages that play an incident back, step by step, and let the visitor approve or reject the fix | Every exported incident plays to its end in a browser, with no network | Nothing |
| 4. Benchmark write-up | A new page, `benchmark.md`: the tests, the results of every phase, the models compared, the bursts, costs and limits. Charts drawn by a script from the saved results | Every number in it is checked against a results file | Nothing |
| 5. Final docs pass | The README rewritten as the front door; the guide's end-of-Phase-5 update | A newcomer's path through the docs works, and a test checks the headline numbers | Nothing |
| 6. The video | 2 to 4 minutes, recorded from the replay site | The owner has watched it and is happy with it | Nothing |
| 7. Publishing | A licence, the site on GitHub Pages, a `v1.0` release with notes | Published, with the owner's approval at the step | Nothing on a public repository |
| 8. Close-out | The build log, the scope marked done, final checks. The Bedrock key's policy narrowed back to two models | Every check passes, and the owner has approved the key change | Nothing |

Each step is tested, shown to the owner, and committed only then, as in the earlier phases.

```mermaid
flowchart TD
    s1["1. Release check"] --> d1{"Owner: what to do<br/>about the history?"}
    d1 --> s2["2. Incidents exported"]
    s2 --> d2{"Owner: which incidents?"}
    d2 --> s3["3. Replay site"]
    s3 --> s4["4. Benchmark write-up"]
    s4 --> s5["5. Final docs pass"]
    s5 --> s6["6. Video"]
    s6 --> d3{"Owner: licence, going<br/>public, where the video lives"}
    d3 --> s7["7. Publishing"]
    s7 --> s8["8. Close-out"]
```

## 3. How a replay will work

**Everything the agent did is already recorded.** For each investigation, the database keeps the alert, every tool the agent called with its exact answer, the diagnosis with its quotes, the proposal, the person's decision, what the fixer did, and every check the verifier made. A replay plays those records back in order. Nothing is run again, and no model is called.

Here is what one recorded incident holds. Investigation 614 came from the false-alarm burst on 19 December, on the Mac:

| Stage | What was recorded for investigation 614 |
| --- | --- |
| The alert | `PodCrashLooping` on `shop-06`, started 22:14:02 UTC. Three more alerts about the same service joined the same incident |
| Taken by a worker | 22:14:13, 11 seconds after the alert |
| Past incidents recalled | Three, each 0.72 similar: hints, not answers |
| What it read | 9 tool calls in all, each with its exact answer: the deployment, its rollout history, the pods, four metrics and two kinds of log |
| The diagnosis | "The container exceeds its 256Mi memory limit during startup, triggering OOMKilled", with medium confidence. Its own second quote shows memory at about 112 MiB, "well below the limit" |
| The proposals | A memory raise, refused because no pod showed a kill for memory. Then a rollback to revision 4, refused because an approved fix had moved `shop-06` away from that revision |
| The outcome | Diagnosed, with no fix proposed, at 22:14:28: 15 seconds of work |

**How a record becomes a replay:**

```mermaid
flowchart LR
    db[("The Mac's database<br/>623 investigations,<br/>5,332 tool calls")] --> export["sre export<br/>one investigation,<br/>private details masked"]
    export --> file["One JSON file<br/>per incident"]
    file --> site["Replay site<br/>static pages,<br/>no server"]
    site --> visitor(["A visitor's browser"])
```

**Where the records come from.** The database on EKS was deleted with the platform after each session, so its incidents survive only as the summaries in `evals/results/`. The replays come from the Mac's database instead. It holds the final full test run of 19 December (`2026-12-19-1858`), which used the code as it is now, and the false-alarm burst after it.

**What the visitor does.** They pick an incident and press play. The page shows what the agent looked at and why, the quotes it gave and how code checked them, and the proposal exactly as a person saw it. At the approval, the replay stops and asks the visitor: approve or reject? Then it shows what really happened: the fixer's checks, the change, and the verifier's checks until the symptom was gone.

**What is masked on export.** Login names become roles, such as "the approver". Account numbers become `<account>`, as in every saved report since 20 December. The test written at step 1 then checks the exported files too.

## 4. Decisions along the way

Each decision is asked for at the step that needs it, not before.

| Decision | Needed at | Options | Recommendation |
| --- | --- | --- | --- |
| The personal email in the commit records, and an old line with the login name (section 7) | After step 1 | Leave the history as it is; use GitHub's private address from now on; or also rewrite the 46 commits | **Decided on 20 December:** GitHub's private address from now on, and the history left as it is |
| Which incidents to replay | Step 2 | A set covering each kind of fault, the false alarm, the attacks and the refusals | About 8, listed at step 2 before anything is exported |
| The video | Step 6 | Recorded automatically from the replay site, with captions; or recorded and narrated by the owner | Automatic, recorded on the Mac at no cost |
| A licence | Step 7 | MIT, Apache-2.0, or none | MIT or Apache-2.0. Without one, nobody may reuse the code |
| Going public, and where the site lives | Step 7 | GitHub Pages, which on a free plan needs a public repository; or the files only, opened from a copy | GitHub Pages |
| Where the video lives | Step 7 | Attached to the GitHub release, or on a video site | Attached to the release, to keep the repository small |
| Narrowing the Bedrock key back to two models | Step 8 | Narrow it, or leave gpt-oss-20b allowed | Narrow it: the agent uses only two models. The key's account is changed only with the owner's OK |

## 5. What it costs

- **AWS: nothing.** No EKS session is needed. The replay, the write-up and the video all come from records that already exist.
- **Model calls: nothing,** unless an incident is recorded again. A fresh full test run on the Mac costs about 3 cents.
- **Hosting: nothing,** with GitHub Pages on a public repository.

The Bedrock key in use expires on **16 January 2027**. Phase 5 doesn't need it, but anything after that does.

## 6. Not in Phase 5

These stay for later phases (listed in [Handling alert storms](scale.md#left-for-later-phases), section 26):

- Approvals where people already are, with a notice when a fix is proposed.
- The models from the platform's own AWS account.
- Grouping alerts across services, for storms with one shared cause.
- New cases in the test suite.

---

## 7. Step 1: the release check

Before anything goes public, the whole history was searched for anything that shouldn't be there. Git keeps every version of every file ever committed, so a value removed later is still in the history. The check read all of them.

### What was looked for, and how

```mermaid
flowchart LR
    local["Private values, gathered<br/>on the Mac from files git ignores<br/>and the Mac's own settings"] --> list["A list readable<br/>only by the owner,<br/>never printed"]
    list --> scan{"Every version of every file,<br/>on every branch,<br/>and every commit message"}
    patterns["Patterns for anything<br/>that looks private: keys, tokens,<br/>addresses, account numbers"] --> scan
    scan --> report["Findings, by kind,<br/>file and commit,<br/>with the values masked"]
```

- **The private values:** both AWS account numbers, the names of the IAM users that hold Bedrock keys, the Terraform state bucket's name, the Mac's names, the owner's name, email and login, and the Bedrock key itself. They were read from files git ignores (`.env`, `.eks/`, Terraform's local files) and from the Mac's settings, then searched for exactly.
- **The patterns:** AWS access keys, Bedrock keys, private keys, Kubernetes certificates and tokens, signed tokens (JWTs), ARNs with an account number, queue and database addresses, IP addresses, 12-digit numbers, email addresses, and every place a password, secret or token is set.
- **Where:** 742 distinct versions of files, reachable from every branch, the 8 on the Mac and the 7 on GitHub, across 46 commits, and the 46 commit messages.

### Results

| Check | Result |
| --- | --- |
| Account numbers, IAM user names, the state bucket, the Mac's names, the owner's name and email, the Bedrock key | **None** in any version of any file, or in any commit message |
| Keys, private keys, certificates, signed tokens | None. The one "secret" found, `hunter2hunter2`, is a made-up value in a test |
| Account numbers of any kind | Only AWS's own examples, `123456789012` and `111122223333`. The other 12-digit numbers are inside the dependency lock file's checksums |
| IP addresses | No public ones. Only private addresses: the deleted AWS network's (`10.20.x.x`), the cluster's own, `127.0.0.1`, and the address ranges set aside for examples |
| Email addresses | Only made-up ones in tests |
| Files that shouldn't be tracked | None. `.env.example` is the only settings file tracked. It holds the region and an empty line for the key |
| The screenshot, `docs/images/burst-dashboard.png` | Only the dashboard: no address bar, no names |
| **The owner's login name** | **Once**, in the build log, quoted from a fixer's refusal: "Fixes are paused by … since 15:24". **Masked now** as "[login name]", as the guide already writes it. It is still in the history, since 15 December (commit `7823a4b`) |
| **The commit records** | **Every commit's author and committer email is the owner's personal address.** It isn't in any file, but anyone who can see the repository can read it from the commits |

### Findings

1. **The personal email address in the commit records.** Git records an author and an email with every commit, and GitHub shows them to anyone who can see the repository. There were three ways to handle it:
   - **Leave it.** Many public projects do.
   - **Use GitHub's private address from now on.** GitHub gives every account a `noreply` address that stands for the person without showing their email. It is set once, in git and in GitHub's settings, where GitHub can also refuse any push that would show the real address.
   - **Also rewrite the history,** replacing the address in all 46 commits, and removing the login name from the old versions of the build log at the same time. Every commit then gets a new ID, and every branch on GitHub must be replaced by force. If the repository is already public, copies made before can keep the old history, and GitHub can keep old commits reachable by their IDs for a while. No document names a commit ID, so no link would break.

   **The owner chose the private address from now on,** on 20 December, and to leave the history as it is. This repository's git settings now commit with the address GitHub gives the account, `<id>+<username>@users.noreply.github.com`, starting with step 1's commit. The name on commits is unchanged. Two settings on GitHub's website complete it, under Settings, Emails: "Keep my email addresses private", and "Block command line pushes that expose my email".
2. **The login name in the old versions of the build log.** It is masked in the current file. With the history left as it is, the old versions keep it.
3. **The folder `site/` is ignored by git** (`.gitignore`, under "Docs site"). The replay site at step 3 must go somewhere else, or that line must change.
4. **There is no licence.** Without one, the code is visible but nobody may reuse it. This is for step 7.
5. **The README speaks to people following the build,** phase by phase, rather than to a newcomer. This is for step 5.
6. **Left as they are:** the private addresses of the deleted AWS network in the docs and results, which can't be reached from outside and no longer exist; and the made-up people, secrets and account numbers in the tests.

### Keeping it out from now on

A new test, `tests/test_private.py`, runs with all the others. On the Mac it reads the login name, the computer's name, every email in the commit records except GitHub's private addresses, and the account numbers in the files `make aws-connect` writes, and fails if any file of the repository contains one: tracked files, and new ones git doesn't ignore, so a file is checked before its first commit. On a machine where none of them can be found, it has nothing to check. Planting the login name in the README, in a sentence and in a file path, and in a new file not yet added to git, made it fail each time. So did planting the personal email from the old commits.

The values come from the machine at test time, so the test itself holds nothing private.
