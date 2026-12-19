import os
from collections.abc import AsyncIterator, Iterator
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from dotenv import dotenv_values
from sqlalchemy import URL, Connection, Engine, create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from concord.settings import DatabaseSettings
from tests.stack import Stack
from tests.world import World, create_world, wipe


@pytest.fixture(scope="session")
def database_url() -> Iterator[URL]:
    """An empty throwaway database, so tests never touch local development data."""
    configured = DatabaseSettings().database_url
    name = f"concord_test_{uuid4().hex}"
    # Pinged before use: a chaos test restarts Postgres, which ends the connection kept for later.
    admin = create_engine(configured, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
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
    engine = create_engine(database_url, pool_pre_ping=True)  # outlives a restart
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


@pytest.fixture
def stack() -> Iterator[Stack]:
    def client(port_variable: str, default: str, token: str = "") -> httpx.Client:
        return httpx.Client(
            # WordPress redirects every host name except the one it was installed with.
            base_url=f"http://localhost:{os.environ.get(port_variable, default)}",
            headers={"Authorization": f"Bearer {dotenv_values('.env')[token]}"} if token else {},
        )

    with (
        client("CRM_SIM_PORT", "8081", "CRM_API_TOKEN") as crm,
        client("LISTS_SIM_PORT", "8082", "LISTS_API_TOKEN") as lists,
        client("WORDPRESS_PORT", "8080") as website,
    ):
        yield Stack(crm, lists, website)
