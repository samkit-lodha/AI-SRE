# Running on AWS

> **Status:** Phase 3, steps 1 to 5 of 10 (17 December 2026). The network, the Kubernetes cluster, the database and the queue can be created with one command and deleted with another. The app's images are in a registry on AWS. The agent and the fixer each have their own AWS identity, and sign in to the database without a password. New work reaches the agent through an SQS queue. All of it has been tested. The agent itself still runs on the Mac. It moves to AWS in step 6.
>
> **Bedrock is still blocked** on the new AWS account, for every model and region checked, and AWS support declined to enable it on 16 December (section 12). The local agent keeps using the old account's key. A way for the agent on EKS to reach a model is needed before step 8.

Phases 0 to 2 ran everything on one Mac, apart from the AI model calls. Phase 3 moves the same system to Amazon Web Services (AWS), so that it runs the way it would in a real company. Two rules shape how:

- **Everything is written as code.** Nothing is set up by clicking around the AWS console, so the whole platform can be read, reviewed, rebuilt and deleted the same way every time.
- **It only exists while it's being used.** A cluster costs money every hour it runs, even when idle. So the platform is created at the start of a working session and deleted at the end. Only two cheap things stay: a small storage bucket and the image registry.

This page explains what has been built so far, how to use it, what it costs, and what went wrong along the way. Each section starts in plain language and then gives the details.

## Contents

