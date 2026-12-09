from fastapi.responses import JSONResponse


class APIError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: dict | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def error_response(
    status: int, code: str, message: str, *, details: dict | None = None
) -> JSONResponse:
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return JSONResponse(
        status_code=status,
        content={"error": error},
        headers={"Cache-Control": "no-store"},
    )


def unauthorized() -> APIError:
    return APIError(401, "unauthenticated", "требуется вход")
