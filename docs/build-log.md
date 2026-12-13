# Build log

Rough notes on failures, surprises and numbers, newest first.

## 2026-12-13: Phase 0, local foundation

**Result:** all four failures can be injected, and each one raises only its own alert. One run of `make verify` took just under 10 minutes:

| Failure | Alert | Fired after | Cleared after reset |
| --- | --- | --- | --- |
| `bad-deploy` | `HighErrorRate` | 86 s | 51 s |
| `oom` | `ContainerOOMKilled` | 76 s | 20 s |
| `bad-config` | `PodCrashLooping` | 51 s | 127 s |
| `traffic-surge` | `HighLatency` | 71 s | 91 s |

**Numbers**

- Healthy baseline: 20 requests/s over two replicas, p95 latency about 0.15 s, no errors.
- One replica handles about 40 requests/s: four database connections at 0.1 s per query.
- Scaling to four replicas during the surge cleared `HighLatency` in about 60 s, with p95 falling to about 0.5 s.
- The whole cluster uses about 2.8 GB of memory.

**Surprises**

- **Slow IPv4 downloads.** From this network, the same PyPI file came down at 47 KB/s over IPv4 and 9 MB/s over IPv6. The Colima VM only has IPv4, so package installs in image builds timed out. Fixed with a longer pip timeout.
- **One slow image blocked the rest.** Kubernetes pulls images one at a time by default, so a stalled download held up every monitoring pod. Parallel pulls are now on in `kind.yaml`.
- **Extra image removed.** The monitoring chart's admission webhook needs a certificate image that was slow to download. It adds little locally, so it is off.

**Not covered yet**

- Logs are only available through `kubectl logs`. There is no log store, so logs from deleted pods are lost.
- `make up` hasn't been run from start to finish on a clean machine. Its steps were run one at a time.
