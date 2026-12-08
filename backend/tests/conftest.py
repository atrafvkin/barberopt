import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from barberopt.db import create_database_engine

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


class TestDatabaseURL(str):
    __test__ = False

    def __repr__(self) -> str:
        return "<isolated PostgreSQL test DSN>"


@pytest.fixture
def bare_postgres_url() -> Iterator[str]:
    value = os.environ.get("BARBEROPT_TEST_DATABASE_URL")
    if not value:
        pytest.fail(
            "set BARBEROPT_TEST_DATABASE_URL to a dedicated local test database"
        )
    target = make_url(value)
    if (
        target.drivername != "postgresql+psycopg"
        or target.host not in {"127.0.0.1", "localhost", "::1"}
        or not target.database
        or not target.database.endswith("_test")
        or target.query
    ):
        pytest.fail("the test database must be on loopback with a name ending in _test")

    engine = create_database_engine(value)
    schema = f"barberopt_test_{uuid4().hex}"
    try:
        with engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        isolated = target.set(query={"options": f"-c search_path={schema}"})
        try:
            yield TestDatabaseURL(isolated.render_as_string(hide_password=False))
        finally:
            with engine.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True, if_exists=True))
    finally:
        engine.dispose()


@pytest.fixture
def postgres_url(bare_postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("BARBEROPT_DATABASE_URL", bare_postgres_url)
    command.upgrade(Config(ALEMBIC_INI), "head")
    return bare_postgres_url


@pytest.fixture
def session_factory(postgres_url: str) -> Iterator[sessionmaker[Session]]:
    engine = create_database_engine(postgres_url)
    try:
        yield sessionmaker(engine, expire_on_commit=False)
    finally:
        engine.dispose()
