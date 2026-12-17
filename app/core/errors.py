import logging
from uuid import uuid4

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.core.i18n import error_message, resolve_locale

logger = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, object] | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers
        # 문구에 들어가는 값. 영어·일본어 문구(app.core.i18n.ERROR_TEMPLATES)를 만들 때 쓴다.
        self.params = params


def _error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
    params: dict[str, object] | None = None,
) -> JSONResponse:
    locale = resolve_locale(request)
    message = error_message(code, message, locale, params)
    request_id = request.headers.get("X-Request-ID") or str(uuid4())
    if request.method == "POST" and request.url.path == "/v1/photos":
        logger.warning(
            "Photo registration failed: status=%s code=%s request_id=%r",
            status_code,
            code,
            request_id[:128],
        )
    return JSONResponse(
        status_code=status_code,
        content={
            "data": None,
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id,
            },
        },
        headers={**(headers or {}), "X-Request-ID": request_id, "Content-Language": locale},
    )


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return _error_response(
        request,
        status_code=exc.status_code,
        code=exc.code,
        message=exc.message,
        headers=exc.headers,
        params=exc.params,
    )


async def request_validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    del exc
    return _error_response(
        request,
        status_code=422,
        code="VALIDATION_ERROR",
        message="요청값이 올바르지 않습니다.",
    )


async def infrastructure_error_handler(request: Request, exc: Exception) -> JSONResponse:
    del exc
    return _error_response(
        request,
        status_code=503,
        code="SERVICE_UNAVAILABLE",
        message="일시적으로 서비스를 이용할 수 없습니다.",
    )
