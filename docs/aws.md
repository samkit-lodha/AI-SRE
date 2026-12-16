# Running on AWS

> **Status:** Phase 3, steps 1 and 2 of 10 (16 December 2026). The network and the Kubernetes cluster can be created with one command and deleted with another, and both have been tested. The agent itself still runs on the Mac. It moves to AWS in step 6.

Phases 0 to 2 ran everything on one Mac, apart from the AI model calls. Phase 3 moves the same system to Amazon Web Services (AWS), so that it runs the way it would in a real company. Two rules shape how:

- **Everything is written as code.** Nothing is set up by clicking around the AWS console, so the whole platform can be read, reviewed, rebuilt and deleted the same way every time.
- **It only exists while it's being used.** A cluster costs money every hour it runs, even when idle. So the platform is created at the start of a working session and deleted at the end. Only a small storage bucket stays.

This page explains what has been built so far, how to use it, what it costs, and what went wrong along the way. Each section starts in plain language and then gives the details.

## Contents

1. [The big picture](#1-the-big-picture)
2. [Words you'll meet](#2-words-youll-meet)
3. [Signing in](#3-signing-in)
4. [Terraform's record: the state bucket](#4-terraforms-record-the-state-bucket)
5. [Creating and deleting the platform](#5-creating-and-deleting-the-platform)
6. [What gets built](#6-what-gets-built)
7. [The checks](#7-the-checks)
8. [What it costs](#8-what-it-costs)
9. [When things go wrong](#9-when-things-go-wrong)

## 1. The big picture

```mermaid
flowchart LR
    mac["Your Mac<br/>Terraform, kubectl, AWS CLI"]

    subgraph aws["AWS account, Sydney (ap-southeast-2)"]
        direction TB
        bucket[("State bucket<br/>Terraform's record<br/>always there")]
        subgraph platform["The platform: created per session"]
            net["Network<br/>2 zones, private subnets"]
            eks["Kubernetes cluster (EKS)<br/>2 ARM nodes"]
        end
        later["Coming in steps 3–6:<br/>database, image registry,<br/>queue, identities, the agent"]
    end

    mac -->|"make aws-up / aws-down"| platform
    mac -->|"reads and writes the record"| bucket
    mac -->|kubectl| eks
    later -.-> platform
```

Phase 3 is built in ten steps:

| Step | What | Status |
| --- | --- | --- |
| 1 | Access and guardrails: an AWS account, safe sign-in, budgets, Terraform's state bucket, a Bedrock key | Done 16 Dec, except testing the Bedrock key, which waits for AWS |
| 2 | Network and cluster, with `make aws-up` and `make aws-down` | Done 16 Dec |
| 3 | Data and images: a managed Postgres database, a registry for the app's images | Next |
| 4 | Identities: each program gets only the AWS rights it needs, with no stored keys | |
| 5 | SQS as the queue between alerts and the agent | |
| 6 | Deploy the platform: the app, monitoring, the agent and the fixer on EKS | |
| 7 | Approvals with a real identity instead of a login name | |
| 8 | Faults and tests on EKS | |
| 9 | A full 17-case test run, then delete everything and scan for leftovers | |
| 10 | Close-out | |

## 2. Words you'll meet

| Word | What it means here |
| --- | --- |
| **Terraform** | A tool that reads a description of infrastructure, such as "a network with these subnets and a cluster with two servers", and makes AWS match it. Run it again and it changes only what differs. |
| **State** | Terraform's record of what it created, so it knows what to update or delete next time. |
| **Region and zone** | A region is a city's worth of AWS data centres; we use Sydney. A zone is one separate data centre inside it. Using two zones means one can fail without taking everything down. |
| **VPC and subnet** | A VPC is a private network inside AWS. Subnets are slices of it. A *public* subnet can be reached from the internet; a *private* one can't. |
| **NAT gateway** | A one-way door: servers in private subnets can go out to the internet through it, but nothing on the internet can come in. |
| **EKS** | AWS's managed Kubernetes. AWS runs the control plane, the part that makes decisions; we supply the servers, called *nodes*, that run the containers. |
| **Add-on** | A system component EKS installs and keeps up to date in the cluster, such as pod networking or DNS. |
| **IAM user and role** | AWS identities. A *user* is a person or a program with its own login; a *role* is a set of rights that something, such as a server or a pod, can take on for a while. |
| **MFA** | Multi-factor authentication: a password plus a code from an app or a passkey. |
| **Root user** | The account's owner, with unlimited power. Used only for emergencies. |

## 3. Signing in

**In short:** you sign in to AWS in the browser, with MFA, and the command line borrows that sign-in for up to 12 hours. No passwords or keys are saved on the Mac.

The account has two kinds of human identity:

| Identity | Used for | Protection |
| --- | --- | --- |
| Root user (the account's email address) | Emergencies and billing changes only | Long unique password, MFA |
| An IAM user with `AdministratorAccess` | Everything else, in the console and on the command line | Password, MFA |

The command line, Terraform and `kubectl` all sign in through one AWS CLI profile called `ai-sre`. `aws login` fills it with short-lived credentials taken from a browser sign-in:

```mermaid
sequenceDiagram
    actor You
    participant CLI as AWS CLI
    participant Browser
    participant AWS
    You->>CLI: aws login --profile ai-sre
    CLI->>Browser: open the AWS sign-in page
    You->>Browser: sign in as the IAM user, with MFA
    Browser->>AWS: confirm the CLI may use this sign-in
    AWS-->>CLI: temporary credentials, renewed automatically for up to 12 hours
    Note over CLI: Terraform and kubectl use the same profile
```

To set it up, once:

```sh
aws configure set region ap-southeast-2 --profile ai-sre
aws login --profile ai-sre
aws sts get-caller-identity --profile ai-sre   # "Arn" should end in :user/<your IAM user>
```

After 12 hours, or whenever a command says to sign in, run `aws login --profile ai-sre` again.

**Guardrails on the account:**

- **Budgets.** Two monthly AWS budgets, $50 and $25, email when spending passes their thresholds. They warn; they don't stop anything. Deleting the platform after each session is what keeps costs low.
- **The Paid plan.** New AWS accounts start on a Free plan that only allows small servers, and it refused our nodes (section 9). The account was upgraded to the Paid plan; its $120 of sign-up credits carried over.
- **A server limit.** A new account may run 8 virtual CPUs of ordinary on-demand servers at once. The two nodes use 4.

Why `aws login` rather than IAM Identity Center or saved access keys is explained in [decision 23](decisions.md#23-signing-in-with-aws-login-in-an-account-the-owner-fully-controls-on-the-paid-plan).

## 4. Terraform's record: the state bucket

**In short:** Terraform keeps a record of everything it created. That record lives in an S3 bucket in the account, so it isn't lost with a laptop, and two people (or two terminals) can't change things at the same time.

```mermaid
flowchart LR
    tf["Terraform on the Mac"]
    subgraph s3["S3 bucket: ai-sre-tfstate-ACCOUNT"]
        state["platform/terraform.tfstate<br/>(every version kept)"]
        lock["platform/terraform.tfstate.tflock<br/>(present only during a change)"]
    end
    aws["AWS resources"]
    tf -->|"1. take the lock"| lock
    tf -->|"2. read the record"| state
    tf -->|"3. create, change, delete"| aws
    tf -->|"4. save the new record, drop the lock"| state
```

The bucket is created once per account, by its own small Terraform stack in `deploy/aws/bootstrap`:

```sh
make aws-bootstrap   # shows what it will create and asks before creating it
```

| Setting | Why |
| --- | --- |
| Versioning on | An overwritten or deleted record can be recovered |
| Old versions deleted after 90 days | So they don't pile up |
| Encrypted (AES-256) | Records name every resource |
| All public access blocked | Nothing in it is ever public |
| Unencrypted (plain HTTP) requests refused | By a bucket policy |
| Protected from deletion | `terraform destroy` refuses to remove it, so `make aws-down` never can |

The bucket's name includes the AWS account number, because bucket names must be unique across all of AWS. The account number stays out of this public repository: `make aws-init` looks it up from the signed-in session and passes it to Terraform.

The bootstrap stack's own record stays on the Mac that ran it (git ignores it). It holds a single bucket, which `terraform import` could bring back if that file were lost.

## 5. Creating and deleting the platform

**In short:** one command builds everything in about 11 minutes, and another deletes it in about 5.

```sh
make aws-plan    # show what would change, without changing anything
make aws-up      # create or update it; shows the plan and asks "yes" first
kubectl --context eks-ai-sre get nodes
make aws-down    # delete everything except the state bucket; asks first
```

What `make aws-up` does:

```mermaid
sequenceDiagram
    actor You
    participant Make
    participant TF as Terraform
    participant AWS
    You->>Make: make aws-up
    Make->>AWS: who is signed in? (to find the state bucket)
    Make->>Make: look up this Mac's internet address
    Make->>TF: plan, allowing the cluster's API only from that address
    TF-->>You: 30 to add. Apply? Type yes
    You->>TF: yes
    TF->>AWS: network and NAT gateway (about 2 min)
    TF->>AWS: cluster control plane (about 8½ min)
    TF->>AWS: add-ons, then 2 nodes (about 2 min), then DNS
    Make->>Make: add kubectl context "eks-ai-sre"
    Note over Make: your current kubectl context stays as it was,<br/>so local commands still go to the local cluster
```

Running `make aws-up` again changes only what differs, such as the allowed address after your internet address changes.

The nodes in the real run on 16 December 2026, as the check script listed them:

```text
NAME                                              READY   ARCH    VERSION               OS                              INTERNAL-IP    EXTERNAL-IP   ZONE
ip-10-20-41-171.ap-southeast-2.compute.internal   True    arm64   v1.37.3-eks-ea69a9e   Amazon Linux 2023.12.20261209   10.20.41.171   <none>        ap-southeast-2a
ip-10-20-65-249.ap-southeast-2.compute.internal   True    arm64   v1.37.3-eks-ea69a9e   Amazon Linux 2023.12.20261209   10.20.65.249   <none>        ap-southeast-2b
```

Both nodes are ready, one in each zone, with private addresses only (`EXTERNAL-IP <none>`).

## 6. What gets built

The Terraform is in `deploy/aws/platform`: `network.tf` and `cluster.tf`, about 290 lines with comments. Every resource is written out rather than hidden in a shared module, so this section can say exactly what exists.

```mermaid
flowchart TB
    you["Your Mac<br/>(the only internet address<br/>allowed to reach the API)"]
    subgraph vpc["VPC 10.20.0.0/16, Sydney"]
        subgraph za["Zone 2a"]
            pubA["Public subnet 10.20.0.0/24<br/>NAT gateway"]
            privA["Private subnet 10.20.32.0/19<br/>node 1"]
        end
        subgraph zb["Zone 2b"]
            pubB["Public subnet 10.20.1.0/24<br/>(empty)"]
            privB["Private subnet 10.20.64.0/19<br/>node 2"]
        end
    end
    cp["EKS control plane<br/>Kubernetes 1.37, run by AWS"]
    internet((Internet))
    you -->|"kubectl, signed in"| cp
    cp --- privA
    cp --- privB
    privA -->|out only| pubA
    privB -->|out only| pubA
    pubA --> internet
```

### The network

The cluster gets its own private network across two zones. Each zone has a small public subnet and a large private one.

- **Private subnets hold everything that runs.** The nodes, and from step 3 the database, have no public addresses. Every pod takes an address from these subnets, which is why they are large: 8,187 usable addresses each.
- **Public subnets hold only the NAT gateway.** It lets the nodes reach out, to pull images or call AWS, while nothing outside can reach in.
- **One NAT gateway, not two.** A second one, in the other zone, would keep the nodes online if zone 2a failed, for about $43 more a month. For this project that isn't worth it.
- **The default security group is emptied.** Every VPC comes with one that lets its members reach each other. Nothing should use it, so its rules are removed.

### The cluster

- **Kubernetes 1.37**, the newest version on EKS, with standard support until December 2027.
- **No surprise bill for old versions.** When a version's standard support ends, EKS normally moves the cluster to *extended* support, at $0.60 an hour instead of $0.10. The cluster is set to be upgraded instead.
- **Encrypted.** EKS encrypts all Kubernetes data, secrets included, with a key AWS manages. That's the default for every new cluster and costs nothing.

### The nodes

| Setting | Value | Why |
| --- | --- | --- |
| Type | 2 × t4g.large: 2 vCPUs and 8 GiB each | ARM (AWS Graviton), like the Mac the images are built on; cheaper than the x86 equivalent |
| Operating system | Amazon Linux 2023, chosen by EKS | Kept up to date by AWS |
| Placement | One in each private subnet | No public address |
| Disk | 20 GB gp3, encrypted | |
| Rights | Join the cluster, give pods addresses, pull images | Nothing else |

### Who can reach the cluster

Two locks, both needed:

1. **The network lock.** The cluster's API answers internet requests only from the address of the Mac that ran `make aws-up`. Requests from anywhere else never reach it.
2. **The identity lock.** Every request must be signed by an AWS identity that has an *access entry* on the cluster. The only person with one is whoever applied the stack. The other two entries belong to AWS itself: one lets the nodes join, the other is EKS's own.

### Pods can't borrow the node's identity

Every AWS server has a *metadata service*, a private address (`169.254.169.254`) where it can ask for the AWS credentials of its role. On a Kubernetes node that is a risk: any pod running there could ask too, and act with the node's rights.

The nodes are set up so that only the node itself gets an answer:

- **A session token is required first** (IMDSv2). Requests without one get "401 Unauthorized".
- **The token's answer travels only one network hop.** A pod sits one hop further away than the node, so the token never reaches it.

```mermaid
flowchart LR
    subgraph node["Node"]
        imds["Metadata service<br/>169.254.169.254"]
        sys["System add-ons<br/>(node's own network)"]
        pod["Ordinary pod<br/>(its own network, 1 hop further)"]
    end
    sys -->|ask for a token| imds
    imds -->|"token ✓"| sys
    pod -->|ask for a token| imds
    imds -.->|"answer dropped after 1 hop ✗"| pod
```

This matters for the agent. It reads logs that anyone can write, so it should only have the AWS rights it gets on purpose, in step 4, and never the node's. The fixer gets no AWS rights at all.

The check, from the real run:

```text
-- ordinary-pod (on ip-10-20-41-171)
metadata session token: refused or no answer
metadata without a token: HTTP 401
internet through the NAT gateway: HTTP 200
cluster DNS: works
-- node-network-pod (on ip-10-20-65-249)
metadata session token: GOT ONE
```

The second pod runs on the node's own network, as the system add-ons do.

### Add-ons

EKS installs these and upgrades them with the cluster:

| Add-on | What it does | Version in the test |
| --- | --- | --- |
| VPC CNI | Gives each pod an address in the private subnets | v1.23.3 |
| kube-proxy | Routes traffic sent to a Kubernetes service to its pods | v1.37.0 |
| CoreDNS | Lets pods find services by name | v1.14.7 |
| Pod Identity agent | Gives pods their own AWS identity, used from step 4 | v1.4.1 |

### Tags

Everything Terraform creates is tagged `Project=ai-sre`, `ManagedBy=terraform` and `Repository=AI-SRE`, so the project's resources and costs can be found. Servers and disks started by the node group don't inherit Terraform's tags, so the node settings tag them directly.

A few pieces that AWS services create for themselves aren't tagged: the cluster's security group and some network interfaces. All of them sit inside the VPC and are deleted with it.

## 7. The checks

Run on 16 December 2026, after `make aws-up`. The script reads AWS and the cluster, and starts two short-lived test pods.

| Check | Result |
| --- | --- |
| Cluster | Active, Kubernetes 1.37, upgrade policy "standard" |
| API reachable from the internet | Only from this Mac's address (`/32`), and privately inside the VPC |
| Access entries | The IAM user who applied it, plus AWS's node role and EKS's own role |
| Nodes | 2 ready, arm64, one in each zone |
| Public addresses on nodes | None |
| Disks | 20 GB gp3, encrypted, tagged |
| Metadata service | Token required, answers 1 hop: an ordinary pod got no token; a pod on the node's network got one |
| Way out | Pods reached the internet through the NAT gateway |
| DNS in the cluster | Works |
| Add-ons | All 4 active; no system pod failing |
| Local cluster | Untouched: kubectl still pointed at `kind-ai-sre`, and the local agent kept running |

After `make aws-down`, a second check found no cluster, VPC, NAT gateway, public address, server, disk, network interface, launch template, Auto Scaling group or `ai-sre-*` role left, and Terraform's record was empty.

## 8. What it costs

Hourly prices in Sydney, from AWS's Price List API on 16 December 2026:

| Part | Price | Per hour |
| --- | --- | --- |
| EKS control plane | $0.10 per hour | $0.100 |
| 2 nodes, t4g.large | $0.0848 per hour each | $0.170 |
| NAT gateway | $0.059 per hour, plus $0.059 per GB through it | $0.059 + data |
| Public address for the NAT gateway | $0.005 per hour | $0.005 |
| Node disks, 2 × 20 GB gp3 | $0.096 per GB-month | $0.005 |
| **Total** | | **about $0.34** |

| If it runs for | Cost |
| --- | --- |
| A 2-hour session | about $0.70 |
| A day | about $8 |
| A month, never deleted | about $250 |

That last line is why the platform is deleted after each session. The database and queue in later steps add a little more.

A NAT gateway is billed for each hour it is started, even part of one, so even a short test pays for a full hour of it. Step 2's two test runs together should cost about 25 to 35 cents, paid from the account's credits.

## 9. When things go wrong

These all happened while building steps 1 and 2.

| What you see | Why | What to do |
| --- | --- | --- |
| Nodes fail to start: "The specified instance type is not eligible for Free Tier" | The account is on AWS's Free plan, which allows only small servers | Upgrade to the Paid plan in Billing, or with `aws freetier upgrade-account-plan --account-plan-type PAID --region us-east-1`. Credits carry over. Then `make aws-up` again |
| Every Bedrock model says "ValidationException: Operation not allowed", even for an admin | AWS hasn't yet enabled Bedrock for a new account. `aws bedrock get-foundation-model-availability` shows `NOT_AUTHORIZED` | Open an Account and billing support case asking AWS to enable Bedrock model access |
| `aws login` signs in to the wrong account | The browser was still signed in to another AWS account and reused it | Sign out of it in the browser, sign in to the right one, run `aws login` again |
| `make aws-up` says "Sign in first" | The 12-hour session ended | `aws login --profile ai-sre` |
| `kubectl --context eks-ai-sre` times out | Your internet address changed, so the API no longer accepts it | `make aws-up` again; it only updates the allowed address |
| An account can't start more than 4 nodes of this size | New accounts may run 8 vCPUs of on-demand servers | Keep `node_count` at 3 or less, or ask AWS for more in Service Quotas |

The local agent's Bedrock key, and how its rights are narrowed to two models, are covered in [local setup](local-setup.md#connect-to-amazon-bedrock).
