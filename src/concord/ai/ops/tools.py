"""The ops agent's tools: an allow-list of reads, and nothing else.

Every tool reads from an OpsSource, which can't write (LiveSource reads in a READ ONLY transaction).
Replaying and discarding are not tools: the agent can only propose them in its report, and a person
confirms them in the CLI (docs/decisions/0015).
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from concord.ai.ops.runbook import Runbook
from concord.ai.ops.source import AUDIT_LIMIT, METRICS, OpsSource

RESULT_CHARACTERS = 1_500  # per tool result in the prompt; a longer one is cut, and says so


class ToolArgs(BaseModel):
    """One flat object for every tool: small models fill fixed keys more reliably than unions."""

    model_config = ConfigDict(extra="ignore")

    entry: int | None = Field(default=None, description="dlq_show: the entry's number")
    deal_id: str | None = Field(default=None, description="deal_status, audit_log_search")
    name: str | None = Field(default=None, description="metrics_query: one of the metric names")
    action: str | None = Field(default=None, description="audit_log_search: an action, or null")
    text: str | None = Field(default=None, description="audit_log_search: words to look for")
    query: str | None = Field(default=None, description="runbook_search: what to look up")


class ToolError(Exception):
    """The arguments don't fit the tool. The agent is told, and may try again."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    run: Callable[[OpsSource, Runbook, ToolArgs], Awaitable[Any]]


def _deal_id(value: str | None) -> UUID:
    try:
        return UUID(str(value))
    except ValueError as error:
        raise ToolError(f"{value!r} isn't a deal id; deal ids are UUIDs") from error


async def _dlq_list(source: OpsSource, _: Runbook, args: ToolArgs) -> Any:
    entries = await source.dlq_entries(30)
    return entries or "The DLQ is empty."


async def _dlq_show(source: OpsSource, _: Runbook, args: ToolArgs) -> Any:
    if args.entry is None:
        raise ToolError("dlq_show needs entry")
    found = await source.dlq_entry(args.entry)
    return found if found is not None else f"There is no DLQ entry {args.entry}."


async def _deal_status(source: OpsSource, _: Runbook, args: ToolArgs) -> Any:
    deal_id = _deal_id(args.deal_id)
    found = await source.deal(deal_id)
    return found if found is not None else f"There is no deal {deal_id}."


async def _metrics_query(source: OpsSource, _: Runbook, args: ToolArgs) -> Any:
    if args.name not in METRICS:
        raise ToolError(f"metrics_query needs name, one of: {', '.join(METRICS)}")
    rows = await source.metric(args.name)
    return rows or f"{args.name}: no rows."


async def _audit_log_search(source: OpsSource, _: Runbook, args: ToolArgs) -> Any:
    deal_id = _deal_id(args.deal_id) if args.deal_id else None
    rows = await source.audit(
        action=args.action or None, deal_id=deal_id, text=args.text or None, limit=AUDIT_LIMIT
    )
    return rows[:20] or "No audit records match."


async def _recent_changes(source: OpsSource, _: Runbook, args: ToolArgs) -> Any:
    rows = await source.changes(10)
    return rows or "No changes to Concord's settings are recorded."


async def _runbook_search(_: OpsSource, runbook: Runbook, args: ToolArgs) -> Any:
    if not args.query:
        raise ToolError("runbook_search needs query")
    found = runbook.search(args.query)
    return [{"section": s.id, "text": s.text} for s in found] or "No runbook section matches."


TOOLS = {
    tool.name: tool
    for tool in (
        Tool("dlq_list", "Open DLQ entries, oldest first: system, status, error.", _dlq_list),
        Tool("dlq_show", "One DLQ entry in full, with its attempts. Args: entry.", _dlq_show),
        Tool(
            "deal_status",
            "A deal: its fields, its records in each system, waiting writes, DLQ entries. "
            "Args: deal_id.",
            _deal_status,
        ),
        Tool(
            "metrics_query",
            "A named query over Concord's state. Args: name, one of: "
            + "; ".join(f"{name} ({about})" for name, about in METRICS.items()),
            _metrics_query,
        ),
        Tool(
            "audit_log_search",
            "Audit records, newest first. Args, each optional: action (such as conflict, "
            "config_changed, dlq_replayed, lists_subscription_failed), deal_id, text.",
            _audit_log_search,
        ),
        Tool("recent_changes", "Changes to Concord's own settings, newest first.", _recent_changes),
        Tool(
            "runbook_search",
            "Sections of the runbook about a symptom or cause. Args: query.",
            _runbook_search,
        ),
    )
}


def render(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, sort_keys=True)
    # Results are data inside <result> tags: a result can't close its tag or open a new one.
    text = text.replace("<", "&lt;")
    if len(text) > RESULT_CHARACTERS:
        text = text[:RESULT_CHARACTERS] + " ... (cut)"
    return text


async def run_tool(
    name: str, args: ToolArgs, source: OpsSource, runbook: Runbook
) -> tuple[str, bool]:
    """The rendered result, and whether the tool worked. Never raises for the agent's mistakes."""
    tool = TOOLS.get(name)
    if tool is None:
        return f"There is no tool {name!r}. The tools are: {', '.join(TOOLS)}.", False
    try:
        return render(await tool.run(source, runbook, args)), True
    except ToolError as error:
        return render(f"Error: {error}"), False


def describe_tools() -> str:
    return "\n".join(f"- {tool.name}: {tool.description}" for tool in TOOLS.values())