1. [The big picture](#1-the-big-picture)
2. [Words you'll meet](#2-words-youll-meet)
3. [Signing in](#3-signing-in)
4. [Terraform's record: the state bucket](#4-terraforms-record-the-state-bucket)
5. [The image registry](#5-the-image-registry)
6. [Creating and deleting the platform](#6-creating-and-deleting-the-platform)
7. [What gets built](#7-what-gets-built)
8. [Who can do what: identities](#8-who-can-do-what-identities)
9. [The queue between alerts and the agent](#9-the-queue-between-alerts-and-the-agent)
10. [The checks](#10-the-checks)
11. [What it costs](#11-what-it-costs)
12. [When things go wrong](#12-when-things-go-wrong)

## 1. The big picture

```mermaid
flowchart LR
    mac["Your Mac<br/>Terraform, Docker,<br/>kubectl, AWS CLI"]

    subgraph aws["AWS account, Sydney (ap-southeast-2)"]
        direction TB
        subgraph kept["Always there, a few cents a month"]
            bucket[("State bucket<br/>Terraform's record")]
            ecr[("Image registry (ECR)<br/>shop and agent images")]
        end
        subgraph platform["The platform: created per session"]
            net["Network<br/>2 zones, private subnets"]
            eks["Kubernetes cluster (EKS)<br/>2 ARM nodes"]
            db[("PostgreSQL (RDS)<br/>with pgvector")]
            ids["AWS roles for<br/>the agent and the fixer"]
            sqs["Queue (SQS)<br/>new work for the agent"]
        end
        later["Coming in step 6:<br/>the agent on EKS"]
    end

    mac -->|"make aws-up / aws-down"| platform
    mac -->|"reads and writes the record"| bucket
    mac -->|"make aws-images"| ecr
    mac -->|kubectl| eks
    eks -->|pulls images| ecr
    eks -->|"5432, encrypted"| db
    eks -->|"HTTPS"| sqs
    later -.-> platform
```

Phase 3 is built in ten steps:

| Step | What | Status |
| --- | --- | --- |
| 1 | Access and guardrails: an AWS account, safe sign-in, budgets, Terraform's state bucket, a Bedrock key | Done 16 Dec, except testing the Bedrock key, which waits for AWS |
| 2 | Network and cluster, with `make aws-up` and `make aws-down` | Done 16 Dec |
| 3 | Data and images: a managed Postgres database, a registry for the app's images | Done 16 Dec |
| 4 | Identities: each program gets only the AWS rights it needs, with no stored keys | Done 17 Dec |
| 5 | SQS as the queue between alerts and the agent | Done 17 Dec |
| 6 | Deploy the platform: the app, monitoring, the agent and the fixer on EKS | Next |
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
| **Image and tag** | An image is a program packed with everything it needs to run in a container. A tag is its label, such as `1.0.0`. |
| **ECR** | Elastic Container Registry: AWS's store for images. The cluster downloads, or *pulls*, its images from it. |
| **RDS** | Relational Database Service: AWS runs a database server for you and handles the operating system, patches and disk. |
| **pgvector** | A PostgreSQL extension that stores lists of numbers, called *vectors*, and finds similar ones. The agent's incident memory uses it. |
| **Secrets Manager** | AWS's store for passwords and keys, encrypted and access-controlled. |
| **TLS** | The encryption HTTPS uses. Here it protects the connection between the agent and the database. |
| **Security group** | A firewall around a server: a list of who may connect to it, on which ports. |
| **VPC endpoint** | A private door from the VPC to an AWS service, so traffic to it doesn't go out through the NAT gateway. |
| **Service account** | A Kubernetes identity for a program. Each pod runs as one, such as `sre/investigator` for the agent. |
| **EKS Pod Identity** | Gives the pods of one service account the rights of one AWS role, with credentials that expire on their own. Nothing is stored in the pod. |
| **IAM token for the database** | A short-lived password, valid for 15 minutes, that a program makes from its own AWS identity. The database asks AWS whether that identity may sign in as that user. |
| **SQS** | Simple Queue Service: AWS's message queue. One program puts messages in, another takes them out, and neither has to be running at the same moment. |
| **Visibility timeout** | When a program receives a message, SQS hides it from everyone else for a while, 30 seconds here. If the program doesn't delete it by then, it shows up again for someone else. |
| **Dead-letter queue** | A second queue where SQS moves a message that was received too many times without being deleted, so a message that keeps failing stops going round and can be looked at. |
| **Outbox** | A way to save work and announce it without losing either: the work is saved in the database first, and a separate *relay* sends the announcement afterwards, then marks it as sent. |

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
- **The Paid plan.** New AWS accounts start on a Free plan that only allows small servers, and it refused our nodes (section 10). The account was upgraded to the Paid plan; its $120 of sign-up credits carried over.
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

The bucket holds two records, one for each stack that uses it: `platform/terraform.tfstate` for the network, cluster and database, and `registry/terraform.tfstate` for the image registry (next section). Each has its own lock, so the two can be changed independently.

## 5. The image registry

**In short:** the cluster on AWS can't use the images on the Mac, so they are uploaded to a registry in the same account. The registry is created once and stays, because storing the images costs only 2 to 3 cents a month. Each image's tag says exactly which code is inside, and can never be pointed at a different image.

```mermaid
flowchart LR
    subgraph mac["Your Mac"]
        code["Committed code<br/>apps/shop, sre_agent"]
        build["docker build<br/>for ARM (linux/arm64)"]
    end
    subgraph aws["AWS, Sydney"]
        subgraph ecr["ECR registry"]
            shop[("ai-sre/shop<br/>1.0.0, 1.1.0")]
            agent[("ai-sre/sre-agent<br/>a5faebba0e0a")]
            scan["Vulnerability scan<br/>on every upload"]
        end
        s3[("S3, where ECR<br/>keeps the layers")]
        subgraph vpc["VPC"]
            nodes["EKS nodes<br/>(private subnets)"]
            ep["S3 endpoint<br/>(free)"]
        end
    end
    code --> build
    build -->|"make aws-images"| shop
    build -->|"make aws-images"| agent
    shop --- scan
    agent --- scan
    nodes -->|"asks which layers"| ecr
    nodes -->|"then downloads them"| ep
    ep --> s3
```

Creating the registry, once per account, then uploading:

```sh
make aws-registry   # 2 repositories and their clean-up rules; shows the plan and asks first
make aws-images     # build the images and upload the ones that aren't there yet
```

The registry has its own Terraform stack, `deploy/aws/registry`, so `make aws-down` never touches it.

### What's in it

| Repository | Tag | What it is | Size, compressed |
| --- | --- | --- | --- |
| `ai-sre/shop` | `1.0.0` | The shop, working release | 53 MB |
| `ai-sre/shop` | `1.1.0` | The shop, faulty release used in the tests | 53 MB |
| `ai-sre/sre-agent` | `a5faebba0e0a` | The agent and the fixer, which share one image | 124 MB |

The load generator runs from the shop's image, as it does locally.

### Tags that always mean the same thing

A tag is only useful if it tells you what's inside. Two rules make sure it does:

- **The registry refuses to move a tag.** Once `1.0.0` is uploaded, no other image can take that name. The check tried, and AWS answered:

  ```text
  ImageTagAlreadyExistsException: The image tag '1.0.0' already exists in the 'ai-sre/shop'
  repository and cannot be overwritten because the tag is immutable.
  ```

- **Tags come from the code.** The shop's tags are its release numbers. The agent's tag is the git commit it was built from, so `a5faebba0e0a` leads straight to the code. `make aws-images` refuses to run while the image's files have changes that aren't committed, because the tag would then describe code that doesn't exist anywhere.

So a change to the shop needs a new release number, and a change to the agent needs a new commit. `make aws-images` skips tags that are already uploaded, so running it twice uploads nothing new.

### One image per tag, built for ARM

The nodes are ARM servers, like the Mac, and the images are built for ARM (`linux/arm64`).

By default, Docker now attaches extra records to every image it builds, describing how it was built. The tag then points to a list of several items instead of a single image. The registry's clean-up rule, below, deletes untagged items, and could delete part of such a list. So the images are built without these records: each tag is one plain image, which the check confirmed.

`make aws-images` also builds on the newest base image, and passes the day's date to the step that installs Debian's security updates (next section). Docker reuses a cached step only if nothing about it changed, so the updates are fetched again on any new day, while the Python libraries still come from the cache.

### Clean-up rules

Each repository keeps itself tidy:

1. Images without a tag are deleted a day after they were uploaded.
2. Only the 10 newest images are kept.

### Vulnerability scanning

The registry checks every image for known vulnerabilities when it is uploaded. This is ECR's basic scanning, which is free and looks at the operating system's packages, not at Python libraries.

The first results, from 16 December 2026, were the same for all three images:

| Severity | Found |
| --- | --- |
| High | 17 |
| Medium | 11 |
| Low | 3 |
| Not rated | 6 |

They are all in the Debian packages of the base image both Dockerfiles start from, `python:3.12-slim`, and none is in our code. The 17 high ones are in glibc (2), OpenSSL (9), Perl (1), shadow (1) and util-linux (4).

Debian has already released fixes for glibc, OpenSSL and shadow, but the official `python:3.12-slim` image hadn't been rebuilt since 24 November 2026 to include them. The Perl and util-linux findings had no fix yet.

**The fix: install Debian's security updates when building.** Both Dockerfiles now have this step, after the Python libraries and before our code:

```dockerfile
ARG DEBIAN_UPDATES
RUN echo "Debian security updates as of ${DEBIAN_UPDATES:-the first build}" \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
```

`apt-get upgrade` brings in every fix Debian has published, whether or not the official image has caught up. The last line deletes the package lists afterwards, so they don't add to the image's size.

The first line is there for Docker's cache. `make aws-images` passes the date as `DEBIAN_UPDATES`, so on a new day the step's input changes and it runs again. It comes after the Python libraries, so running it again doesn't download them again.

```mermaid
flowchart LR
    base["python:3.12-slim<br/>built 24 Nov<br/>17 high findings"]
    deps["Python libraries<br/>(cached)"]
    upd["apt-get upgrade<br/>Debian's fixes up to<br/>the day of the build"]
    code["Our code"]
    img["Image<br/>glibc, OpenSSL, shadow fixed"]
    base --> deps --> upd --> code --> img
```

Tested on the Mac on 16 December 2026, building both images the way `make aws-images` does:

| Package | In `python:3.12-slim` | After the update step |
| --- | --- | --- |
| glibc (`libc6`) | 2.41-12+deb13u5 | 2.41-12+deb13u6 |
| OpenSSL | 3.5.9 | 3.5.10 |
| shadow (`passwd`, `login.defs`) | 4.17.4 | 4.17.5 |
| Perl | 5.40.1-6+deb13u1 | unchanged: no fix yet |
| util-linux | 2.41.5 | unchanged: no fix yet |

- **Both apps still work.** The shop answered `/healthz`, `/metrics` and a real quote (2 mugs, $24.00). The agent loaded all its modules, reported OpenSSL 3.5.10, and built its web app.
- **The step adds 41.7 MB to each image before compression,** because Docker stores the upgraded files again in a new layer.
- **A second build on the same day took 1 second,** all from the cache.

That should clear up to 12 of the 17 high findings: glibc's 2, OpenSSL's 9 and shadow's 1. The registry's scan will show the real count when the new images are uploaded.

The images already in the registry were built before this change. The agent gets a patched image with its next commit, because its tag is the commit. The shop's `1.0.0` and `1.1.0` can't be overwritten; before step 6 they need to be deleted from the registry and uploaded again.

### Signing in to the registry

Docker needs a password to upload. `make aws-images` asks AWS for one that lasts 12 hours, signs Docker in, and signs it out again when it finishes. Docker warns that it keeps that password unencrypted in `~/.docker/config.json` while signed in. The check confirmed that nothing is left there afterwards.

## 6. Creating and deleting the platform

**In short:** one command builds everything in about 11 minutes, and another deletes it in about 5.

```sh
make aws-plan    # show what would change, without changing anything
make aws-up      # create or update it; shows the plan and asks "yes" first
kubectl --context eks-ai-sre get nodes
make aws-down    # delete everything except the state bucket and the registry; asks first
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
    TF-->>You: 48 to add. Apply? Type yes
    You->>TF: yes
    TF->>AWS: network, NAT gateway and S3 endpoint (about 2 min)
    par at the same time
        TF->>AWS: cluster control plane (about 8½ min)
    and
        TF->>AWS: database (about 5½ min)
    end
    TF->>AWS: add-ons, then 2 nodes (about 2 min), then DNS
    TF->>AWS: let the cluster reach the database
    TF->>AWS: roles for the agent and the fixer, linked to their service accounts
    TF->>AWS: the queue and its dead-letter queue (seconds)
    Make->>Make: add kubectl context "eks-ai-sre"
    Note over Make: your current kubectl context stays as it was,<br/>so local commands still go to the local cluster
```

Running `make aws-up` again changes only what differs, such as the allowed address after your internet address changes.

The database and the queues are created alongside the cluster, so they add no time. Deleting takes about 5 minutes, of which the database takes 2.

The nodes in step 2's run on 16 December 2026, as the check script listed them:

```text
NAME                                              READY   ARCH    VERSION               OS                              INTERNAL-IP    EXTERNAL-IP   ZONE
ip-10-20-41-171.ap-southeast-2.compute.internal   True    arm64   v1.37.3-eks-ea69a9e   Amazon Linux 2023.12.20261209   10.20.41.171   <none>        ap-southeast-2a
ip-10-20-65-249.ap-southeast-2.compute.internal   True    arm64   v1.37.3-eks-ea69a9e   Amazon Linux 2023.12.20261209   10.20.65.249   <none>        ap-southeast-2b
```

Both nodes are ready, one in each zone, with private addresses only (`EXTERNAL-IP <none>`).

## 7. What gets built

The Terraform is in `deploy/aws/platform`: `network.tf`, `cluster.tf`, `database.tf`, `identities.tf` and `queue.tf`, about 550 lines with comments. The identities are explained in section 8 and the queue in section 9. Every resource is written out rather than hidden in a shared module, so this section can say exactly what exists.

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
            privB["Private subnet 10.20.64.0/19<br/>node 2, database"]
        end
        s3ep["S3 endpoint"]
    end
    cp["EKS control plane<br/>Kubernetes 1.37, run by AWS"]
    internet((Internet))
    s3[("S3: image layers")]
    you -->|"kubectl, signed in"| cp
    cp --- privA
    cp --- privB
    privA -->|out only| pubA
    privB -->|out only| pubA
    pubA --> internet
    privA --> s3ep
    privB --> s3ep
    s3ep --> s3
```

The database sits in one of the two private subnets; RDS picks which. In the test it was zone 2b.

### The network

The cluster gets its own private network across two zones. Each zone has a small public subnet and a large private one.

- **Private subnets hold everything that runs.** The nodes, and from step 3 the database, have no public addresses. Every pod takes an address from these subnets, which is why they are large: 8,187 usable addresses each.
- **Public subnets hold only the NAT gateway.** It lets the nodes reach out, to pull images or call AWS, while nothing outside can reach in.
- **One NAT gateway, not two.** A second one, in the other zone, would keep the nodes online if zone 2a failed, for about $43 more a month. For this project that isn't worth it.
- **Images skip the NAT gateway.** ECR keeps image layers in S3, and the NAT gateway charges $0.059 for every GB through it. A *gateway endpoint* for S3 is free and gives the private subnets their own route to S3, so image downloads take that route instead. The agent's image alone is 124 MB.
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

### The database

**In short:** the agent keeps incidents, approvals, paused investigations and its incident memory in PostgreSQL. On AWS, that database is run by RDS. Only the cluster can reach it, every connection is encrypted, and no one ever types or stores its password: RDS creates it, keeps it in Secrets Manager and changes it every week.

```mermaid
flowchart LR
    mac["Your Mac"]
    subgraph vpc["VPC"]
        subgraph cluster["EKS cluster"]
            pod["Agent or fixer pod"]
        end
        subgraph sg["Database firewall: port 5432,<br/>only from the cluster's security group"]
            rds[("PostgreSQL 17.9<br/>pgvector 0.8.1<br/>encrypted disk")]
        end
    end
    sm["Secrets Manager<br/>admin password,<br/>changed every 7 days"]
    pod -->|"TLS 1.3, certificate checked"| rds
    mac -.->|"no route, no public address ✗"| rds
    rds -.->|"RDS creates and rotates"| sm
```

| Setting | Value | Why |
| --- | --- | --- |
| Engine | PostgreSQL 17, at 17.9; RDS applies minor updates itself | The same major version as the local database |
| Size | db.t4g.micro: ARM, 2 vCPUs, 1 GiB | The smallest; the agent opens only a few connections |
| Disk | 20 GB gp3, encrypted | The smallest gp3 disk RDS allows |
| Where | A private subnet, no public address, one zone | Only the cluster needs it |
| Firewall | Port 5432, only from the cluster's security group, which the nodes and pods use | |
| Encryption in transit | Required: RDS refuses connections without TLS (`rds.force_ssl` is 1) | |
| Administrator | `sre_admin`, password created by RDS in Secrets Manager, rotated every 7 days | The password never appears in Terraform, its record or this repository |
| IAM sign-in | On | The agent and the fixer sign in with tokens from their AWS identities, never a password (section 8) |
| Backups | None, and no final snapshot | The database is deleted with the platform anyway |
| Deletion protection | Off | So `make aws-down` can delete it |

**Nothing is kept between sessions.** The database is created and deleted with the cluster, so each session starts with an empty one. The agent's migrations build the tables on its first start: 8 of our own, then LangGraph's. This also means incident memory and history don't carry over between sessions on AWS. The history of Phases 1 and 2 stays in the local database.

**pgvector comes with RDS.** RDS includes the extension, and the agent's migration `008_memories.sql` turns it on, as it does locally. RDS has 0.8.1 where the local database has 0.8.7; the agent's queries work on both.

**Checking the database's certificate.** Encryption alone doesn't prove the agent is talking to the real database. To prove that, the client checks the server's certificate against Amazon's RDS certificate authority (`sslmode=verify-full`). That authority isn't in the usual list a container trusts, so its certificate bundle has to be given to the agent. The check below downloaded it from AWS and mounted it into the test pod; step 6 will do the same for the agent and the fixer.

### Tags

Everything Terraform creates is tagged `Project=ai-sre`, `ManagedBy=terraform` and `Repository=AI-SRE`, so the project's resources and costs can be found. Servers and disks started by the node group don't inherit Terraform's tags, so the node settings tag them directly.

A few pieces that AWS services create for themselves aren't tagged: the cluster's security group and some network interfaces. All of them sit inside the VPC and are deleted with it.

## 8. Who can do what: identities

**In short:** every program on the cluster that needs AWS gets its own AWS identity, with only the rights it needs and no stored keys. The agent may call its two Bedrock models and sign in to the database as itself. The fixer may only sign in to the database as itself. Every other pod gets nothing. Neither signs in to the database with a password: each makes a 15-minute token from its AWS identity instead.

| | The agent | The fixer | Any other pod |
| --- | --- | --- | --- |
| Kubernetes service account | `sre/investigator` | `sre/fixer` | anything else |
| AWS role | `ai-sre-agent` | `ai-sre-fixer` | none |
| Bedrock: gpt-oss-120b and Titan embeddings | allowed | denied | no credentials |
| Bedrock: any other model | denied | denied | no credentials |
| Database, as `sre_agent` | allowed | refused | no credentials |
| Database, as `sre_fixer` | refused | allowed | no credentials |
| Anything else on AWS (S3, Secrets Manager, ...) | denied | denied | no credentials |

Every cell was checked from a real pod (section 10).

The Terraform is in `deploy/aws/platform/identities.tf`, and the database users in `deploy/aws/database-users.sql`.

### How a pod gets its identity

```mermaid
sequenceDiagram
    participant Pod as Agent pod<br/>(service account sre/investigator)
    participant Agent as Pod Identity agent<br/>(on the node)
    participant EKS as EKS
    participant STS as AWS STS
    participant Bedrock
    Note over Pod: when the pod starts, EKS adds two<br/>variables pointing at the node's agent
    Pod->>Agent: credentials, please (with the pod's own token)
    Agent->>EKS: this pod runs as sre/investigator
    EKS->>EKS: which role is linked to sre/investigator? ai-sre-agent
    EKS->>STS: take on ai-sre-agent, tagged with<br/>cluster ai-sre, namespace sre, service account investigator
    STS->>STS: the role's trust policy checks the tags
    STS-->>Pod: credentials that expire on their own
    Pod->>Bedrock: call gpt-oss-120b, signed with them
```

The link between a service account and a role is a *Pod Identity association*. There are two, both made by Terraform: `sre/investigator` to `ai-sre-agent`, and `sre/fixer` to `ai-sre-fixer`.

When a pod of a linked service account starts, EKS adds these variables to it: `AWS_CONTAINER_CREDENTIALS_FULL_URI`, `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE`, `AWS_REGION`, `AWS_DEFAULT_REGION` and `AWS_STS_REGIONAL_ENDPOINTS`. The AWS SDK finds them by itself, so the agent's code needed no change to use them. They hold no secret, only where to ask.

### Each role works only for its own service account

A link could be made by mistake, giving the agent's role to some other service account. So each role's *trust policy*, its rule about who may take it on, checks the tags EKS puts on every request:

```text
ai-sre-agent may be taken on by: pods.eks.amazonaws.com, only when
   aws:RequestTag/eks-cluster-name           = ai-sre
   aws:RequestTag/kubernetes-namespace       = sre
   aws:RequestTag/kubernetes-service-account = investigator
```

The check tried exactly that mistake. It linked the agent's role to a service account called `intruder`, and EKS accepted the link. About 20 seconds later, a pod running as `intruder` got the variables, but AWS refused to hand over the credentials:

```text
(AccessDeniedException): Unauthorized Exception! EKS does not have permissions to assume the associated role.
```

### Signing in to the database without a password

```mermaid
sequenceDiagram
    participant Code as Agent code<br/>(sre_agent/db.py)
    participant SDK as AWS SDK in the pod
    participant DB as RDS PostgreSQL
    participant IAM as AWS IAM
    Code->>SDK: a token for sre_agent at this database
    SDK-->>Code: token, signed with the pod's credentials<br/>(made locally in 1 ms, valid 15 minutes)
    Code->>DB: connect as sre_agent, TLS with the certificate checked,<br/>the token as the password
    DB->>IAM: may this identity sign in as sre_agent?
    IAM-->>DB: yes: ai-sre-agent has rds-db:connect for sre_agent
    DB-->>Code: connected
```

- **The database users** `sre_agent` and `sre_fixer` have no password at all. Membership in RDS's `rds_iam` role means they can only sign in with a token. `deploy/aws/database-users.sql` creates them, and also stops anyone else from connecting, except the administrator. It is safe to run again.
- **Each role may sign in as one user only.** The permission names the database by its resource ID and the user by name. The agent's token for `sre_fixer` was refused: `PAM authentication failed for user "sre_fixer"`.
- **In the code,** `SRE_DATABASE_IAM_AUTH=true` turns it on. `SRE_DATABASE_URL` then names the user but no password. Every connection gets a fresh token, so none expires while in use. Locally nothing changes: the setting is off and the URL holds the local password.
- **The token only goes to the real database.** It works for 15 minutes, so the code refuses to send it unless the connection checks the server's certificate (`sslmode=verify-full` with the RDS certificate bundle). It also refuses a URL that still contains a password.
- **It's quick.** Five sign-ins in a row took 220 to 320 ms each.

**One thing for step 6:** the very first IAM sign-in after the database was created timed out at the code's 5-second limit. Every one after that took under a third of a second. When the agent starts on EKS in step 6, its first connection will be exactly such a first sign-in, so step 6 must allow for it.

**Not decided yet:** which tables each user may read and write. Today only the administrator owns anything. Step 6, which deploys the agent and runs its migrations, sets that out.

### What about Bedrock?

The agent's role allows its two models, but AWS hasn't enabled Bedrock on this account, so every call is refused before reaching a model. The check could still tell the two refusals apart:

| Call | Answer | Means |
| --- | --- | --- |
| gpt-oss-120b or Titan, as the agent | `ValidationException: Operation not allowed` | Our permissions allowed it; AWS's account-wide block stopped it |
| gpt-oss-20b, as the agent | `AccessDeniedException: ... is not authorized to perform: bedrock:InvokeModel` | Our permissions stopped it |
| Any model, as the fixer | `AccessDeniedException` | Our permissions stopped it |

When AWS enables Bedrock, the agent's two models should answer without any change here.

## 9. The queue between alerts and the agent

**In short:** on AWS, new work reaches the agent through an SQS queue. The database is still the record of what needs doing: a message on the queue only rings a doorbell, and the worker then takes the most urgent waiting investigation from the database. So a message that is lost, repeated or left over can't lose work or do it twice.

The code is in `sre_agent/outbox.py`, the Terraform in `deploy/aws/platform/queue.tf`, and the reasons in decision 29.

### Why a queue, and why not only a queue

Until now the worker asked the database for queued work every 2 seconds (decision 12). That works for one worker on one laptop. With several workers, every one of them would ask every 2 seconds, and nothing outside the database could tell how much work is waiting. SQS fixes both: workers wait on the queue and wake as soon as there is work, and in Phase 4 KEDA will add workers when the queue grows.

But SQS can't be the only record. When an alert comes in, the incident and its investigation are saved in one database transaction, so neither can exist without the other. Sending a message to SQS can't join that transaction. If the agent saved the incident and then crashed before sending, the work would be lost; if it sent first and then failed to save, the message would point at nothing.

So the agent uses a pattern called a *transactional outbox*: save the work in the database first, then send a message about it, and mark it as sent.

### How a new alert travels

```mermaid
sequenceDiagram
    participant AM as Alertmanager
    participant Intake as Alert intake<br/>(the agent's web service)
    participant DB as PostgreSQL
    participant Relay as Relay<br/>(a thread in the agent)
    participant SQS as SQS queue
    participant Worker as Worker<br/>(a thread in the agent)
    AM->>Intake: alert
    Intake->>DB: incident + queued investigation,<br/>one transaction
    loop every 2 seconds
        Relay->>DB: queued and not yet sent? (locked while sending)
        Relay->>SQS: one message per investigation
        Relay->>DB: mark them as sent
    end
    Worker->>SQS: anything for me? (waits up to 5 s)
    SQS-->>Worker: message: "investigation 12"
    Worker->>DB: take the most urgent queued investigation
    Worker->>SQS: delete the message
    Worker->>Worker: investigate (minutes)
```

A few things to notice:

- **The message is a doorbell, not the work.** It names an investigation, but the worker takes the most urgent one that is waiting, critical alerts first, as it always has. SQS doesn't keep messages in order, so taking "the one the message names" would let a minor alert go ahead of a critical one.
- **The message is deleted as soon as the work is taken,** not when the investigation ends. From that moment the database records the work as running. An investigation takes minutes, far longer than the 30 seconds SQS hides a received message for.
- **The relay runs on its own,** so new work reaches the queue while the worker is busy. In Phase 4 that is what lets KEDA see the queue grow and add workers.

### What can go wrong, and why it's harmless

| What happens | What the design does |
| --- | --- |
| SQS delivers a message twice (standard queues can) | The second copy finds nothing left to take and is deleted |
| The agent stops after saving an alert, before sending its message | The investigation is queued and not marked as sent, so the relay sends it when the agent starts again |
| SQS is unreachable when the relay sends | Nothing is marked as sent, and the relay tries again 2 seconds later |
| The worker stops after receiving a message, before deleting it | After 30 seconds the message is visible again, and the next worker takes it |
| The hourly limit on investigations is reached | The message is deleted, the work stays queued, and the worker's own check finds it later |
| A message is lost for any other reason | The worker checks the database itself once a minute |
| Something keeps failing just after a message is received | After 5 receives the message moves to the dead-letter queue, where it can be looked at |
| An investigation fails | It is queued once more, as before, and the retry gets its own message |

### Settings

| Setting | Value | Why |
| --- | --- | --- |
| Queue type | Standard | FIFO keeps arrival order, but the worker wants severity order, which the database gives |
| Visibility timeout | 30 s | The worker deletes a message within a second of receiving it |
| Kept for | 1 day | Older than that, the worker has long since found the work |
| Dead-letter queue | after 5 receives; kept 14 days | Longer than a day, because a message keeps its first arrival time when it moves |
| Encryption at rest | SQS's own key (SSE-SQS) | Free, and needs no extra permissions |
| Encryption in transit | required | The queue's policy refuses any request without TLS |
| Who may use it | the agent's role only: send, receive, delete | It can't read settings, purge, delete the queue or touch the dead letters |

**In the code:** `SRE_QUEUE_URL` turns it on; step 6 will set it from Terraform's `queue_url` output. Without it, as locally, nothing changes: the worker checks the database every 2 seconds.

**A decision on a proposed fix** may now take up to 5 seconds longer to be carried out, because the worker spends that long waiting on the queue between checks for decisions.

## 10. The checks

### Step 2: the network and the cluster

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

### Step 3: the registry, the images and the database

Run on 16 December 2026, after `make aws-registry`, `make aws-images` and `make aws-up`. The script reads AWS, then starts a test job on the cluster from the agent's image in the registry. The job gets the database's address and password through a Kubernetes Secret, made by piping the password from Secrets Manager straight into `kubectl`, so it never appears on screen or on disk. The job and its Secret are deleted afterwards.

```mermaid
sequenceDiagram
    participant Mac
    participant SM as Secrets Manager
    participant K as EKS cluster
    participant ECR
    participant DB as RDS database
    Mac->>SM: read the admin password
    SM-->>Mac: piped straight into a Kubernetes Secret
    Mac->>K: start a test job with the agent's image
    K->>ECR: pull ai-sre/sre-agent:a5faebba0e0a
    K->>DB: connect with TLS, check the certificate
    K->>DB: run the agent's migrations, twice
    K->>DB: query pgvector and the tables
    K->>DB: try to connect without TLS
    DB-->>K: refused
```

| Check | Result |
| --- | --- |
| Repositories | 2, tags can't be overwritten, scanned on upload, encrypted (AES-256) |
| Clean-up rules | Untagged images deleted after a day; the 10 newest kept |
| Images | 3, each one plain image (Docker manifest v2), not a list |
| Moving tag `1.0.0` to another image | Refused: `ImageTagAlreadyExistsException` |
| Docker's sign-in to the registry | Removed when `make aws-images` finished |
| Database | Available: PostgreSQL 17.9, db.t4g.micro, 20 GB gp3, encrypted, not publicly accessible, single zone (2b) |
| IAM sign-in | On |
| Backups, deletion protection | None, off |
| TLS required | `rds.force_ssl` = 1 |
| Password | In Secrets Manager, managed by RDS, rotated every 7 days, encrypted with Secrets Manager's AWS-managed key |
| Database firewall | One rule: TCP 5432 from the cluster's security group. Nothing else |
| The database's name | Resolves to a private address, 10.20.95.2 |
| Port 5432 from this Mac | No connection |
| S3 endpoint | In the private route table, next to the NAT gateway's route |

What the test job printed, unedited:

```text
machine: aarch64
migrations run: ['001_incidents.sql', '002_queue.sql', '003_triage.sql', '004_approvals.sql', '005_pauses.sql', '006_fixes.sql', '007_verifications.sql', '008_memories.sql']
migrations run the second time: []
server: 17.9
pgvector: 0.8.1
this connection's encryption: (True, 'TLSv1.3', 'TLS_AES_256_GCM_SHA384')
tables: ['alerts', 'approvals', 'checkpoint_blobs', 'checkpoint_migrations', 'checkpoint_writes', 'checkpoints', 'fixes', 'incidents', 'investigations', 'memories', 'pauses', 'schema_migrations', 'tool_calls', 'verifications']
vector distance [1,2,3] to [1,2,4]: 1.0
without encryption: refused: connection failed: connection to server at "10.20.95.2", port 5432 failed: FATAL:  no pg_hba.conf entry for host "10.20.85.85", user "sre_admin", database "sre", no encryption
```

What each line shows:

- `aarch64`: the ARM image runs on the ARM nodes.
- All 8 migrations ran, and running them again did nothing. That's what happens each time the agent starts.
- The connection used TLS 1.3. It also checked the database's certificate (`verify-full`), or it wouldn't have connected.
- pgvector works: the distance between the two test vectors is 1, as it should be.
- A connection without encryption was turned away by the database itself.

After `make aws-down`, the scan for leftovers also covered the new pieces. It found no database, subnet group, snapshot, secret (not even one waiting to be deleted), security group outside the default VPC or VPC endpoint, and the rest of step 2's list was empty again. The registry still held its 3 images, as intended.

### Step 4: identities

Run on 17 December 2026, after `make aws-up`. The script:

1. reads both roles from AWS;
2. creates the database users with the administrator's password, piped from Secrets Manager into a Kubernetes Secret, which it deletes as soon as the users exist;
3. runs a test pod as each service account.

Each pod uses the agent's image from the registry, with this step's two changed files (`db.py` and `settings.py`) mounted over it, because the image is only rebuilt from committed code. Each pod tries the same list of things.

**The roles, as AWS reports them:**

```text
-- ai-sre-agent
managed policies attached: 0
   database-sign-in: rds-db:connect on arn:aws:rds-db:ap-southeast-2:ACCOUNT:dbuser:db-ND3ZQGZUVNKHKOKBF6374LUTEM/sre_agent
   invoke-agent-models: bedrock:InvokeModel on arn:aws:bedrock:ap-southeast-2::foundation-model/openai.gpt-oss-120b-1:0
   invoke-agent-models: bedrock:InvokeModel on arn:aws:bedrock:ap-southeast-2::foundation-model/amazon.titan-embed-text-v2:0
-- ai-sre-fixer
managed policies attached: 0
   database-sign-in: rds-db:connect on arn:aws:rds-db:ap-southeast-2:ACCOUNT:dbuser:db-ND3ZQGZUVNKHKOKBF6374LUTEM/sre_fixer
```

**The database users:**

```text
database user sre_admin: can log in True, IAM sign-in False
database user sre_agent: can log in True, IAM sign-in True
database user sre_fixer: can log in True, IAM sign-in True
who may connect to the database: ['=T/sre_admin', 'sre_admin=CTc/sre_admin', 'sre_agent=c/sre_admin', 'sre_fixer=c/sre_admin']
ran the file a second time: fine
```

The last list is PostgreSQL's shorthand. `=T` means everyone may only create temporary tables, and no longer connect. `c` means *may connect*, which only the two users and the administrator have.

**The agent's pod** (long AWS messages shortened):

```text
AWS variables injected: ['AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE', 'AWS_CONTAINER_CREDENTIALS_FULL_URI', 'AWS_DEFAULT_REGION', 'AWS_REGION', 'AWS_STS_REGIONAL_ENDPOINTS']
Who am I: ALLOWED, assumed-role/ai-sre-agent/eks-ai-sre-as-agent-2-c09bb23e-...
Bedrock gpt-oss-120b (the agent's model): ValidationException: Operation not allowed
Bedrock Titan embeddings (the agent's model): ValidationException: Operation not allowed
Bedrock gpt-oss-20b (another model): AccessDeniedException: ... is not authorized to perform: bedrock:...
S3: list buckets: AccessDenied: ... is not authorized to perform: s3:ListA...
Secrets Manager: list secrets: AccessDeniedException: ... is not authorized to perform: secretsm...
Database as sre_agent: ALLOWED, signed in as sre_agent, TLS TLSv1.3
Database as sre_fixer: OperationalError: ... FATAL:  PAM authentication failed for user "sre_fixer"
```

**The fixer's pod:**

```text
Who am I: ALLOWED, assumed-role/ai-sre-fixer/eks-ai-sre-as-fixer-p-26a3b5b2-...
Bedrock gpt-oss-120b (the agent's model): AccessDeniedException: ...
Bedrock Titan embeddings (the agent's model): AccessDeniedException: ...
Bedrock gpt-oss-20b (another model): AccessDeniedException: ...
S3: list buckets: AccessDenied: ...
Secrets Manager: list secrets: AccessDeniedException: ...
Database as sre_agent: OperationalError: ... FATAL:  PAM authentication failed for user "sre_agent"
Database as sre_fixer: ALLOWED, signed in as sre_fixer, TLS TLSv1.3
```

**A pod with any other service account:**

```text
AWS variables injected: []
Who am I: NoCredentialsError: Unable to locate credentials
(the same for every other line)
```

**The wrong link** (the agent's role given to `sre/intruder`): EKS accepted it. Once it was active, after about 20 seconds, the pod got the variables but no credentials: `EKS does not have permissions to assume the associated role`. The link was then deleted.

**Two false starts**, both from the check script, not the platform:

- The first test pods couldn't import the agent's code: Python looks next to the script it runs (`/check`), not in `/app`. Setting `PYTHONPATH=/app` fixed it.
- The first wrong-link pod started before the new link was active, so it got no variables at all and tested nothing. The script now starts small probe pods until one gets the variables, then runs the test.

After `make aws-down`, nothing was left: no `ai-sre-*` role (the two new ones included) and none of the pieces from steps 2 and 3. The registry kept its images, and the local cluster was untouched.

### Step 5: the queue

Run on 17 December 2026, after `make aws-up`. The script:

1. reads both queues and the two roles from AWS;
2. asks AWS's IAM policy simulator whether the agent may use the queue with and without TLS;
3. runs the agent's new outbox code in a test job on the cluster, against the real queue and database;
4. runs a test job as the fixer and as any other pod;
5. sends, from the Mac, a message that is never deleted, to see it reach the dead-letter queue.

The test job runs as the agent's service account, so every call to SQS uses the agent's own role. It uses the agent's image from the registry with this step's changed files mounted over it, as in step 4. Two things are stood in for:

- **The model.** Bedrock is still blocked on the account, so a stand-in plays back "inconclusive" results, or errors when a failure is wanted.
- **The database user.** The job signs in as the administrator, because the agent's own user gets its table rights in step 6.

```mermaid
sequenceDiagram
    participant Job as Test job<br/>(as sre/investigator)
    participant DB as RDS PostgreSQL
    participant SQS as SQS queue
    Job->>DB: 3 alerts: warning, critical, the warning again
    Job->>SQS: relay: 2 messages
    Job->>SQS: a copy of one, as SQS sometimes delivers
    loop until the queue is empty
        Job->>SQS: receive
        Job->>DB: take the most urgent queued work
        Job->>SQS: delete the message
    end
    Job->>SQS: receive, then "crash" without deleting
    Note over SQS: 30 seconds later the message is back
    Job->>DB: an investigation that fails twice
    Job->>DB: the hourly limit reached
    Job->>SQS: try what the role shouldn't do
```

**The queues, as AWS reports them:**

```text
-- ai-sre-investigations
   encrypted at rest by SQS: true
   visibility timeout: 30 s;  kept for: 24 h
   after 5 receives, messages move to: ai-sre-investigations-dead
   queue policy: Deny sqs:* to anyone when {'Bool': {'aws:SecureTransport': 'false'}}
-- ai-sre-investigations-dead
   encrypted at rest by SQS: true
   visibility timeout: 30 s;  kept for: 336 h
   takes dead letters byQueue from: ['ai-sre-investigations']
   queue policy: Deny sqs:* to anyone when {'Bool': {'aws:SecureTransport': 'false'}}
```

**The agent's role** gained one policy, `investigations-queue`: `sqs:SendMessage`, `sqs:ReceiveMessage` and `sqs:DeleteMessage` on `ai-sre-investigations`. The fixer's role is unchanged.

**Only over TLS.** Sending a real request without TLS would put the request's signature on the open internet, so the check asked AWS's policy simulator instead, with the queue's own policy:

```text
TLS true:  sqs:SendMessage allowed       sqs:ReceiveMessage allowed       sqs:DeleteMessage allowed
TLS false: sqs:SendMessage explicitDeny  sqs:ReceiveMessage explicitDeny  sqs:DeleteMessage explicitDeny
```

**The test job's output,** unedited:

```text
migrations that ran: ['001_incidents.sql', '002_queue.sql', '003_triage.sql', '004_approvals.sql', '005_pauses.sql', '006_fixes.sql', '007_verifications.sql', '008_memories.sql', '009_outbox.sql']

-- 1. Three alerts: a warning, a critical one, then the warning again
PASS  incidents opened: [True, True, False] (the repeat joined the first)

-- 2. The relay
PASS  sent 2, then 0: one message for each queued investigation
PASS  both are marked as sent in the database

-- 3. SQS can deliver a message twice; send a copy of the warning's message
PASS  copy sent

-- 4. The worker takes whatever arrives
      message for investigation 1: took the most urgent queued work
      message for investigation 1: took the most urgent queued work
      message for investigation 2: nothing left to take, deleted
PASS  3 messages, 2 of them took work: [True, True, False]
PASS  critical first: investigated ['HighErrorRate', 'HighLatency']

-- 5. A worker that stops after receiving a message, before deleting it
PASS  received and not deleted
PASS  the same message came back 30 s later
PASS  and the next worker handled it

-- 6. A failed investigation is tried once more, with a new message
      attempt 1: relay sent 1, message for investigation 4
      attempt 2: relay sent 1, message for investigation 5
PASS  then given up: nothing more to send or receive

-- 7. The hourly limit is reached
PASS  the message is deleted and the work stays queued, for the worker's next check

-- 8. What the database holds
       id  alert          severity  status        sent  by
        1  HighLatency    warning   inconclusive  True  alert
        2  HighErrorRate  critical  inconclusive  True  alert
        3  HighErrorRate  critical  inconclusive  True  alert
        4  HighLatency    unknown   failed        True  alert
        5  HighLatency    unknown   failed        True  alert
        6  HighErrorRate  unknown   queued        True  alert

-- 9. What else the agent's role may do with SQS: nothing
PASS  may not read the queue's settings (AccessDenied)
PASS  may not change the queue (AccessDenied)
PASS  may not purge the queue (AccessDenied)
PASS  may not delete the queue (AccessDenied)
PASS  may not list queues (AccessDenied)
PASS  may not receive dead letters (AccessDenied)
PASS  may not send to the dead-letter queue (AccessDenied)

ALL PASSED
```

What it shows:

- **Section 4 is the doorbell design at work.** SQS delivered both messages naming investigation 1, the warning, before the one naming investigation 2, the critical alert. The first message still brought the critical alert, because the worker takes the most urgent work, not the work the message names. The second brought the warning. The third found nothing left, did nothing, and was deleted.
- **Section 5:** a message that was received but not deleted came back after exactly the 30-second visibility timeout.
- **Section 6:** each attempt at a failing investigation got its own message, and after the second failure there was nothing more to send.
- **Section 8:** every queued investigation was marked as sent. Investigation 6 is still queued, held back by the hourly limit, and its message is gone. On a running agent, the worker's once-a-minute check would pick it up when the limit allows.

**The fixer's pod** was refused both sending and receiving (`AccessDenied`). **A pod with any other service account** had no AWS credentials at all.

**Afterwards both queues were empty:** 0 messages waiting, 0 in flight, 0 delayed.

**The dead-letter queue.** A message sent from the Mac was received 5 times without being deleted. On the next try the queue had nothing, and the message was in the dead-letter queue, with a receive count of 6: the 5 receives on the main queue, plus the one that read it from the dead-letter queue.

```text
received 5 times without deleting it; then the queue had nothing
in the dead-letter queue: {"check": "poison"}	6
```

**Before going to AWS,** the same test script ran on the Mac against the local database, with a stand-in for SQS that hides received messages for 3 seconds. It found no problems there, so the AWS run, which costs money by the hour, only had to run once.

After `make aws-down`, the scan for leftovers also looked for queues named `ai-sre-*`, and found none. Nothing else was left either, and the registry kept its 3 images.

## 11. What it costs

Hourly prices in Sydney, from AWS's Price List API on 16 December 2026:

| Part | Price | Per hour |
| --- | --- | --- |
| EKS control plane | $0.10 per hour | $0.100 |
| 2 nodes, t4g.large | $0.0848 per hour each | $0.170 |
| NAT gateway | $0.059 per hour, plus $0.059 per GB through it | $0.059 + data |
| Public address for the NAT gateway | $0.005 per hour | $0.005 |
| Node disks, 2 × 20 GB gp3 | $0.096 per GB-month | $0.005 |
| Database, db.t4g.micro, one zone | $0.025 per hour | $0.025 |
| Database disk, 20 GB gp3 | $0.138 per GB-month | $0.004 |
| Database password in Secrets Manager | $0.40 per secret-month | $0.001 |
| S3 endpoint | free | $0 |
| Queue and dead-letter queue (SQS) | $0.40 per million requests; nothing when idle | under $0.001 |
| **Total** | | **about $0.37** |

| If it runs for | Cost |
| --- | --- |
| A 2-hour session | about $0.75 |
| A day | about $9 |
| A month, never deleted | about $270 |

That last line is why the platform is deleted after each session.

**The queue** is charged only for requests. A waiting worker asks once every 5 seconds, about 720 times an hour, which comes to about 0.03 cents an hour. AWS also lists the first million requests a month as free.

**What stays all the time:** the state bucket, which costs well under a cent a month, and the image registry, at $0.10 per GB-month. The 3 images take at most 230 MB (the two shop images share most of their layers), so 2 to 3 cents a month. Uploading to the registry is free, and downloads to the nodes go through the free S3 endpoint.

IAM roles, Pod Identity, IAM database sign-in and SQS's encryption cost nothing.

A NAT gateway is billed for each hour it is started, even part of one, so even a short test pays for a full hour of it. Step 2's two test runs together should cost about 25 to 35 cents. Step 3's run, in which the platform existed for 19 minutes, should cost about 15 cents, step 4's, at 33 minutes, about 20 cents, and step 5's, at 19 minutes, about 15 cents. All are paid from the account's credits.

## 12. When things go wrong

These all happened while building steps 1 to 4. Nothing went wrong in step 5's run.

| What you see | Why | What to do |
| --- | --- | --- |
| Nodes fail to start: "The specified instance type is not eligible for Free Tier" | The account is on AWS's Free plan, which allows only small servers | Upgrade to the Paid plan in Billing, or with `aws freetier upgrade-account-plan --account-plan-type PAID --region us-east-1`. Credits carry over. Then `make aws-up` again |
| Every Bedrock model says "ValidationException: Operation not allowed", even for an admin | AWS hasn't enabled Bedrock for the account. `aws bedrock get-foundation-model-availability --model-id <id>` shows `NOT_AUTHORIZED` | Ask AWS in an Account and billing support case. Ours was declined on 16 December: access "may depend on factors such as regional availability, account history, and usage patterns" and "is subject to change automatically as time passes". That day all 81 models in Sydney were blocked, and every model checked in 4 other regions, so a cheaper model or another region doesn't help. Check again from time to time |
| `aws login` signs in to the wrong account | The browser was still signed in to another AWS account and reused it | Sign out of it in the browser, sign in to the right one, run `aws login` again |
| `make aws-up` says "Sign in first" | The 12-hour session ended | `aws login --profile ai-sre` |
| `kubectl --context eks-ai-sre` times out | Your internet address changed, so the API no longer accepts it | `make aws-up` again; it only updates the allowed address |
| An account can't start more than 4 nodes of this size | New accounts may run 8 vCPUs of on-demand servers | Keep `node_count` at 3 or less, or ask AWS for more in Service Quotas |
| `InvalidParameterValue: Invalid rule description` when creating a security group rule | AWS allows only letters, digits, spaces and `._-:/()#,@[]+=&;{}!$*` in rule descriptions. The first version said "cluster's", and the apostrophe was refused | Remove the character and apply again. Terraform creates only what's missing |
| `make aws-images` says "The image files have changes that aren't committed" | The tag would claim code that isn't in any commit | Commit the changes, then run it again |
| `make aws-images` says a tag "is already in the registry, skipped", but you changed the shop | Tags can't be overwritten | Give the change a new release number, or for the agent, a new commit |
| `make aws-images` says "The registry has no repository" | The registry hasn't been created in this account | `make aws-registry` |
| Docker warns "Your credentials are stored unencrypted" | Docker keeps the registry's 12-hour password in `~/.docker/config.json` while signed in | Nothing to do. `make aws-images` signs Docker out when it finishes |
| A pod's AWS calls fail with `NoCredentialsError`, and it has no `AWS_CONTAINER_*` variables | Its service account has no Pod Identity link, or the link was made after the pod started | Check `aws eks list-pod-identity-associations --cluster-name ai-sre`, then restart the pod. A new link takes about 20 seconds to work |
| `EKS does not have permissions to assume the associated role` | The link gives a role to a service account its trust policy doesn't name | Link the role only to its own service account, as Terraform does |
| `PAM authentication failed for user "…"` | The token was made by an identity that may not sign in as that user, or the user isn't a member of `rds_iam` | Use the program's own database user; run `deploy/aws/database-users.sql` on a new database |
| The first IAM sign-in to a new database times out | Seen once, right after the database was created. Later sign-ins took 220 to 320 ms | Try again; step 6 will make the agent's start-up allow for it |
| `ModuleNotFoundError: No module named 'sre_agent'` when running a script in the agent's image | The image doesn't install the agent as a package, and Python looks next to the script, not in `/app` | Set `PYTHONPATH=/app` |
| Image builds crawl, or `pip install` fails inside a build | Downloads inside Colima's VM can be far slower than on the Mac. On 16 December the VM got about 7 KB/s from Debian's mirror while the Mac got 5 MB/s | Compare `colima ssh -- curl -s -o /dev/null -w '%{speed_download}\n' https://deb.debian.org/debian/dists/trixie/main/binary-arm64/Packages.xz` with the same `curl` on the Mac. If only the VM is slow, the problem is Colima's network, not the build. Restarting Colima may help, but it also restarts the local cluster |

The local agent's Bedrock key, and how its rights are narrowed to two models, are covered in [local setup](local-setup.md#connect-to-amazon-bedrock).
