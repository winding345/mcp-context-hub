from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from app import __version__
from app.api import build_api_router
from app.config import Settings, settings as default_settings
from app.database import DatabaseManager
from app.mcp_server import MCPHandler, TOOLS_SPEC
from app.search import InMemorySearchIndex
from app.worker import BackgroundWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mcp_context_hub")

WEB_INDEX = Path(__file__).resolve().parent.parent / "web" / "index.html"


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    cfg = custom_settings or default_settings

    # Note: Do not create directories on import; defer to lifespan startup
    db_manager = DatabaseManager(cfg.database_url)
    search_index = InMemorySearchIndex()
    worker = BackgroundWorker(cfg, db_manager, search_index)
    mcp_handler = MCPHandler(db_manager, search_index, worker)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.ensure_sqlite_dir()
        db_manager.init_db()
        count = search_index.rebuild(db_manager)
        worker.start()
        logger.info("MCP Context Hub v%s ready (%s) - %d active assets indexed.", __version__, cfg.db_dialect, count)
        try:
            yield
        finally:
            worker.stop()

    app = FastAPI(title="MCP Context Hub", version=__version__, lifespan=lifespan)

    # Register auth middleware FIRST so CORSMiddleware added after becomes outermost
    if cfg.api_token:
        expected_auth_bytes = f"Bearer {cfg.api_token}".encode("utf-8")

        @app.middleware("http")
        async def auth_middleware(request: Request, call_next):
            if request.method == "OPTIONS":
                return await call_next(request)
            path = request.url.path
            if path.startswith("/api") or path.startswith("/mcp"):
                auth = request.headers.get("Authorization", "")
                if not hmac.compare_digest(auth.encode("utf-8"), expected_auth_bytes):
                    return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
            return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins or ["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.state.settings = cfg
    app.state.db_manager = db_manager
    app.state.search_index = search_index
    app.state.worker = worker
    app.state.mcp_handler = mcp_handler

    app.include_router(build_api_router(cfg, db_manager, search_index, worker, mcp_handler))

    # ----------------- MCP Streamable HTTP Endpoint -----------------
    @app.get("/mcp")
    async def mcp_info(request: Request):
        accept = request.headers.get("accept", "").lower()
        # Per MCP 2025-03-26 Streamable HTTP spec, return 405 if client probes SSE stream
        if "text/event-stream" in accept:
            return Response(status_code=405, headers={"Allow": "POST"})
        return {
            "name": "mcp-context-hub",
            "version": __version__,
            "transport": "streamable-http",
            "tools": [t["name"] for t in TOOLS_SPEC],
        }

    @app.delete("/mcp")
    async def mcp_delete():
        return Response(status_code=405, headers={"Allow": "POST"})

    @app.post("/mcp")
    async def mcp_rpc(request: Request):
        try:
            payload: Any = await request.json()
        except Exception:
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            )

        if not isinstance(payload, (dict, list)):
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
            )

        resp = mcp_handler.handle_payload(payload)
        if resp is None:
            return Response(status_code=202)
        return JSONResponse(content=resp)

    @app.get("/health")
    async def health():
        return {"status": "ok", "version": __version__, "db": cfg.db_dialect}

    @app.get("/", response_class=HTMLResponse)
    async def dashboard():
        if WEB_INDEX.exists():
            return HTMLResponse(WEB_INDEX.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>MCP Context Hub</h1><p>Dashboard file web/index.html not found.</p>", status_code=404)

    return app


app = create_app()
