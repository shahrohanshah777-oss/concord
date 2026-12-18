"""Prometheus metrics, all in one place."""

from prometheus_client import Counter, Gauge

WEBHOOK_EVENTS = Counter(
    "concord_webhook_events_total",
    "Webhook events by outcome: accepted, duplicate or ignored.",
    ["source", "outcome"],
)
WEBHOOK_REQUESTS_FAILED = Counter(
    "concord_webhook_requests_failed_total",
    "Webhook requests that were refused or couldn't be stored, by reason.",
    ["source", "reason"],
)
JOBS = Counter("concord_jobs_total", "Jobs worked on, by outcome.", ["source", "outcome"])
WRITES = Counter("concord_writes_total", "Delivery attempts, by outcome.", ["target", "outcome"])
BREAKER_CHANGES = Counter(
    "concord_breaker_changes_total",
    "Circuit breaker changes, by target and the state it changed to.",
    ["target", "state"],
)
DRIFT = Counter("concord_drift_total", "Differences found by reconciliation.", ["system", "kind"])
RECONCILE_RUNS = Counter(
    "concord_reconcile_runs_total", "Reconciliations: complete or incomplete.", ["outcome"]
)
LISTS_SUBSCRIPTION_EXPIRES = Gauge(
    "concord_lists_subscription_expires_timestamp_seconds",
    "When the Microsoft Lists subscription runs out, in seconds since 1970.",
)
