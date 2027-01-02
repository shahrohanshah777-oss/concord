"""The `concord` command."""

import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Annotated
from uuid import UUID

import httpx
import structlog
import typer
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from concord import chaos, dlq
from concord.adapters.base import CallError
from concord.adapters.gateway import TIMEOUT_SECONDS
from concord.ai.client import LlmClient, LlmUnavailableError
from concord.ai.connect import budgets, connect_providers
from concord.ai.intake.documents import UnreadableError
from concord.ai.intake.store import (
    ProposalError,
    add_document,
    approve,
    describe,
    list_proposals,
    reject,
)
from concord.ai.intake.worker import run_intake
from concord.ai.ops.agent import Investigation, OpsAgent, as_text
from concord.ai.ops.runbook import Runbook
from concord.ai.ops.source import LiveSource
from concord.db.schema import ProposalRoute
from concord.logs import configure_logging
from concord.reconcile.reconciler import AlreadyRunningError
from concord.reconcile.report import as_markdown, load_report
from concord.retry import RetryPolicy
from concord.settings import AiSettings, ChaosSettings, DatabaseSettings, WorkerSettings
from concord.worker.listings import recheck_listings
from concord.worker.runner import Runner, run_worker

app = typer.Typer(no_args_is_help=True, pretty_exceptions_show_locals=False)
dlq_app = typer.Typer(no_args_is_help=True, help="Work that failed and needs a decision.")
app.add_typer(dlq_app, name="dlq")
subscriptions_app = typer.Typer(no_args_is_help=True, help="Change notifications from Graph.")
app.add_typer(subscriptions_app, name="subscriptions")
proposals_app = typer.Typer(no_args_is_help=True, help="Changes that documents suggest.")
app.add_typer(proposals_app, name="proposals")
listings_app = typer.Typer(no_args_is_help=True, help="The guardrail's verdicts on listing copy.")
app.add_typer(listings_app, name="listings")

EntryId = Annotated[int, typer.Argument(help="The number shown by `concord dlq list`.")]
ProposalId = Annotated[int, typer.Argument(help="The number shown by `concord proposals list`.")]
By = Annotated[str, typer.Option(help="Your name, for the audit log.")]


@app.callback()
def main() -> None:
    """Keeps property deals consistent across the CRM, Microsoft Lists and WordPress."""


@app.command()
def worker() -> None:
    """Process jobs and deliver writes until stopped."""
    configure_logging()
    asyncio.run(run_worker(WorkerSettings()))


@app.command()
def status(
    deal_id: Annotated[UUID, typer.Argument(help="Concord's id of the deal.")],
) -> None:
    """Show one deal: its values, its record in each system, waiting writes and DLQ entries."""
    found = _with_database(lambda engine: LiveSource(engine).deal(deal_id))
    if found is None:
        typer.echo(f"Error: there is no deal {deal_id}", err=True)
        raise typer.Exit(1)
    typer.echo(f"Deal {deal_id}")
    for name, value in found["fields"].items():
        typer.echo(f"  {name:<20} {value}")
    typer.echo("Records")
    for record in found["records"]:
        gone = f"  deleted {record['deleted_at']}" if record["deleted_at"] else ""
        typer.echo(
            f"  {record['system']:<10} {record['external_id']:<40} "
            f"version {record['last_applied_version']}{gone}"
        )
    waiting = found["waiting_writes"]
    typer.echo(f"Writes waiting: {len(waiting)}")
    for write in waiting:
        typer.echo(f"  to {write['target']:<10} {write['state']:<8} attempts {write['attempts']}")
    entries = found["open_dlq_entries"]
    typer.echo(f"Open DLQ entries: {len(entries)}")
    for entry in entries:
        typer.echo(f"  {entry['id']}  {str(entry['error'])[:100]}")


@app.command("chaos")
def chaos_command(
    scenario: Annotated[
        str,
        typer.Argument(
            help="; ".join(f"{name}: {s.help}" for name, s in chaos.SCENARIOS.items()),
        ),
    ],
    seconds: Annotated[float, typer.Option(help="How long the fault lasts, where it lasts.")] = 60,
) -> None:
    """Switch on a fault in the running stack, edit a few deals, and say what Concord did."""
    if scenario not in chaos.SCENARIOS:
        typer.echo(f"Error: no scenario {scenario!r}; try {', '.join(chaos.SCENARIOS)}", err=True)
        raise typer.Exit(2)
    settings = ChaosSettings()
    urls = {
        "crm": settings.crm_api_url,
        "lists": settings.lists_api_url,
        "toxiproxy": settings.toxiproxy_api_url,
        "ingress": settings.ingress_url,
    }
    token = settings.crm_api_token.get_secret_value()
    _with_database(lambda engine: chaos.run(scenario, seconds, engine, urls, token, typer.echo))


