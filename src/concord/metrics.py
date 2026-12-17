"""Prometheus metrics, all in one place."""

from prometheus_client import Counter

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
