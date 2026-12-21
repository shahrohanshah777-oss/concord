"""What the ops agent can see: facts about Concord, read from Postgres or from a recorded snapshot.

Postgres holds what the agent needs durably: every attempt with its status, the breakers, the DLQ
and the audit log. Prometheus counters start again from zero when a process restarts, so the agent's
"metrics" are named queries over Postgres instead (docs/decisions/0015).

LiveSource reads in a READ ONLY transaction, so nothing reached through it can write. A Snapshot is
everything a LiveSource answers, captured once: the incidents of the eval are snapshots, and the
agent can't tell the two apart.
"""

import json
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import Integer, Text, cast, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.config_audit import RECORDED
from concord.db.schema import audit_log, deals, dlq, jobs, mappings, outbox

type Json = dict[str, Any]

METRICS: dict[str, str] = {
    "dlq_open": "Open DLQ entries by system and the status code of their last attempt.",
    "attempts_last_hour": "Failed attempts in the last hour, by system, status code and error.",
    "delivered_last_hour": "Writes delivered and jobs finished in the last hour, by system.",
    "backlog": "Writes waiting per target and jobs waiting per source, with the oldest's age.",
    "breakers": "Each system's circuit breaker: closed, open or half-open, and failures in a row.",
    "webhooks": "Webhooks received per source in the last hour, and when the last one arrived.",
    "lists_subscription": "The latest renewal or failure of the Microsoft Lists subscription.",
    "reconciliation": "The latest reconciliation: when, and how much drift it found and repaired.",
    "conflicts_last_day": "Conflicts in the last 24 hours: edits to a field in a non-owner system.",
}
AUDIT_LIMIT = 50
HIDDEN_ACTIONS = (RECORDED,)  # fingerprints of settings: of no use to the agent


class OpsSource(Protocol):
    async def now(self) -> datetime: ...
    async def dlq_entries(self, limit: int) -> list[Json]: ...
    async def dlq_entry(self, entry_id: int) -> Json | None: ...
    async def deal(self, deal_id: UUID) -> Json | None: ...
    async def audit(
        self, *, action: str | None, deal_id: UUID | None, text: str | None, limit: int
    ) -> list[Json]: ...
    async def metric(self, name: str) -> list[Json]: ...
    async def changes(self, limit: int) -> list[Json]: ...


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat(timespec="seconds")
    if isinstance(value, UUID):
        return str(value)
    return value


def _row(row: Any) -> Json:
    return {key: _iso(value) for key, value in row._mapping.items()}


def _system(row: Any) -> str | None:
    system: str | None = row.target or row.source
    return system


