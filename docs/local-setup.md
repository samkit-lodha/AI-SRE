# Local setup

Everything in Phases 0–2 runs on one machine, except the agent's model calls. Those use Amazon Bedrock and need an AWS account.

## Requirements

- macOS with Homebrew, 16 GB of RAM and about 20 GB of free disk
- These tools:

```sh
brew install colima docker docker-buildx kind kubernetes-cli helm uv
```

Homebrew's Docker needs to be told where its build plugin is. Add this to `~/.docker/config.json`, keeping anything already in the file:

```json
{
  "cliPluginsExtraDirs": ["/opt/homebrew/lib/docker/cli-plugins"]
}
```

## Start

```sh
make up
```

This starts the container runtime, creates a Kubernetes cluster named `ai-sre`, installs monitoring and deploys the sample app. The first run downloads several images and can take 10 minutes or more, or much longer on a slow connection. It is safe to run again if a download fails.

`make help` lists the other commands.

## What is running

| Namespace | Contents |
| --- | --- |
| `shop` | The sample app: two replicas of a pricing service |
| `traffic` | A load generator sending 20 requests per second |
| `monitoring` | Prometheus, Alertmanager and Grafana |
| `sre` | The agent's database and its read-only identity |

Use `make grafana`, `make prometheus` or `make alertmanager` to open each one in a browser.

## Inject a failure

```sh
uv run faults list               # the available failures
uv run faults inject bad-deploy  # break something
uv run faults alerts             # see what is firing
uv run faults reset              # return to the healthy baseline
```

| Failure | What it does | Alert |
| --- | --- | --- |
| `bad-deploy` | Rolls out release 1.1.0, which fails when pricing stickers | `HighErrorRate` |
| `oom` | Cuts the memory limit to 96Mi, less than the app needs | `ContainerOOMKilled` |
| `bad-config` | Rolls out a config with a non-numeric pool size | `PodCrashLooping` |
| `traffic-surge` | Raises traffic from 20 to 120 requests per second | `HighLatency` |

`make verify` injects all four in turn, and checks that each alert fires and then clears. It takes about 10 minutes.

The tool always uses the `kind-ai-sre` context, so it can't affect another cluster.

## Use the investigation tools

Keep this running in one terminal. It connects your machine to the database, Prometheus and Alertmanager:

```sh
make connect
```

In another terminal:

```sh
uv run sre migrate   # create the database tables (first time only)
uv run sre check     # test the connections
uv run sre tools     # list the tools
uv run sre tool get_logs service=shop minutes=10
```

The tools use the agent's own read-only permissions, not yours, so they can only see the `shop` namespace.

## Connect to Amazon Bedrock

Copy `.env.example` to `.env`, then add a Bedrock API key and the AWS region it belongs to. Git ignores `.env`. Investigations send the sample app's logs, metrics and deployment details to Bedrock, and each one costs a few cents.

## Investigate an alert

With `make connect` running and an alert firing:

```sh
uv run sre investigate
```

The agent prints its diagnosis with the evidence for it. Every step is saved in the database.

## Stop

```sh
make down     # delete the cluster
colima stop   # stop the container runtime and free its memory
```
