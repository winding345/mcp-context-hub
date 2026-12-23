from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select

from app import __version__
from app.api import build_api_router, build_script_download_response, get_principal
from app.auth import OPEN_PRINCIPAL, authenticate_bearer
from app.config import Settings, settings as default_settings
from app.database import DatabaseManager, Script
from app.mcp_server import MCPHandler, TOOLS_SPEC
from app.search import InMemorySearchIndex
from app.worker import BackgroundWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mcp_context_hub")

WEB_INDEX = Path(__file__).resolve().parent.parent / "web" / "index.html"


def _extract_scoped_ns(request: Request) -> str | None:
    raw = request.query_params.get("ns") or request.headers.get("X-Context-Namespace")
    if raw and raw.strip():
        return raw.strip()[:64]
    return None


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    cfg = custom_settings or default_settings

    db_manager = DatabaseManager(cfg.database_url)
    search_index = InMemorySearchIndex()
    worker = BackgroundWorker(cfg, db_manager, search_index)
    mcp_handler = MCPHandler(cfg, db_manager, search_index, worker)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.ensure_sqlite_dir()
        db_manager.init_db()
        count = search_index.rebuild(db_manager)
        worker.start()
        logger.info(
            "MCP Context Hub v%s ready (%s) - %d active assets indexed.",
            __version__,
            cfg.db_dialect,
            count,
        )
        try:
            yield
        finally:
            worker.stop()

    app = FastAPI(title="MCP Context Hub", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        if request.method == "OPTIONS":
            return await call_next(request)
        path = request.url.path
        protected = (
            path.startswith("/api")
            or path == "/mcp"
            or path.startswith("/mcp/")
            or path.startswith("/scripts/")
        )
        if protected:
            auth = request.headers.get("Authorization", "")
            principal = authenticate_bearer(cfg, db_manager, auth)
            if principal is None:
                return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
            request.state.principal = principal
        else:
            request.state.principal = OPEN_PRINCIPAL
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

    # ----------------- Short Script Download Route -----------------
    @app.get("/scripts/{namespace}/{name}")
    async def download_script_by_name(namespace: str, name: str, request: Request):
        principal = get_principal(request)
        if not principal.can_read(namespace):
            raise HTTPException(
                status_code=403, detail=f"Read access denied for namespace '{namespace}'."
            )
        with db_manager.session() as db:
            script = db.execute(
                select(Script).where(Script.namespace == namespace, Script.name == name)
            ).scalar_one_or_none()
        if not script:
            raise HTTPException(status_code=404, detail="Script not found")
        return build_script_download_response(script, request)

    # ----------------- MCP Streamable HTTP Endpoint -----------------
    @app.get("/mcp")
    async def mcp_info(request: Request):
        principal = get_principal(request)
        scoped_ns = _extract_scoped_ns(request)
        if scoped_ns and not principal.can_read(scoped_ns):
            return JSONResponse(
                status_code=403,
                content={"detail": f"Access denied for namespace '{scoped_ns}'."},
            )
        accept = request.headers.get("accept", "").lower()
        if "text/event-stream" in accept:
            return Response(status_code=405, headers={"Allow": "POST"})
        return {
            "name": "mcp-context-hub",
            "version": __version__,
            "transport": "streamable-http",
            "namespace": scoped_ns,
            "tools": [t["name"] for t in TOOLS_SPEC],
        }

    @app.delete("/mcp")
    async def mcp_delete():
        return Response(status_code=405, headers={"Allow": "POST"})

    @app.post("/mcp")
    async def mcp_rpc(request: Request):
        principal = get_principal(request)
        scoped_ns = _extract_scoped_ns(request)
        if scoped_ns and not (principal.can_read(scoped_ns) or principal.can_write(scoped_ns)):
            return JSONResponse(
                status_code=403,
                content={"detail": f"Access denied for namespace '{scoped_ns}'."},
            )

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

        resp = mcp_handler.handle_payload(payload, principal=principal, scoped_ns=scoped_ns)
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
