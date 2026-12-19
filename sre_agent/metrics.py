"""The agent's own numbers, for Prometheus (docs/scale.md, section 5).

The agent's pod serves them at /metrics. They are worked out from Postgres each time Prometheus asks,
every 10 seconds, so every copy of every program agrees on them, and nothing is lost when a pod restarts.
Only work that alerts started is counted, not investigations run from the command line.

Counters, such as model requests, are totals over every investigation the database holds, so they only
go up. Model requests and tokens are recorded when an investigation ends, so a rate over a minute is a
little behind the requests themselves.

One number is for KEDA, from step 5: `sre_work_ready`, the work that a worker could start now. That is the
investigations waiting that the hourly cap lets start, plus those running, plus decisions waiting to be
carried on."""

from psycopg import Connection

from sre_agent.settings import Settings

# Seconds. Bursts are measured in tens of seconds; a single alert takes 10 to 30.
BUCKETS = (1, 2, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 300, 600, 1200, 1800, 3600)
STATUSES = (
    "queued", "running", "diagnosed", "inconclusive", "failed", "skipped", "throttled",
    "awaiting_approval", "approved", "rejected", "expired", "cancelled",
    "fix_applied", "fix_refused", "fix_failed", "resolved", "unresolved",
)  # fmt: skip
# Ended without answering the alert: failed, skipped because the alert cleared before a worker took it, or
# turned away by Bedrock and queued again. Every other ended status is an answer, whatever came of it
# after. The load test counts answers the same way (loadtest/run.py).
NOT_ANSWERED = ("failed", "skipped", "throttled")

# Each histogram: its name, what it measures, the seconds it measures, and which investigations count.
HISTOGRAMS = (
    (
        "sre_wait_seconds",
        "Time an investigation waited in the queue before a worker took it",
        "extract(epoch FROM v.started_at - v.created_at)",
        # Skipped work never started. Rows from before the queue existed have no real queueing time.
        "v.started_at IS NOT NULL AND v.started_at >= v.created_at",
    ),
    (
        "sre_investigation_seconds",
        "Time a worker spent on an investigation, however it ended",
        "extract(epoch FROM v.finished_at - v.started_at)",
        "v.finished_at IS NOT NULL",  # skipped work never started, so it has no time and isn't counted
    ),
    (
        "sre_alert_to_outcome_seconds",
        "Time from an alert starting to the answer of its investigation. Failed, skipped and throttled"
        " tries aren't answers",
        "extract(epoch FROM v.finished_at - i.started_at)",
        f"v.finished_at IS NOT NULL AND v.status NOT IN {NOT_ANSWERED}",
    ),
)


def _metric(name: str, kind: str, about: str, *samples: tuple[str, object]) -> list[str]:
    """A metric's description, its type, and a line for each of its values: (labels, value)."""
    return [
        f"# HELP {name} {about}.",
        f"# TYPE {name} {kind}",
        *(f"{name}{labels} {value}" for labels, value in samples),
    ]


def _histogram(connection: Connection, name: str, about: str, seconds: str, which: str) -> list[str]:
    counts = ", ".join(f"count(*) FILTER (WHERE {seconds} <= {le})" for le in BUCKETS)
    # A row without a time would be counted only in the +Inf bucket, which drags every percentile up.
    row = connection.execute(
        f"SELECT {counts}, count(*), coalesce(sum({seconds}), 0) FROM investigations v"
        f" JOIN incidents i ON i.id = v.incident_id"
        f" WHERE v.triggered_by = 'alert' AND {which} AND ({seconds}) IS NOT NULL"
    ).fetchone()
    *buckets, total, summed = row
    lines = [f"# HELP {name} {about}.", f"# TYPE {name} histogram"]
    lines += [f'{name}_bucket{{le="{le}"}} {count}' for le, count in zip(BUCKETS, buckets, strict=True)]
    lines += [f'{name}_bucket{{le="+Inf"}} {total}', f"{name}_sum {float(summed):.3f}"]
    return [*lines, f"{name}_count {total}"]