class LiveSource:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def _read(self, query: Any) -> list[Any]:
        async with self._engine.connect() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            rows = list(await db.execute(query))
            await db.rollback()
        return rows

    async def now(self) -> datetime:
        (row,) = await self._read(select(func.now()))
        value: datetime = row[0]
        return value

    def _entries(self) -> Any:
        return (
            select(
                dlq.c.id,
                dlq.c.created_at,
                dlq.c.deal_id,
                jobs.c.source,
                outbox.c.target,
                cast(dlq.c.attempt_log[-1]["status"].astext, Integer).label("status"),
                dlq.c.error,
                func.jsonb_array_length(dlq.c.attempt_log).label("attempts"),
            )
            .outerjoin(jobs, jobs.c.id == dlq.c.job_id)
            .outerjoin(outbox, outbox.c.id == dlq.c.outbox_id)
            .where(dlq.c.state == "open")
        )

    async def dlq_entries(self, limit: int) -> list[Json]:
        rows = await self._read(self._entries().order_by(dlq.c.id).limit(limit))
        return [_entry_summary(row) for row in rows]

    async def dlq_entry(self, entry_id: int) -> Json | None:
        query = (
            select(dlq, jobs.c.source, jobs.c.kind, outbox.c.target)
            .outerjoin(jobs, jobs.c.id == dlq.c.job_id)
            .outerjoin(outbox, outbox.c.id == dlq.c.outbox_id)
            .where(dlq.c.id == entry_id)
        )
        rows = await self._read(query)
        if not rows:
            return None
        found = _row(rows[0])
        found["system"] = _system(rows[0])
        for key in ("source", "target", "job_id", "outbox_id", "resolved_at"):
            found.pop(key, None)
        return found

    async def deal(self, deal_id: UUID) -> Json | None:
        found = await self._read(select(deals).where(deals.c.deal_id == deal_id))
        if not found:
            return None
        records = await self._read(
            select(
                mappings.c.system,
                mappings.c.external_id,
                mappings.c.last_applied_version,
                mappings.c.deleted_at,
            )
            .where(mappings.c.deal_id == deal_id)
            .order_by(mappings.c.system)
        )
        waiting = await self._read(
            select(outbox.c.target, outbox.c.state, outbox.c.attempts, outbox.c.created_at)
            .where(outbox.c.deal_id == deal_id, outbox.c.state.in_(["pending", "sending"]))
            .order_by(outbox.c.id)
        )
        entries = await self._read(
            self._entries().where(dlq.c.deal_id == deal_id).order_by(dlq.c.id)
        )
        return {
            "deal_id": str(deal_id),
            "fields": found[0].fields,
            "records": [_row(r) for r in records],
            "waiting_writes": [_row(r) for r in waiting],
            "open_dlq_entries": [_entry_summary(r) for r in entries],
        }

    async def audit(
        self, *, action: str | None, deal_id: UUID | None, text: str | None, limit: int
    ) -> list[Json]:
        query = select(
            audit_log.c.id,
            audit_log.c.at,
            audit_log.c.action,
            audit_log.c.actor,
            audit_log.c.deal_id,
            audit_log.c.system,
            audit_log.c.details,
        ).where(audit_log.c.action.not_in(HIDDEN_ACTIONS))
        if action:
            query = query.where(audit_log.c.action == action)
        if deal_id:
            query = query.where(audit_log.c.deal_id == deal_id)
        if text:
            query = query.where(
                or_(
                    audit_log.c.action.ilike(f"%{text}%"),
                    cast(audit_log.c.details, Text).ilike(f"%{text}%"),
                )
            )
        rows = await self._read(query.order_by(audit_log.c.id.desc()).limit(limit))
        return [_row(r) for r in rows]

    async def changes(self, limit: int) -> list[Json]:
        return await self.audit(action="config_changed", deal_id=None, text=None, limit=limit)

    async def metric(self, name: str) -> list[Json]:
        if name not in METRICS:
            raise KeyError(name)
        rows = await self._read(text(_METRIC_SQL[name]))
        return [_row(r) for r in rows]


def _entry_summary(row: Any) -> Json:
    return {
        "entry": row.id,
        "created_at": _iso(row.created_at),
        "deal_id": _iso(row.deal_id),
        "system": _system(row),
        "status": row.status,
        "error": row.error,
        "attempts": row.attempts,
    }


_METRIC_SQL = {
    "dlq_open": """
        SELECT coalesce(o.target::text, j.source::text) AS system,
               (d.attempt_log -> -1 ->> 'status')::int AS status,
               count(*) AS entries, min(d.created_at) AS oldest
        FROM dlq d LEFT JOIN jobs j ON j.id = d.job_id LEFT JOIN outbox o ON o.id = d.outbox_id
        WHERE d.state = 'open' GROUP BY 1, 2 ORDER BY 1, 2""",
    "attempts_last_hour": """
        WITH attempts AS (
            SELECT 'write' AS kind, target::text AS system, a FROM outbox,
                   jsonb_array_elements(attempt_log) a
            UNION ALL
            SELECT 'job', source::text, a FROM jobs, jsonb_array_elements(attempt_log) a
        )
        SELECT kind, system, (a ->> 'status')::int AS status,
               left(a ->> 'error', 120) AS error, count(*) AS attempts,
               max((a ->> 'at')::timestamptz) AS last
        FROM attempts WHERE (a ->> 'at')::timestamptz > now() - interval '1 hour'
        GROUP BY 1, 2, 3, 4 ORDER BY 5 DESC LIMIT 20""",
    "delivered_last_hour": """
        SELECT 'write delivered' AS what, target::text AS system, count(*) AS count FROM outbox
        WHERE state = 'delivered' AND delivered_at > now() - interval '1 hour' GROUP BY 2
        UNION ALL
        SELECT 'job ' || state::text, source::text, count(*) FROM jobs
        WHERE finished_at > now() - interval '1 hour' GROUP BY 1, 2 ORDER BY 1, 2""",
    "backlog": """
        SELECT 'writes waiting' AS what, target::text AS system, count(*) AS count,
               round(extract(epoch FROM now() - min(created_at)))::int AS oldest_seconds
        FROM outbox WHERE state IN ('pending', 'sending') GROUP BY 2
        UNION ALL
        SELECT 'jobs waiting', source::text, count(*),
               round(extract(epoch FROM now() - min(created_at)))::int
        FROM jobs WHERE state IN ('queued', 'running') GROUP BY 2 ORDER BY 1, 2""",
    "breakers": """
        SELECT system::text AS system, breaker::text AS breaker, failures,
               CASE WHEN blocked_until > now()
                    THEN round(extract(epoch FROM blocked_until - now()))::int END
                    AS blocked_for_seconds
        FROM target_health
        WHERE system::text IN ('crm', 'lists', 'wordpress') ORDER BY 1""",
    "webhooks": """
        SELECT source::text AS source,
               count(*) FILTER (WHERE received_at > now() - interval '1 hour') AS last_hour,
               max(received_at) AS last_received
        FROM inbox GROUP BY 1 ORDER BY 1""",
    "lists_subscription": """
        SELECT at, action, details FROM audit_log
        WHERE action IN ('lists_subscription_created', 'lists_subscription_renewed',
                         'lists_subscription_failed')
        ORDER BY id DESC LIMIT 3""",
    "reconciliation": """
        WITH latest AS (SELECT * FROM reconcile_runs ORDER BY id DESC LIMIT 1)
        SELECT started_at, finished_at, dry_run, error, f ->> 'system' AS system,
               f ->> 'kind' AS kind, count(f) AS findings
        FROM latest LEFT JOIN jsonb_array_elements(report -> 'findings') f ON true
        GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY 7 DESC""",
    "conflicts_last_day": """
        SELECT deal_id, system::text AS system, count(*) AS conflicts, max(at) AS last,
               min(details::text) AS example
        FROM audit_log WHERE action = 'conflict' AND at > now() - interval '1 day'
        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 10""",
}


