"""The HTTP interface.

Every handler is ``async def``, and that is a rule, not a style. FastAPI runs plain functions on other
threads, and the control loop relies on being alone on its thread. A test keeps it that way.
"""

# No "from __future__ import annotations" here. It would turn the access rules in the signatures below
# into text that FastAPI cannot resolve, and it would then serve the routes without them.

import math
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..commitlog import LogFailed
from ..ds.bucket import TokenBucket
from ..types import Batch, NotAllowed
from .auth import Principal, Role, Tokens
from .mcp import build as build_mcp
from .mcp import dispatch
from .metrics import exposition
from .runtime import Busy, Runtime
from .view import trust_table

if TYPE_CHECKING:
    from .demo import Demo

Background = Callable[[], AbstractAsyncContextManager[None]]

STATIC = Path(__file__).parent / "static"
READERS = (Role.VIEWER, Role.AGENT, Role.OPERATOR)
# The dashboard runs only its own code and talks only to its own server.
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


@dataclass(frozen=True, slots=True)
class Limits:
    points_per_second: float = 20_000  # per token
    burst: float = 100_000
    requests_per_second: float = 20  # per token, whatever it asks for
    request_burst: float = 100
    body_bytes: int = 4 * 1024 * 1024


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool


class BodyLimit:
    """Stops reading a request once it is too long, whatever its Content-Length claimed."""

    def __init__(self, app: ASGIApp, limit: int) -> None:
        self.app, self.limit = app, limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        seen = 0

        async def counted() -> Message:
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > self.limit:
                raise HTTPException(413, f"a request may hold at most {self.limit} bytes")
            return message

        await self.app(scope, counted, send)


class Dashboard(StaticFiles):
    def file_response(self, *args: Any, **kw: Any) -> Response:
        response = super().file_response(*args, **kw)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-cache"  # always ask whether it changed
        return response