@app.command()
def reconcile(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Only report.")] = False,
    accept_missing: Annotated[
        bool, typer.Option("--accept-missing", help="Believe it if many records are gone.")
    ] = False,
) -> None:
    """Compare every record in all systems, and queue repairs for what differs."""
    report = _with_systems(
        lambda runner: runner.reconciler.run(dry_run=dry_run, accept_missing=accept_missing)
    )
    typer.echo(as_markdown(report))
    if report.errors:
        raise typer.Exit(1)


@app.command()
def report(
    run_id: Annotated[int | None, typer.Argument(help="The latest run if left out.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="All values, in full length.")] = False,
) -> None:
    """Show what a reconciliation found."""
    found = _with_database(lambda engine: load_report(engine, run_id))
    if found is None:
        typer.echo("Error: there is no such report", err=True)
        raise typer.Exit(1)
    typer.echo(found.model_dump_json(indent=2) if as_json else as_markdown(found))


@app.command()
def intake(
    files: Annotated[list[Path], typer.Argument(help="PDFs, emails (.eml) or text files.")],
) -> None:
    """Queue documents to be read. They wait while no language model is available."""
    for path in files:
        added = partial(add_document, filename=path.name, content=path.read_bytes())
        document_id, new = _with_database(added)
        state = "queued" if new else "already known"
        typer.echo(f"{path.name}: document {document_id}, {state}.")


@app.command("intake-worker")
def intake_worker() -> None:
    """Read queued documents and propose changes, until stopped."""
    configure_logging()
    asyncio.run(run_intake(AiSettings()))


@proposals_app.command("list")
def proposals_list(
    everything: Annotated[bool, typer.Option("--all", help="Decided ones as well.")] = False,
    suggestions: Annotated[
        bool, typer.Option("--suggestions", help="Only those for the CRM's owners to decide.")
    ] = False,
) -> None:
    """Show proposals waiting for a decision, oldest first."""
    route = ProposalRoute.SUGGEST_TO_OWNER if suggestions else None
    rows = _with_database(lambda e: list_proposals(e, route=route, pending_only=not everything))
    for row in rows:
        typer.echo(describe(row))
    if not rows:
        typer.echo("No proposals are waiting.")


@proposals_app.command("approve")
def proposals_approve(
    proposal_id: ProposalId,
    by: By,
    accept_flags: Annotated[
        bool, typer.Option("--accept-flags", help="Approve although the document is flagged.")
    ] = False,
) -> None:
    """Write the proposed value to the field's owner, through the normal outbox."""
    write_id = _with_database(
        lambda engine: approve(engine, proposal_id, by, accept_flags=accept_flags)
    )
    typer.echo(f"Proposal {proposal_id} is approved; write {write_id} is queued.")


@proposals_app.command("reject")
def proposals_reject(
    proposal_id: ProposalId,
    by: By,
    reason: Annotated[str, typer.Option(help="Why, for the audit log.")],
) -> None:
    """Close a proposal without writing anything."""
    _with_database(lambda engine: reject(engine, proposal_id, by, reason))
    typer.echo(f"Proposal {proposal_id} is rejected.")


@app.command()
def ask(
    question: Annotated[str, typer.Argument(help="Such as: why is the DLQ growing?")],
    by: By,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Also log every model call and retry.")
    ] = False,
) -> None:
    """Ask the ops agent. It only reads; replaying or discarding needs your confirmation."""
    settings = AiSettings()
    if not settings.llm_enabled:
        typer.echo(UNAVAILABLE + " (LLM_ENABLED is false)")
        raise typer.Exit(1)
    # The model calls are traced in Postgres either way; on the terminal, only problems by default.
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.INFO if verbose else logging.WARNING
        ),
        logger_factory=lambda *_: structlog.PrintLogger(sys.stderr),
    )
    typer.echo(
        "Investigating: this reads the DLQ, metrics and runbook, then asks a model.", err=True
    )
    try:
        found = _with_database(partial(_investigate, settings, question))
    except LlmUnavailableError as error:
        typer.echo(f"{UNAVAILABLE} ({error})")
        raise typer.Exit(1) from error
    typer.echo(as_text(found))
    for cause in found.proposals():
        _confirm_and_act(cause.action, cause.entries, cause.cause, by, flagged=bool(found.flags))


UNAVAILABLE = (
    "The ops agent is unavailable: no language model can answer now. "
    "`concord dlq list`, `concord dlq show` and docs/runbook.md work without it"
)


async def _investigate(settings: AiSettings, question: str, engine: AsyncEngine) -> Investigation:
    retry = RetryPolicy(
        settings.retry_base_seconds, settings.retry_longest_seconds, settings.retry_max_attempts
    )
    async with httpx.AsyncClient(timeout=settings.ollama_timeout_seconds) as http:
        client = LlmClient(
            engine,
            connect_providers(settings, engine, http),
            retry,
            budgets=budgets(settings),
            max_input_tokens=settings.llm_max_input_tokens,
            patience_seconds=settings.llm_patience_seconds,
        )
        agent = OpsAgent(
            client,
            LiveSource(engine),
            Runbook.load(Path(settings.ops_runbook_path)),
            max_steps=settings.ops_max_steps,
            token_budget=settings.ops_token_budget,
        )
        return await agent.investigate(question)


