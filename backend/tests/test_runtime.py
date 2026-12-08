import logging
import socket
from secrets import token_urlsafe

import pytest
from alembic import command
from alembic.config import Config
from conftest import ALEMBIC_INI
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from barberopt.auth.security import LoginLimiter
from barberopt.config import Settings
from barberopt.main import create_app


def test_readiness_tracks_reproducible_migration_heads(
    bare_postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BARBEROPT_DATABASE_URL", bare_postgres_url)
    config = Config(ALEMBIC_INI)
    settings = Settings(database_url=bare_postgres_url, environment="local")
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/health").json() == {"status": "ok"}
        not_ready = client.get("/api/v1/readiness")
        assert not_ready.status_code == 503
        assert not_ready.json()["error"]["code"] == "schema_unavailable"

        command.upgrade(config, "head")
        assert client.get("/api/v1/readiness").json() == {"status": "ready"}

        command.downgrade(config, "base")
        assert client.get("/api/v1/readiness").status_code == 503

        command.upgrade(config, "head")
        assert client.get("/api/v1/readiness").status_code == 200


def test_database_unavailable_does_not_change_liveness(bare_postgres_url: str) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        url = make_url(bare_postgres_url).set(port=unused.getsockname()[1])
        settings = Settings(
            database_url=url.render_as_string(hide_password=False), environment="local"
        )
        with TestClient(create_app(settings)) as client:
            assert client.get("/api/v1/health").status_code == 200
            failed = client.get("/api/v1/readiness")
            assert failed.status_code == 503
            assert failed.json()["error"]["code"] == "database_unavailable"


def test_invalid_db_config_hides_input() -> None:
    with pytest.raises(ValueError) as rejected:
        Settings(database_url="unexpected-private-value")
    assert "unexpected-private-value" not in str(rejected.value)


def test_login_rate_limit_has_per_peer_scope() -> None:
    limiter = LoginLimiter(attempts=2)
    assert limiter.allow("127.0.0.1")
    assert limiter.allow("127.0.0.1")
    assert not limiter.allow("127.0.0.1")
    assert limiter.allow("127.0.0.2")


def test_request_logs_exclude_input_and_query(
    postgres_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.error.barberopt")
    marker = token_urlsafe(24)
    settings = Settings(database_url=postgres_url, environment="local")
    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/api/v1/auth/login",
            params={"probe": marker},
            json={"email": "invalid", "password": marker},
            headers={"X-Barberopt-Request": "1"},
        )
    assert response.status_code == 422
    assert "status=422" in caplog.text
    if marker in caplog.text or marker in response.text:
        pytest.fail("a synthetic request secret appeared in diagnostics")
