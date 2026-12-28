"""Prometheus metrics, all in one place."""

from prometheus_client import Counter, Gauge, Histogram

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
WEBHOOK_SECONDS = Histogram(
    "concord_webhook_seconds",
    "From a webhook request reaching the ingress to its answer, checks and storing included.",
    ["source"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
JOBS = Counter("concord_jobs_total", "Jobs worked on, by outcome.", ["source", "outcome"])
WRITES = Counter("concord_writes_total", "Delivery attempts, by outcome.", ["target", "outcome"])
WRITE_RESPONSES = Counter(
    "concord_write_responses_total",
    "Delivery attempts by the target's answer: ok, an HTTP status code, none (no answer, such as a "
    "timeout), or not_sent (held back by Concord's rate limit or breaker).",
    ["target", "status"],
)
SYNC_LAG = Histogram(
    "concord_sync_lag_seconds",
    "From the oldest webhook a delivered write answers, as received, to the target confirming it.",
    ["target"],
    buckets=(0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800),
)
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

# --- AI layer
LLM_CALLS = Counter(
    "concord_llm_calls_total",
    "Calls to language models by outcome: ok, invalid, error, unavailable, or cached.",
    ["provider", "outcome"],
)
LLM_TOKENS = Counter(
    "concord_llm_tokens_total",
    "Tokens sent and received, as if they cost money.",
    ["provider", "kind"],
)
LLM_LATENCY = Histogram(
    "concord_llm_latency_seconds",
    "Time to an answer, including retries.",
    ["provider"],
    buckets=(0.25, 0.5, 1, 2, 5, 10, 20, 40, 80, 160, 320),
)
LLM_FALLBACKS = Counter(
    "concord_llm_fallbacks_total", "Questions passed on to the next provider.", ["provider"]
)
INTAKE_DOCUMENTS = Counter(
    "concord_intake_documents_total",
    "Documents read, by outcome: proposed, nothing_new, abstained, new_deal, failed, or deferred.",
    ["outcome"],
)
INTAKE_FIELDS_DROPPED = Counter(
    "concord_intake_fields_dropped_total",
    "Extracted values dropped before anyone saw them, by reason.",
    ["field", "reason"],
)
PROPOSALS_DECIDED = Counter(
    "concord_proposals_decided_total", "Proposals that people approved or rejected.", ["decision"]
)
LISTING_CHECKS = Counter(
    "concord_listing_checks_total",
    "Verdicts on listing copy, by outcome and by what decided: the rules, a model, or the rules "
    "alone because no model answered (unverified).",
    ["outcome", "by"],
)
LISTING_CHECK_SECONDS = Histogram(
    "concord_listing_check_seconds",
    "How long a model's reading of listing copy took, from claim to verdict.",
    buckets=(0.5, 1, 2, 5, 10, 20, 30, 60, 120),
)