def _confirm_and_act(
    action: str, entries: list[int], cause: str, by: str, *, flagged: bool
) -> None:
    """The only way from an agent's proposal to a change: a person says yes, entry by entry."""
    numbers = ", ".join(map(str, entries))
    question = f"{action.capitalize()} DLQ entries {numbers} ({cause})?"
    if flagged:
        typer.echo("Some of what the agent read addresses the reader. Check before you agree.")
        typed = typer.prompt(f"{question} Type {action} to agree", default="", show_default=False)
        agreed = typed.strip().lower() == action
    else:
        agreed = typer.confirm(question, default=False)
    if not agreed:
        typer.echo("Nothing was changed.")
        return
    reason = f"proposed by the ops agent ({cause}), confirmed by {by}"
    for entry in entries:
        if action == "replay":
            job_id = _with_database(partial(_replay, entry, by))
            typer.echo(f"Entry {entry} is queued again as job {job_id}.")
        else:
            _with_database(partial(_discard, entry, by, reason))
            typer.echo(f"Entry {entry} is discarded.")


async def _replay(entry: int, by: str, engine: AsyncEngine) -> int:
    return await dlq.replay(engine, entry, by)


async def _discard(entry: int, by: str, reason: str, engine: AsyncEngine) -> None:
    await dlq.discard(engine, entry, by, reason)


@listings_app.command("recheck")
def listings_recheck() -> None:
    """Check every deal's WordPress copy again and send the verdicts, such as after an upgrade."""
    settings = WorkerSettings()
    count = _with_database(
        lambda engine: recheck_listings(engine, model_reviews=settings.llm_enabled)
    )
    waits = " The AI worker reads them next." if settings.llm_enabled else ""
    typer.echo(
        f"{count} deals are checked again; their verdicts are on the way to WordPress.{waits}"
    )


@subscriptions_app.command("renew")
def subscriptions_renew() -> None:
    """Renew the Microsoft Lists subscription now, or create it if there is none."""
    expires = _with_systems(lambda runner: runner.subscription.ensure(renew_now=True))
    typer.echo(f"The Microsoft Lists subscription expires on {expires:%Y-%m-%d %H:%M} UTC.")


@dlq_app.command("list")
def dlq_list() -> None:
    """Show the open entries, oldest first."""
    entries = _with_database(dlq.list_entries)
    for entry in entries:
        origin = "job" if entry.job_id else "write"
        typer.echo(f"{entry.id}  {entry.created_at:%Y-%m-%d %H:%M}  {origin}  {entry.error[:100]}")
    if not entries:
        typer.echo("The dead-letter queue is empty.")


@dlq_app.command("show")
def dlq_show(entry_id: EntryId) -> None:
    """Show everything known about one entry."""
    entry = _with_database(lambda engine: dlq.get_entry(engine, entry_id))
    typer.echo(json.dumps(entry._asdict(), indent=2, default=str))


@dlq_app.command("replay")
def dlq_replay(entry_id: EntryId, by: By) -> None:
    """Try again, using the deal's current values."""
    job_id = _with_database(lambda engine: dlq.replay(engine, entry_id, by))
    typer.echo(f"Entry {entry_id} is queued again as job {job_id}.")


@dlq_app.command("discard")
def dlq_discard(
    entry_id: EntryId,
    by: By,
    reason: Annotated[str, typer.Option(help="Why this can be dropped.")],
) -> None:
    """Close an entry without trying again."""
    _with_database(lambda engine: dlq.discard(engine, entry_id, by, reason))
    typer.echo(f"Entry {entry_id} is discarded.")


def _with_systems[T](work: Callable[[Runner], Awaitable[T]]) -> T:
    # Standard output is for the answer. Looked up for each logger, in case sys.stderr is replaced.
    structlog.configure(logger_factory=lambda *_: structlog.PrintLogger(sys.stderr))

    async def run(engine: AsyncEngine) -> T:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as http:
            return await work(Runner(WorkerSettings(), engine, http))

    return _with_database(run)


def _with_database[T](work: Callable[[AsyncEngine], Awaitable[T]]) -> T:
    async def run() -> T:
        engine = create_async_engine(DatabaseSettings().database_url)
        try:
            return await work(engine)
        finally:
            await engine.dispose()

    try:
        return asyncio.run(run())
    except (
        dlq.DlqError,
        AlreadyRunningError,
        CallError,
        ProposalError,
        UnreadableError,
        chaos.ChaosError,
        httpx.HTTPError,
    ) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error
