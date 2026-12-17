"""HubSpot's error format, shared by every failing response."""

from typing import Any
from uuid import uuid4

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from simulators.crm_sim.store import Problem


def _error(status: int, message: str, category: str, **extra: Any) -> JSONResponse:
    body = {"status": "error", "message": message, "correlationId": str(uuid4())}
    return JSONResponse(body | {"category": category} | extra, status_code=status)


class HubSpotErrors:
    def unauthorized(self) -> Response:
        return _error(401, "Authentication credentials not found.", "INVALID_AUTHENTICATION")

    def throttled(self, retry_after: float) -> Response:
        # No Retry-After: HubSpot doesn't document one for this error.
        message = "You have reached your secondly limit."
        return _error(429, message, "RATE_LIMITS", errorType="RATE_LIMIT", policyName="SECONDLY")

    def failure(self, status: int) -> Response:
        return _error(status, "The request could not be completed.", "INTERNAL_ERROR")

    def invalid(self, message: str) -> Response:
        return _error(400, f"Invalid input JSON: {message}", "VALIDATION_ERROR")

    def cost(self, request: Request) -> int:
        return 1


def not_found(deal_id: str) -> Response:
    return _error(404, f"No deal found for {deal_id}", "OBJECT_NOT_FOUND")


def validation_failed(problems: list[Problem]) -> Response:
    errors = [
        {
            "message": problem.message,
            "code": problem.code,
            "context": {"propertyName": [problem.property_name]},
        }
        for problem in problems
    ]
    message = "Property values were not valid: " + "; ".join(p.message for p in problems)
    return _error(400, message, "VALIDATION_ERROR", errors=errors)