def create_app(
    runtime: Runtime,
    tokens: Tokens,
    *,
    limits: Limits | None = None,
    demo: "Demo | None" = None,
    around: Sequence[Background] = (),  # started before the control loop, stopped after it
    beside: Sequence[Background] = (),  # started after it, stopped before it
) -> FastAPI:
    limits = limits or Limits()
    points: dict[str, TokenBucket] = {}
    requests: dict[str, TokenBucket] = {}

    def principal(headers: Mapping[str, str], allowed: tuple[Role, ...]) -> Principal:
        """Every door except the ones for probes leads through here."""
        who = tokens.find(headers.get("authorization"))
        if who is None:
            raise HTTPException(401, "a valid bearer token is needed", {"WWW-Authenticate": "Bearer"})
        # All of them are answered by the thread that also watches production.
        bucket = requests.setdefault(who.name, TokenBucket(limits.requests_per_second, limits.request_burst))
        if (wait := bucket.take(1, runtime.clock())) > 0:
            raise HTTPException(
                429, "too many requests with this token", {"Retry-After": str(math.ceil(wait))}
            )
        if who.role not in allowed:
            raise HTTPException(403, f"a token with the role '{who.role}' cannot do this")
        return who

    def needs(*allowed: Role) -> Any:
        async def check(request: Request) -> Principal:
            return principal(request.headers, allowed)

        return Depends(check)

    mcp_app, mcp_sessions = build_mcp(runtime)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for start in around:
                await stack.enter_async_context(start())
            await stack.enter_async_context(runtime.running())
            await stack.enter_async_context(mcp_sessions.run())
            for start in (*beside, *([demo.running] if demo else [])):
                await stack.enter_async_context(start())
            yield

    app = FastAPI(title="Quaymaster", version="1", lifespan=lifespan, docs_url="/docs", redoc_url=None)
    app.add_middleware(BodyLimit, limit=limits.body_bytes)

    @app.exception_handler(NotAllowed)
    async def _not_allowed(_: Request, error: NotAllowed) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, 409)

    @app.exception_handler(Busy)
    async def _busy(_: Request, __: Busy) -> JSONResponse:
        return JSONResponse({"detail": "too much is waiting; keep this and retry"}, 503, {"Retry-After": "5"})

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, error: RequestValidationError) -> JSONResponse:
        # FastAPI's own answer repeats the whole input, which here may be megabytes of telemetry.
        problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()[:5]]
        return JSONResponse({"detail": problems}, 422)

    @app.exception_handler(LogFailed)
    @app.exception_handler(OSError)
    async def _disk(_: Request, __: Exception) -> JSONResponse:
        return JSONResponse({"detail": "this could not be stored safely, so it was not accepted"}, 503)

    # ------------------------------------------------------------------ telemetry in

    @app.post("/v1/telemetry", status_code=202)
    async def telemetry(batch: Batch, who: Annotated[Principal, needs(Role.INGEST)]) -> dict[str, int]:
        if batch.ts > runtime.now() + runtime.loop.cfg.detector.interval:
            # Time only moves forward here. One such message, and everything that is true now is history.
            raise HTTPException(422, "this lies in the future; ts is in seconds since 1970, in UTC")
        bucket = points.setdefault(who.name, TokenBucket(limits.points_per_second, limits.burst))
        wait = bucket.take(batch.cost, runtime.clock())
        if wait > 0:
            raise HTTPException(429, "over this token's rate", {"Retry-After": str(math.ceil(wait))})
        return {"offset": await runtime.submit(batch)}

    # ------------------------------------------------------------------ looking

    @app.get("/v1/state")
    async def state(_: Annotated[Principal, needs(*READERS)]) -> dict[str, Any]:
        return runtime.view()

    @app.get("/v1/events")
    async def events(_: Annotated[Principal, needs(*READERS)]) -> StreamingResponse:
        async def frames() -> AsyncIterator[str]:
            async with aclosing(runtime.watch()) as stream:
                async for frame in stream:
                    yield f"data: {frame}\n\n"

        headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        return StreamingResponse(frames(), media_type="text/event-stream", headers=headers)

    @app.get("/v1/trust")
    async def trust(_: Annotated[Principal, needs(*READERS)]) -> list[dict[str, Any]]:
        return trust_table(runtime.loop)

    @app.get("/v1/me")
    async def me(who: Annotated[Principal, needs(*Role)]) -> dict[str, str]:
        return {"name": who.name, "role": who.role}

    # ------------------------------------------------------------------ agents and people

    @app.post("/v1/tools/{name}")
    async def tool(name: str, args: dict[str, Any], who: Annotated[Principal, needs(Role.AGENT)]) -> Any:
        """The MCP tools for agents that would rather speak plain HTTP."""
        answer = dispatch(runtime.loop, who, name, args)
        runtime.publish()
        if answer.is_error:
            raise HTTPException(422, answer.content)
        return answer.content

    @app.post("/v1/actions/{action}/decision")
    async def decide(
        action: str, decision: Decision, who: Annotated[Principal, needs(Role.OPERATOR)]
    ) -> dict[str, Any]:
        try:
            return runtime.loop.decide(action, who.name, decision.approve).as_dict()
        finally:
            runtime.publish()  # also when it has to be asked again: the page must show the new reasons

    # ------------------------------------------------------------------ the audit log

    @app.get("/v1/audit")
    async def audit(
        _: Annotated[Principal, needs(*READERS)],
        start: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    ) -> dict[str, Any]:
        """Entries exactly as they were hashed, so that anyone can check them."""
        log = runtime.loop.store.merkle
        entries = runtime.loop.store.audit_raw(start, limit)
        return {"size": len(log), "root": log.root().hex(), "entries": entries}

    @app.get("/v1/audit/inclusion/{index}")
    async def inclusion(index: int, _: Annotated[Principal, needs(*READERS)]) -> dict[str, Any]:
        log = runtime.loop.store.merkle
        path = _proof(log.inclusion, index)
        return {"index": index, "size": len(log), "root": log.root().hex(), "path": path}

    @app.get("/v1/audit/consistency")
    async def consistency(old: int, _: Annotated[Principal, needs(*READERS)]) -> dict[str, Any]:
        log = runtime.loop.store.merkle
        path = _proof(log.consistency, old)
        return {"old": old, "old_root": log.root(old).hex(), "size": len(log), "root": log.root().hex(),
                "path": path}  # fmt: skip

    # ------------------------------------------------------------------ operations

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        problem = runtime.problem()
        return JSONResponse({"ready": not problem, "problem": problem}, 503 if problem else 200)

    @app.get("/metrics")
    async def metrics() -> PlainTextResponse:
        """Totals only, no names, so that it can be scraped without a token."""
        return PlainTextResponse(exposition(runtime), media_type="text/plain; version=0.0.4")

    if demo:
        demo.add_routes(app, needs(Role.OPERATOR))

    app.mount("/mcp", _with_principal(mcp_app, lambda h: principal(h, (Role.AGENT,))))
    app.mount("/", Dashboard(directory=STATIC, html=True, check_dir=False))
    return app


def _proof(make: Callable[[int], list[bytes]], position: int) -> list[str]:
    try:
        return [h.hex() for h in make(position)]
    except IndexError as error:
        raise HTTPException(404, f"the log has no position {position}") from error


def _with_principal(app: ASGIApp, check: Callable[[Mapping[str, str]], Principal]) -> ASGIApp:
    """Mounted apps do not see FastAPI's dependencies, so the token is checked on the way in."""

    async def guarded(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope.setdefault("state", {})["principal"] = check(Request(scope).headers)
        await app(scope, receive, send)

    return guarded
