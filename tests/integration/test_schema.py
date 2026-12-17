"""The database itself must refuse states that would lose or duplicate work."""

import re
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, Connection, Engine, Enum, Table, func, inspect, select
from sqlalchemy.exc import IntegrityError

from concord.db.schema import deals, dlq, inbox, jobs, mappings, metadata, outbox

pytestmark = pytest.mark.integration


def insert(connection: Connection, table: Table, **values: Any) -> Any:
    key = next(iter(table.primary_key.columns))
    return connection.execute(table.insert().values(**values).returning(key)).scalar_one()


def new_deal(connection: Connection) -> UUID:
    deal_id: UUID = insert(connection, deals, deal_id=uuid4(), fields={})
    return deal_id


def new_job(connection: Connection, **changes: Any) -> int:
    values = {
        "kind": "sync_record",
        "source": "crm",
        "resource_id": "1",
        "correlation_id": uuid4(),
    }
    job_id: int = insert(connection, jobs, **(values | changes))
    return job_id


def new_write(connection: Connection, **changes: Any) -> int:
    values = {
        "target": "wordpress",
        "fields": {},
        "idempotency_key": "k",
        "correlation_id": uuid4(),
    }
    write_id: int = insert(connection, outbox, **(values | changes))
    return write_id


def test_migrations_produce_exactly_the_declared_schema(connection: Connection) -> None:
    assert compare_metadata(MigrationContext.configure(connection), metadata) == []


def test_every_check_constraint_reached_the_database(connection: Connection) -> None:
    # Alembic's comparison above ignores CHECK constraints.
    inspector = inspect(connection)
    for table in metadata.sorted_tables:
        declared = {
            f"ck_{table.name}_{str(check.name).removeprefix(f'ck_{table.name}_')}"
            for check in table.constraints
            if isinstance(check, CheckConstraint)
        }
        actual = {
            str(check["name"]): check["sqltext"]
            for check in inspector.get_check_constraints(table.name)
        }
        assert set(actual) == declared

        for column in table.columns:
            if isinstance(column.type, Enum):
                allowed = set(re.findall(r"'(\w+)'", actual[f"ck_{table.name}_{column.name}"]))
                assert allowed == set(column.type.enums)


def test_the_same_event_is_stored_once_per_source(connection: Connection) -> None:
    event = {"dedup_key": "e1", "payload": {}, "correlation_id": uuid4()}
    insert(connection, inbox, source="crm", **event)
    insert(connection, inbox, source="wordpress", **event)

    with pytest.raises(IntegrityError, match="uq_inbox_source_dedup_key"):
        insert(connection, inbox, source="crm", **event)


def test_an_external_record_belongs_to_one_deal(connection: Connection) -> None:
    insert(connection, mappings, deal_id=new_deal(connection), system="crm", external_id="7")
    other = new_deal(connection)

    with pytest.raises(IntegrityError, match="uq_mappings_system_external_id"):
        insert(connection, mappings, deal_id=other, system="crm", external_id="7")


def test_the_same_write_cannot_be_queued_twice(connection: Connection) -> None:
    new_write(connection, deal_id=new_deal(connection))

    with pytest.raises(IntegrityError, match="uq_outbox_idempotency_key"):
        new_write(connection, deal_id=new_deal(connection))


@pytest.mark.parametrize("state", ["pending", "sending"])
def test_a_record_has_one_write_waiting_and_one_in_flight(
    connection: Connection, state: str
) -> None:
    values: dict[str, Any] = {"deal_id": new_deal(connection), "state": state}
    if state == "sending":
        values |= {"claimed_by": "w1", "claimed_until": func.now()}
    new_write(connection, **values)

    with pytest.raises(IntegrityError, match=f"uq_outbox_{state}_record"):
        new_write(connection, idempotency_key="other", **values)


def test_a_record_has_one_running_job(connection: Connection) -> None:
    claim = {"state": "running", "claimed_by": "w1", "claimed_until": func.now()}
    new_job(connection, **claim)

    with pytest.raises(IntegrityError, match="uq_jobs_running_resource"):
        new_job(connection, **claim)


@pytest.mark.parametrize(
    "values",
    [
        {"state": "running"},
        {"state": "running", "claimed_by": "w1"},
        {"state": "queued", "claimed_by": "w1", "claimed_until": func.now()},
    ],
)
def test_a_job_is_claimed_exactly_while_it_runs(
    connection: Connection, values: dict[str, Any]
) -> None:
    with pytest.raises(IntegrityError, match="ck_jobs_claimed_while_running"):
        new_job(connection, **values)


def test_a_write_being_sent_always_has_an_expiring_claim(connection: Connection) -> None:
    with pytest.raises(IntegrityError, match="ck_outbox_claimed_while_sending"):
        new_write(connection, deal_id=new_deal(connection), state="sending")


def test_discarding_a_dead_letter_needs_a_reason(connection: Connection) -> None:
    entry = {"job_id": new_job(connection), "error": "422", "correlation_id": uuid4()}

    with pytest.raises(IntegrityError, match="ck_dlq_discard_needs_reason"):
        insert(connection, dlq, state="discarded", resolved_at=func.now(), **entry)


def test_a_dead_letter_points_at_what_failed(connection: Connection) -> None:
    with pytest.raises(IntegrityError, match="ck_dlq_one_origin"):
        insert(connection, dlq, error="422", correlation_id=uuid4())


def test_defaults_make_new_work_ready_to_claim(connection: Connection) -> None:
    job_id = new_job(connection)

    job = connection.execute(select(jobs).where(jobs.c.id == job_id)).one()

    assert (job.state, job.attempts) == ("queued", 0)
    assert job.run_after == job.created_at


def test_downgrade_removes_everything(engine: Engine, alembic_config: Config) -> None:
    command.downgrade(alembic_config, "base")
    try:
        assert inspect(engine).get_table_names() == ["alembic_version"]
    finally:
        command.upgrade(alembic_config, "head")
