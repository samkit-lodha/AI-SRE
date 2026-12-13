# Local setup

Everything in Phases 0–2 runs on one machine. No cloud account is needed.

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

## Stop

```sh
make down     # delete the cluster
colima stop   # stop the container runtime and free its memory
```
