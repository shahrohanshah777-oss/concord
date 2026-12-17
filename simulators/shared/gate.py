"""Every API request passes through here first: auth, rate limits and injected faults."""

import asyncio
import hmac
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError

from simulators.shared.courier import Courier
from simulators.shared.faults import FaultInjector, Faults
from simulators.shared.rate_limit import RollingLimit


class Vendor(Protocol):
    """How one vendor words its errors and counts requests."""

    def unauthorized(self) -> Response: ...
    def throttled(self, retry_after: float) -> Response: ...
    def failure(self, status: int) -> Response: ...
    def invalid(self, message: str) -> Response: ...
    def cost(self, request: Request) -> int: ...


class ApiError(Exception):
    """Raised by a route to answer with one of the vendor's error responses."""

    def __init__(self, response: Response) -> None:
        self.response = response


def install_gate[E, F: Faults](
    app: FastAPI,
    *,
    vendor: Vendor,
    token: str,
    faults: FaultInjector[F],
    limit: RollingLimit,
    courier: Courier[E, F],
) -> None:
    requests: deque[dict[str, Any]] = deque(maxlen=10_000)
    expected = f"Bearer {token}".encode()

    async def respond(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected):
            return vendor.unauthorized()
        wait = faults.throttled_for() or limit.take(vendor.cost(request))
        if wait:
            return vendor.throttled(wait)
        active = faults.active
        if faults.happens(active.error_rate):
            return vendor.failure(active.error_status)
        if faults.happens(active.slow_rate):
            await asyncio.sleep(active.slow_seconds)
        response = await call_next(request)
        if request.method != "GET" and faults.happens(active.lose_response_rate):
            return vendor.failure(504)
        return response

    @app.middleware("http")
    async def gate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        if path == "/healthz" or path.startswith("/_chaos"):
            return await call_next(request)
        entry = {"at": datetime.now(UTC).isoformat(), "method": request.method, "path": path}
        response = await respond(request, call_next)
        requests.append(entry | {"status": response.status_code})
        return response

    @app.exception_handler(ApiError)
    async def api_error(_: Request, error: ApiError) -> Response:
        return error.response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> Response:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
        return vendor.invalid(problems)

    control = APIRouter(prefix="/_chaos", tags=["test control, not part of the real API"])

    @control.get("")
    async def status() -> dict[str, Any]:
        return {
            "faults": faults.active.model_dump(),
            "webhooks": {
                "pending": courier.pending,
                "dropped": courier.dropped,
                "given_up": courier.given_up,
            },
        }

    @control.delete("", status_code=204)
    async def clear_faults() -> None:
        faults.clear()

    @control.get("/requests")
    async def request_log() -> list[dict[str, Any]]:
        return list(requests)

    @control.delete("/requests", status_code=204)
    async def clear_request_log() -> None:
        requests.clear()

    app.include_router(control)