def render(connection: Connection, settings: Settings) -> str:
    """Every metric, in Prometheus' text format."""
    by_status = dict.fromkeys(STATUSES, 0)
    by_status |= dict(
        connection.execute(
            "SELECT status, count(*) FROM investigations WHERE triggered_by = 'alert' GROUP BY status"
        ).fetchall()
    )
    started_last_hour, oldest_queued, oldest_unsent = connection.execute(
        # As the workers count for the cap (store.take_job): work started in the last hour, however it ended.
        "SELECT count(*) FILTER (WHERE started_at > now() - interval '1 hour'),"
        " coalesce(extract(epoch FROM now() - min(created_at) FILTER (WHERE status = 'queued')), 0),"
        " coalesce(extract(epoch FROM now() - min(created_at)"
        "   FILTER (WHERE status = 'queued' AND sent_at IS NULL)), 0)"
        " FROM investigations WHERE triggered_by = 'alert'"
    ).fetchone()
    decisions_waiting = connection.execute(
        "SELECT count(*) FROM approvals WHERE decision IS NOT NULL AND resumed_at IS NULL"
    ).fetchone()[0]
    # Each cluster's fixer works from its own cluster (step 10), so the agent learns what it did only once
    # it reads the fixer's record back. A fix waiting long means that cluster's fixer isn't working.
    # Every cluster listed, and this one even before it is.
    fixes_waiting = connection.execute(
        "SELECT c.name, coalesce(extract(epoch FROM now() - min(a.decided_at)), 0)"
        " FROM (SELECT name FROM clusters UNION SELECT %s) c"
        " LEFT JOIN incidents i ON i.cluster = c.name"
        " LEFT JOIN investigations v ON v.incident_id = i.id"
        " LEFT JOIN approvals a ON a.investigation_id = v.id AND a.decision = 'approved'"
        "   AND NOT EXISTS (SELECT 1 FROM fixes f WHERE f.investigation_id = a.investigation_id)"
        " GROUP BY c.name ORDER BY c.name",
        (settings.cluster,),
    ).fetchall()
    # By model, as each is costed at its own prices.
    by_model = connection.execute(
        "SELECT model, coalesce(sum(model_requests), 0), coalesce(sum(throttled_requests), 0),"
        " coalesce(sum(input_tokens), 0), coalesce(sum(output_tokens), 0), coalesce(sum(embedding_tokens), 0)"
        " FROM investigations WHERE triggered_by = 'alert' GROUP BY model"
    ).fetchall()
    requests, throttled, input_tokens, output_tokens, embedding_tokens = (
        sum(row[i] for row in by_model) for i in range(1, 6)
    )

    # Once an investigation has ended, its status only moves between answers (awaiting approval,
    # approved, fix applied, resolved...), so each of these only goes up, as a counter must.
    ended = {result: by_status[result] for result in NOT_ANSWERED}
    ended["answered"] = sum(
        n for status, n in by_status.items() if status not in ("queued", "running", *NOT_ANSWERED)
    )
    queued = by_status["queued"]
    may_start = max(0, settings.max_investigations_per_hour - started_last_hour)
    held_back = max(0, queued - may_start)
    ready = queued - held_back + by_status["running"] + decisions_waiting
    dollars = sum(settings.dollars(model, *tokens) for model, _, _, *tokens in by_model)

    lines = [
        *_metric(
            "sre_work_ready",
            "gauge",
            "Work a worker could start now: investigations waiting that the hourly cap lets start, plus those"
            " running, plus decisions waiting to be carried on. KEDA scales the workers on it",
            ("", ready),
        ),
        *_metric(
            "sre_investigations",
            "gauge",
            "Investigations started by alerts, by their status now",
            *((f'{{status="{status}"}}', count) for status, count in sorted(by_status.items())),
        ),
        *_metric(
            "sre_held_back",
            "gauge",
            "Investigations waiting only because the hourly cap is reached",
            ("", held_back),
        ),
        *_metric(
            "sre_hourly_cap",
            "gauge",
            "How many investigations alerts may start in any hour",
            ("", settings.max_investigations_per_hour),
        ),
        *_metric(
            "sre_oldest_waiting_seconds",
            "gauge",
            "How long the oldest investigation still waiting has waited. 0 if none",
            ("", f"{float(oldest_queued):.1f}"),
        ),
        *_metric(
            "sre_decisions_waiting",
            "gauge",
            "People's decisions on proposed fixes that no worker has carried on yet",
            ("", decisions_waiting),
        ),
        *_metric(
            "sre_oldest_approved_fix_seconds",
            "gauge",
            "How long the oldest approved fix in each cluster has waited for that cluster's fixer to record"
            " what it did. 0 if none. A fixer handles one within seconds",
            *((f'{{cluster="{name}"}}', f"{float(seconds):.1f}") for name, seconds in fixes_waiting),
        ),
        *_metric(
            "sre_investigations_finished_total",
            "counter",
            "Investigations started by alerts that have ended, by result: answered, failed, skipped (the"
            " alert cleared first) or throttled (turned away by Bedrock and queued again)",
            *((f'{{result="{result}"}}', count) for result, count in sorted(ended.items())),
        ),
        *_metric(
            "sre_model_requests_total",
            "counter",
            "Requests to the language model, retries included",
            ("", requests),
        ),
        *_metric(
            "sre_model_throttled_requests_total",
            "counter",
            "Requests Bedrock turned away because the account was over its limit",
            ("", throttled),
        ),
        *_metric(
            "sre_model_tokens_total",
            "counter",
            "Tokens sent to and from the models",
            ('{kind="input"}', input_tokens),
            ('{kind="output"}', output_tokens),
            ('{kind="embedding"}', embedding_tokens),
        ),
        *_metric(
            "sre_model_cost_dollars_total",
            "counter",
            "What the model calls cost, in US dollars, each at its model's prices",
            ("", f"{dollars:.6f}"),
        ),
    ]
    # Only with SQS is there a relay to fall behind.
    if settings.queue_url:
        lines += _metric(
            "sre_oldest_unsent_seconds",
            "gauge",
            "How long the oldest investigation waiting has gone without its SQS message. 0 if none. The relay"
            " normally sends within seconds",
            ("", f"{float(oldest_unsent):.1f}"),
        )
    for histogram in HISTOGRAMS:
        lines += _histogram(connection, *histogram)
    return "\n".join(lines) + "\n"