class Snapshot:
    """Everything a source answered at one moment, answered again from memory."""

    def __init__(self, data: Json) -> None:
        self.data = data

    async def now(self) -> datetime:
        return datetime.fromisoformat(self.data["captured_at"])

    async def dlq_entries(self, limit: int) -> list[Json]:
        entries: list[Json] = self.data["dlq_entries"]
        return entries[:limit]

    async def dlq_entry(self, entry_id: int) -> Json | None:
        found: Json | None = self.data["dlq_details"].get(str(entry_id))
        return found

    async def deal(self, deal_id: UUID) -> Json | None:
        found: Json | None = self.data["deals"].get(str(deal_id))
        return found

    async def audit(
        self, *, action: str | None, deal_id: UUID | None, text: str | None, limit: int
    ) -> list[Json]:
        rows: list[Json] = self.data["audit"]
        found = [
            row
            for row in rows
            if (not action or row["action"] == action)
            and (not deal_id or row["deal_id"] == str(deal_id))
            and (not text or _contains(row, text))
        ]
        return found[:limit]

    async def changes(self, limit: int) -> list[Json]:
        return await self.audit(action="config_changed", deal_id=None, text=None, limit=limit)

    async def metric(self, name: str) -> list[Json]:
        if name not in METRICS:
            raise KeyError(name)
        rows: list[Json] = self.data["metrics"][name]
        return rows


def _contains(row: Json, text: str) -> bool:
    needle = text.lower()
    return needle in row["action"].lower() or needle in json.dumps(row["details"]).lower()


async def capture(source: OpsSource, *, deal_limit: int = 200, audit_limit: int = 500) -> Json:
    """Ask the source everything the tools can ask, so a Snapshot can answer the same."""
    entries = await source.dlq_entries(1_000)
    audit = await source.audit(action=None, deal_id=None, text=None, limit=audit_limit)
    deal_ids = {e["deal_id"] for e in entries if e["deal_id"]}
    deal_ids |= {row["deal_id"] for row in audit if row["deal_id"]}
    deals_found = {}
    for deal_id in sorted(deal_ids)[:deal_limit]:
        found = await source.deal(UUID(deal_id))
        if found is not None:
            deals_found[deal_id] = found
    details = {}
    for entry in entries:
        found = await source.dlq_entry(entry["entry"])
        if found is not None:
            details[str(entry["entry"])] = found
    return {
        "captured_at": (await source.now()).astimezone(UTC).isoformat(),
        "dlq_entries": entries,
        "dlq_details": details,
        "deals": deals_found,
        "audit": audit,
        "metrics": {name: await source.metric(name) for name in METRICS},
    }
