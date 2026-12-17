"""Alembic entry point. Migrations always run against a live database."""

from alembic import context
from sqlalchemy import create_engine, pool

from concord.db.schema import metadata
from concord.settings import DatabaseSettings

# Tests pass the URL of a throwaway database; everyone else uses the configured one.
url = context.config.attributes.get("url") or DatabaseSettings().database_url

with create_engine(url, poolclass=pool.NullPool).connect() as connection:
    context.configure(connection=connection, target_metadata=metadata)
    with context.begin_transaction():
        context.run_migrations()
