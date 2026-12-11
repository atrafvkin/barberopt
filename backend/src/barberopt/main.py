import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from starlette.exceptions import HTTPException
from starlette.middleware.base import RequestResponseEndpoint

from barberopt.auth.api import accounts_router, auth_router
from barberopt.auth.dependencies import API_PREFIX
from barberopt.auth.security import LoginLimiter, password_hasher
from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.errors import APIError, error_response
from barberopt.finance.accrual_api import router as finance_accrual_router
from barberopt.finance.mutation_api import router as finance_mutation_router
from barberopt.finance.read_api import router as finance_read_router
from barberopt.integrations.dikidi_control.api import router as dikidi_control_router
from barberopt.inventory.camouflage_procedure_api import (
    router as camouflage_procedure_router,
)
from barberopt.inventory.camouflage_stock_api import router as camouflage_stock_router
from barberopt.inventory.catalog_api import router as inventory_catalog_router
from barberopt.inventory.operations_api import router as inventory_operations_router
from barberopt.organizations.api import router as organizations_router
from barberopt.scheduling.api import router as scheduling_router
from barberopt.scheduling.report_api import router as workday_report_router
from barberopt.scheduling.workday_api import router as workday_router
from barberopt.scheduling.workday_inventory_api import (
    router as workday_inventory_router,
)

logger = logging.getLogger("uvicorn.error").getChild("barberopt")
mutation_methods = {"POST", "PUT", "PATCH", "DELETE"}


def create_app(settings: Settings | None = None) -> FastAPI:
    active_settings = settings or Settings()
    engine = create_database_engine(active_settings.database_url.get_secret_value())
    migration_path = Path(__file__).with_name("migrations")
    expected_heads = set(ScriptDirectory(str(migration_path)).get_heads())

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(
        title="БАРБЕРОПТ",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json" if active_settings.environment == "local" else None,
    )
    app.state.settings = active_settings
    app.state.session_factory = sessionmaker(engine, expire_on_commit=False)
    app.state.login_limiter = LoginLimiter()
    app.state.dummy_password_hash = password_hasher.hash(token_urlsafe(32))

    @app.middleware("http")
    async def request_boundary(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        started = monotonic()
        if request.method in mutation_methods and (
            request.headers.get("X-Barberopt-Request") != "1"
            or request.headers.get("Sec-Fetch-Site") not in {None, "same-origin"}
        ):
            response = error_response(403, "request_origin", "запрос отклонён")
        else:
            try:
                response = await call_next(request)
            except Exception:  # noqa: BLE001
                # Avoid forwarding exception values or stack traces to the server log.
                logger.error("request_failed")
                response = error_response(500, "internal_error", "ошибка приложения")

        response.headers["Cache-Control"] = "no-store"
        route = getattr(request.scope.get("route"), "path", "unmatched")
        logger.info(
            "route=%s status=%s duration_ms=%s",
            route,
            response.status_code,
            round((monotonic() - started) * 1000),
        )
        return response

    @app.exception_handler(APIError)
    async def handle_api_error(_: Request, error: APIError) -> Response:
        return error_response(
            error.status, error.code, error.message, details=error.details
        )

    @app.exception_handler(RequestValidationError)
    async def handle_invalid_request(
        _: Request, __: RequestValidationError
    ) -> Response:
        return error_response(422, "invalid_request", "проверьте поля запроса")

    @app.exception_handler(HTTPException)
    async def handle_http_error(_: Request, error: HTTPException) -> Response:
        return error_response(error.status_code, "http_error", "запрос недоступен")

    @app.exception_handler(SQLAlchemyError)
    async def handle_database_error(_: Request, __: SQLAlchemyError) -> Response:
        logger.error("database_error")
        return error_response(503, "database_unavailable", "база данных недоступна")

    router = APIRouter(prefix=API_PREFIX)

    @router.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/readiness")
    def readiness() -> dict[str, str]:
        try:
            with engine.connect() as connection:
                heads = set(MigrationContext.configure(connection).get_current_heads())
        except SQLAlchemyError:
            raise APIError(
                503, "database_unavailable", "база данных недоступна"
            ) from None
        if not expected_heads or heads != expected_heads:
            raise APIError(503, "schema_unavailable", "схема базы данных не готова")
        return {"status": "ready"}

    for module_router in (
        auth_router,
        accounts_router,
        organizations_router,
        scheduling_router,
        workday_router,
        workday_report_router,
        workday_inventory_router,
        finance_mutation_router,
        finance_accrual_router,
        finance_read_router,
        dikidi_control_router,
        inventory_catalog_router,
        inventory_operations_router,
        camouflage_stock_router,
        camouflage_procedure_router,
    ):
        router.include_router(module_router)
    app.include_router(router)
    return app
