"""The `concord` command."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Annotated

import typer
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from concord import dlq
from concord.logs import configure_logging
from concord.settings import DatabaseSettings, WorkerSettings
from concord.worker.runner import run_worker

app = typer.Typer(no_args_is_help=True, pretty_exceptions_show_locals=False)
dlq_app = typer.Typer(no_args_is_help=True, help="Work that failed and needs a decision.")
app.add_typer(dlq_app, name="dlq")

EntryId = Annotated[int, typer.Argument(help="The number shown by `concord dlq list`.")]
By = Annotated[str, typer.Option(help="Your name, for the audit log.")]


@app.callback()
def main() -> None:
    """Keeps property deals consistent across the CRM, Microsoft Lists and WordPress."""


@app.command()
def worker() -> None:
    """Process jobs and deliver writes until stopped."""
    configure_logging()
    asyncio.run(run_worker(WorkerSettings()))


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


def _with_database[T](work: Callable[[AsyncEngine], Awaitable[T]]) -> T:
    async def run() -> T:
        engine = create_async_engine(DatabaseSettings().database_url)
        try:
            return await work(engine)
        finally:
            await engine.dispose()

    try:
        return asyncio.run(run())
    except dlq.DlqError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error
