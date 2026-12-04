"""FastAPI HTTP entrypoint: Streamable HTTP MCP (/mcp), governance REST API, client releases, and web UI."""

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from mcp.server import MCPServer
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from memory import VERSION, api, tools
from memory.auth import Identify, Refused, gate
from memory.db import database_ready
from memory.releases import router as release_router

WEB = Path(__file__).resolve().parent / "web"


class PersonalToken:
    """Every MCP request must carry a valid personal or operator Bearer token."""

    def __init__(self, app: ASGIApp, identify: Identify):
        self.app = app
        self.identify = identify

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            if scope["path"].rstrip("/") in {"/docs", "/redoc", "/openapi.json"}:
                await JSONResponse({"detail": "未找到"}, status_code=404)(scope, receive, send)
                return
            try:
                who = await run_in_threadpool(self.identify, Headers(scope=scope).get("authorization"))
            except SQLAlchemyError:
                await JSONResponse({"detail": "数据库暂时连不上，稍后再试"}, status_code=503)(scope, receive, send)
                return
            if who is None:
                response = JSONResponse(
                    {"detail": "需要有效的个人令牌"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class ApiBodyLimit:
    """Bound the wire body before JSON parsing, including streamed uploads."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "").rstrip("/")
        if scope["type"] != "http" or not (path == "/api" or path.startswith("/api/")):
            await self.app(scope, receive, send)
            return
        limit = 256 * 1024 if path == "/api/hooks/events" else 2 * 1024 * 1024
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > limit:
                await JSONResponse({"detail": "请求体超过大小限制"}, status_code=413)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body"):
                break

        async def replay():
            nonlocal body
            if body is None:
                return await receive()
            data, body = bytes(body), None
            return {"type": "http.request", "body": data, "more_body": False}

        await self.app(scope, replay, send)


class Fresh(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app() -> FastAPI:
    token = os.environ.get("AIPM_MEMORY_TOKEN", "")
    user = os.environ.get("AIPM_MEMORY_ACTOR", "local-dev").strip()
    identify = gate(token, user)
    server = MCPServer("aipm-memory", version=VERSION, instructions=tools.INSTRUCTIONS, subscriptions=False)
    tools.register(server, identify)
    mcp_app = server.streamable_http_app(stateless_http=True, json_response=True)
    mcp_app.add_middleware(PersonalToken, identify=identify)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not token.strip() or not user:
            raise RuntimeError("Set AIPM_MEMORY_TOKEN and a nonempty AIPM_MEMORY_ACTOR before starting")
        async with server.session_manager.run():
            yield

    app = FastAPI(title="AIPM-MEMORY 技能培养与打点服务", version=VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(ApiBodyLimit)

    @app.exception_handler(Refused)
    async def refused(_: Request, refusal: Refused) -> JSONResponse:
        return JSONResponse({"detail": str(refusal)}, status_code=refusal.status)

    @app.exception_handler(OperationalError)
    async def database_down(_: Request, __: OperationalError) -> JSONResponse:
        return JSONResponse({"detail": "数据库暂时连不上，稍后再试"}, status_code=503)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"service": "aipm-memory", "version": VERSION, "status": "ok"}

    @app.get("/ready")
    def readiness() -> JSONResponse:
        ready = database_ready()
        return JSONResponse(
            {"database": "ready" if ready else "unavailable"},
            status_code=200 if ready else 503,
        )

    @app.get("/", include_in_schema=False)
    def workspace() -> FileResponse:
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    app.include_router(release_router)
    app.include_router(api.build(identify))
    app.mount("/web", Fresh(directory=WEB), name="web")
    # Mount last so /mcp keeps its exact SDK route without redirects.
    app.mount("/", mcp_app)
    return app


app = create_app()
