from collections.abc import AsyncIterator, Iterator
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Connection, Engine, create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from concord.settings import DatabaseSettings
from tests.world import World, create_world, wipe


@pytest.fixture(scope="session")
def database_url() -> Iterator[URL]:
    """An empty throwaway database, so tests never touch local development data."""
    configured = DatabaseSettings().database_url
    name = f"concord_test_{uuid4().hex}"
    admin = create_engine(configured, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    try:
        yield configured.set(database=name)
    finally:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


@pytest.fixture(scope="session")
def alembic_config(database_url: URL) -> Config:
    config = Config(toml_file="pyproject.toml")
    config.attributes["url"] = database_url
    return config


@pytest.fixture(scope="session")
def engine(database_url: URL, alembic_config: Config) -> Iterator[Engine]:
    command.upgrade(alembic_config, "head")
    engine = create_engine(database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def connection(engine: Engine) -> Iterator[Connection]:
    """A connection whose changes are rolled back after the test."""
    with engine.connect() as connection:
        yield connection
        connection.rollback()


@pytest.fixture
async def world(engine: Engine) -> AsyncIterator[World]:
    """Concord, the simulators and the WordPress stand-in, sharing a freshly emptied database."""
    database = create_async_engine(engine.url, pool_size=20, max_overflow=20)
    await wipe(database)
    async with create_world(database) as world:
        yield world
    await wipe(database)
    await database.dispose()
