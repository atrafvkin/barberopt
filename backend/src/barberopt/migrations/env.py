from alembic import context

from barberopt import models
from barberopt.config import Settings
from barberopt.db import create_database_engine

# Importing the registry above loads all model tables before migration inspection.
target_metadata = models.Organization.metadata


def run_migrations() -> None:
    url = Settings().database_url.get_secret_value()
    if context.is_offline_mode():
        context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
        return

    engine = create_database_engine(url)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


run_migrations()
