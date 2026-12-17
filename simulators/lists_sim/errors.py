"""Microsoft Graph's error format, shared by every failing response."""

import math
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import Request, Response
from fastapi.responses import JSONResponse


def error(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    inner = {
        "date": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S"),
        "request-id": str(uuid4()),
    }
    body = {"error": {"code": code, "message": message, "innerError": inner}}
    return JSONResponse(body, status_code=status, headers=headers)


class GraphErrors:
    def unauthorized(self) -> Response:
        return error(401, "InvalidAuthenticationToken", "Access token is empty or invalid.")

    def throttled(self, retry_after: float) -> Response:
        headers = {"Retry-After": str(math.ceil(retry_after))}
        return error(429, "TooManyRequests", "Please retry again later.", headers)

    def failure(self, status: int) -> Response:
        codes = {502: "badGateway", 503: "serviceNotAvailable", 504: "gatewayTimeout"}
        code = codes.get(status, "generalException")
        return error(status, code, "The request could not be completed.")

    def invalid(self, message: str) -> Response:
        return error(400, "invalidRequest", message)

    def cost(self, request: Request) -> int:
        """SharePoint's documented price of each kind of request, in resource units."""
        if request.method != "GET":
            return 2
        path = request.url.path
        if path.endswith("/items"):
            return 2
        if path.endswith("/delta"):
            return 1 if "token" in request.query_params else 2
        return 1


def not_found(what: str) -> Response:
    return error(404, "itemNotFound", f"{what} was not found.")
