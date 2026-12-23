from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.auth import AuthPrincipal, OPEN_PRINCIPAL, generate_token, hash_token
from app.config import Settings
from app.database import (
    AccessToken,
    Asset,
    DatabaseManager,
    InboxItem,
    Script,
    VALID_ASSET_STATUSES,
    VALID_ASSET_TYPES,
    compute_sha256,
    dumps_list,
    new_id,
    normalize_namespace,
    utcnow,
    validate_script_name,
)
from app.mcp_server import MCPHandler, TOOLS_SPEC
from app.search import InMemorySearchIndex
from app.worker import BackgroundWorker, compute_content_hash, contains_secret


class AssetCreate(BaseModel):
    namespace: Optional[str] = None
    type: str = Field(default="fact")
    domain: str = Field(default="global")
    title: str = Field(min_length=1, max_length=255)
    summary: str = Field(default="", max_length=500)
    content: str = Field(default="")
    tags: List[str] = Field(default_factory=list)
    triggers: List[str] = Field(default_factory=list)
    status: str = Field(default="active")
    source: str = Field(default="manual")


class AssetUpdate(BaseModel):
    namespace: Optional[str] = None
    type: Optional[str] = None
    domain: Optional[str] = None
    title: Optional[str] = Field(default=None, min_length=1, max_length=255)
    summary: Optional[str] = Field(default=None, max_length=500)
    content: Optional[str] = None
    tags: Optional[List[str]] = None
    triggers: Optional[List[str]] = None
    status: Optional[str] = None


class InboxSubmit(BaseModel):
    raw_content: str = Field(min_length=10)
    namespace: Optional[str] = None
    domain: str = Field(default="global")
    suggested_type: Optional[str] = None
    title_hint: Optional[str] = None
    source: str = Field(default="dashboard")
    force: bool = False


class InboxApproveRequest(BaseModel):
    namespace: Optional[str] = None
    domain: Optional[str] = None
    suggested_type: Optional[str] = None
    title_hint: Optional[str] = None


class ScriptCreate(BaseModel):
    namespace: Optional[str] = None
    domain: str = Field(default="global")
    name: str = Field(min_length=1, max_length=128)
    asset_id: Optional[str] = None
    runtime: str = Field(default="", max_length=64)
    summary: str = Field(default="", max_length=500)
    content: str = Field(default="")


class ScriptUpdate(BaseModel):
    namespace: Optional[str] = None
    domain: Optional[str] = None
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    asset_id: Optional[str] = None
    runtime: Optional[str] = Field(default=None, max_length=64)
    summary: Optional[str] = Field(default=None, max_length=500)
    content: Optional[str] = None


class TokenCreate(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    allowed_read_ns: List[str] = Field(default_factory=lambda: ["global"])
    allowed_write_ns: List[str] = Field(default_factory=list)
    is_admin: bool = False
    enabled: bool = True


class TokenUpdate(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=64)
    allowed_read_ns: Optional[List[str]] = None
    allowed_write_ns: Optional[List[str]] = None
    is_admin: Optional[bool] = None
    enabled: Optional[bool] = None


class SnapshotRunRequest(BaseModel):
    force: bool = False


class SnapshotRestoreRequest(BaseModel):
    target: str = "latest"
    asset_id: Optional[str] = None


class ImportBundleRequest(BaseModel):
    mode: str = "merge"
    bundle: Dict[str, Any]


class MCPTestRequest(BaseModel):
    tool: str
    arguments: Dict[str, Any] = Field(default_factory=dict)
    namespace: Optional[str] = None


def get_principal(request: Request) -> AuthPrincipal:
    return getattr(request.state, "principal", OPEN_PRINCIPAL)


def require_admin(principal: AuthPrincipal) -> None:
    if not principal.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required.")


def build_script_download_response(script: Script, request: Request) -> Response:
    etag = f'"{script.content_hash}"'
    headers = {
        "ETag": etag,
        "X-Content-SHA256": script.content_hash,
        "Content-Disposition": f'attachment; filename="{script.name}"',
        "Cache-Control": "no-cache",
    }
    inm = request.headers.get("if-none-match", "")
    if inm:
        tags = [t.strip() for t in inm.split(",")]
        for tag in tags:
            clean = tag[2:].strip() if tag.startswith("W/") else tag
            if clean in {etag, script.content_hash, "*"}:
                return Response(
                    status_code=304,
                    headers={"ETag": etag, "X-Content-SHA256": script.content_hash},
                )
    return Response(
        content=(script.content or "").encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers=headers,
    )


def build_api_router(
    settings: Settings,
    db_manager: DatabaseManager,
    search_index: InMemorySearchIndex,
    worker: BackgroundWorker,
    mcp_handler: MCPHandler,
) -> APIRouter:
    router = APIRouter(prefix="/api", tags=["dashboard"])

    @router.get("/overview")
    def get_overview(request: Request):
        principal = get_principal(request)
        eff_read_ns = principal.effective_read_ns()

        with db_manager.session() as db:
            a_total_stmt = select(func.count(Asset.id))
            a_active_stmt = select(func.count(Asset.id)).where(Asset.status == "active")
            i_pend_stmt = select(func.count(InboxItem.id)).where(
                InboxItem.status.in_(["pending", "processing"])
            )
            i_total_stmt = select(func.count(InboxItem.id))
            s_total_stmt = select(func.count(Script.id))

            if eff_read_ns is not None:
                if not eff_read_ns:
                    total_assets = active_assets = inbox_pending = inbox_total = total_scripts = 0
                else:
                    total_assets = db.execute(
                        a_total_stmt.where(Asset.namespace.in_(eff_read_ns))
                    ).scalar_one()
                    active_assets = db.execute(
                        a_active_stmt.where(Asset.namespace.in_(eff_read_ns))
                    ).scalar_one()
                    inbox_pending = db.execute(
                        i_pend_stmt.where(InboxItem.namespace.in_(eff_read_ns))
                    ).scalar_one()
                    inbox_total = db.execute(
                        i_total_stmt.where(InboxItem.namespace.in_(eff_read_ns))
                    ).scalar_one()
                    total_scripts = db.execute(
                        s_total_stmt.where(Script.namespace.in_(eff_read_ns))
                    ).scalar_one()
            else:
                total_assets = db.execute(a_total_stmt).scalar_one()
                active_assets = db.execute(a_active_stmt).scalar_one()
                inbox_pending = db.execute(i_pend_stmt).scalar_one()
                inbox_total = db.execute(i_total_stmt).scalar_one()
                total_scripts = db.execute(s_total_stmt).scalar_one()

        archived_assets = total_assets - active_assets
        return {
            "counts": {
                "total_assets": total_assets,
                "active_assets": active_assets,
                "archived_assets": archived_assets,
                "total_scripts": total_scripts,
                "inbox_pending": inbox_pending,
                "inbox_total": inbox_total,
                "worker_queue": worker.queue_size(),
                "worker_processed": worker.processed_count,
            },
            "index": search_index.stats(allowed_ns=eff_read_ns),
            "snapshots": db_manager.get_snapshot_status() if principal.is_admin else None,
            "config": settings.public_summary(db_has_tokens=db_manager.has_enabled_tokens()),
            "principal": principal.to_dict(),
        }

    # ----------------- Assets CRUD -----------------
    @router.get("/assets")
    def list_assets(
        request: Request,
        q: Optional[str] = Query(default=None),
        namespace: Optional[str] = Query(default=None),
        domain: Optional[str] = Query(default=None),
        type: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default="active"),
    ):
        principal = get_principal(request)
        req_ns = None if (not namespace or namespace == "all") else namespace.strip()
        try:
            eff_read_ns = principal.effective_read_ns(req_ns)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

        with db_manager.session() as db:
            stmt = select(Asset).order_by(Asset.updated_at.desc())
            if eff_read_ns is not None:
                if not eff_read_ns:
                    return {
                        "count": 0,
                        "namespaces": [],
                        "domains": [],
                        "items": [],
                    }
                stmt = stmt.where(Asset.namespace.in_(eff_read_ns))
            if status and status != "all":
                stmt = stmt.where(Asset.status == status)
            if domain and domain != "all":
                stmt = stmt.where(Asset.domain == domain)
            if type and type != "all":
                stmt = stmt.where(Asset.type == type)
            rows = db.execute(stmt).scalars().all()

        items = [r.to_dict(include_content=True) for r in rows]
        if q and q.strip():
            ql = q.strip().lower()
            items = [
                it
                for it in items
                if ql in it["title"].lower()
                or ql in it["summary"].lower()
                or ql in it["content"].lower()
                or any(ql in t.lower() for t in it["tags"])
                or any(ql in t.lower() for t in it["triggers"])
            ]

        all_allowed_ns = principal.effective_read_ns()
        return {
            "count": len(items),
            "namespaces": search_index.list_namespaces(allowed_ns=all_allowed_ns),
            "domains": search_index.list_domains(allowed_ns=all_allowed_ns),
            "items": items,
        }

    @router.get("/assets/{asset_id}")
    def get_asset(asset_id: str, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            asset = db.get(Asset, asset_id)
        if not asset or not principal.can_read(asset.namespace or "global"):
            raise HTTPException(status_code=404, detail="Asset not found")
        return asset.to_dict(include_content=True)

    @router.post("/assets")
    def create_asset(body: AssetCreate, request: Request):
        principal = get_principal(request)
        if body.type not in VALID_ASSET_TYPES:
            raise HTTPException(status_code=400, detail=f"Invalid type: {body.type}")
        if body.status not in VALID_ASSET_STATUSES:
            raise HTTPException(status_code=400, detail=f"Invalid status: {body.status}")

        try:
            target_ns = principal.resolve_write_ns(explicit_ns=body.namespace)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        now = utcnow()
        summary = body.summary.strip() or " ".join(body.content.split())[:160]
        asset = Asset(
            id=new_id(),
            namespace=target_ns,
            type=body.type,
            domain=(body.domain.strip() or "global")[:64],
            title=body.title.strip(),
            summary=summary[:500],
            content=body.content,
            tags=dumps_list(body.tags),
            triggers=dumps_list(body.triggers),
            status=body.status,
            source=body.source.strip() or "manual",
            created_at=now,
            updated_at=now,
        )
        with db_manager.session() as db:
            db.add(asset)
            db.commit()
            db.refresh(asset)

        search_index.upsert(asset)
        return asset.to_dict(include_content=True)

    @router.put("/assets/{asset_id}")
    def update_asset(asset_id: str, body: AssetUpdate, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            asset = db.get(Asset, asset_id)
            if not asset:
                raise HTTPException(status_code=404, detail="Asset not found")
            if not principal.can_write(asset.namespace or "global"):
                raise HTTPException(status_code=403, detail="Write access denied for this namespace.")
            if body.namespace is not None:
                new_ns = normalize_namespace(body.namespace)
                if not principal.can_write(new_ns):
                    raise HTTPException(
                        status_code=403, detail=f"Write access denied for target namespace '{new_ns}'."
                    )
                asset.namespace = new_ns
            if body.type is not None:
                if body.type not in VALID_ASSET_TYPES:
                    raise HTTPException(status_code=400, detail=f"Invalid type: {body.type}")
                asset.type = body.type
            if body.domain is not None:
                asset.domain = (body.domain.strip() or "global")[:64]
            if body.title is not None:
                asset.title = body.title.strip()
            if body.summary is not None:
                asset.summary = body.summary.strip()[:500]
            if body.content is not None:
                asset.content = body.content
            if body.tags is not None:
                asset.tags = dumps_list(body.tags)
            if body.triggers is not None:
                asset.triggers = dumps_list(body.triggers)
            if body.status is not None:
                if body.status not in VALID_ASSET_STATUSES:
                    raise HTTPException(status_code=400, detail=f"Invalid status: {body.status}")
                asset.status = body.status
            asset.updated_at = utcnow()
            db.commit()
            db.refresh(asset)

        search_index.upsert(asset)
        return asset.to_dict(include_content=True)

    @router.delete("/assets/{asset_id}")
    def delete_asset(asset_id: str, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            asset = db.get(Asset, asset_id)
            if not asset:
                raise HTTPException(status_code=404, detail="Asset not found")
            if not principal.can_write(asset.namespace or "global"):
                raise HTTPException(status_code=403, detail="Write access denied for this namespace.")
            db.delete(asset)
            db.commit()
        search_index.remove(asset_id)
        return {"deleted": True, "id": asset_id}

    # ----------------- Scripts CRUD & Download -----------------
    @router.get("/scripts")
    def list_scripts(
        request: Request,
        namespace: Optional[str] = Query(default=None),
        domain: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        asset_id: Optional[str] = Query(default=None),
    ):
        principal = get_principal(request)
        req_ns = None if (not namespace or namespace == "all") else namespace.strip()
        try:
            eff_read_ns = principal.effective_read_ns(req_ns)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

        with db_manager.session() as db:
            stmt = select(Script).order_by(Script.updated_at.desc())
            if eff_read_ns is not None:
                if not eff_read_ns:
                    return {"count": 0, "namespaces": [], "domains": [], "items": []}
                stmt = stmt.where(Script.namespace.in_(eff_read_ns))
            if domain and domain != "all":
                stmt = stmt.where(Script.domain == domain)
            if asset_id:
                stmt = stmt.where(Script.asset_id == asset_id)
            rows = db.execute(stmt).scalars().all()

        items = [r.to_dict(include_content=False) for r in rows]
        if q and q.strip():
            ql = q.strip().lower()
            items = [
                it
                for it in items
                if ql in it["name"].lower()
                or ql in it["summary"].lower()
                or ql in it["runtime"].lower()
                or ql in it["domain"].lower()
            ]

        all_ns = sorted({it["namespace"] for it in items} | set(search_index.list_namespaces(principal.effective_read_ns())))
        all_doms = sorted({it["domain"] for it in items} | {"global"})
        return {"count": len(items), "namespaces": all_ns, "domains": all_doms, "items": items}

    @router.get("/scripts/{script_id}")
    def get_script(script_id: str, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            script = db.get(Script, script_id)
        if not script or not principal.can_read(script.namespace or "global"):
            raise HTTPException(status_code=404, detail="Script not found")
        return script.to_dict(include_content=True)

    @router.get("/scripts/{script_id}/download")
    def download_script_by_id(script_id: str, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            script = db.get(Script, script_id)
        if not script:
            raise HTTPException(status_code=404, detail="Script not found")
        if not principal.can_read(script.namespace or "global"):
            raise HTTPException(status_code=403, detail="Read access denied for this namespace.")
        return build_script_download_response(script, request)

    @router.post("/scripts")
    def create_script(body: ScriptCreate, request: Request):
        principal = get_principal(request)
        try:
            target_ns = principal.resolve_write_ns(explicit_ns=body.namespace)
            sname = validate_script_name(body.name)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        asset_id_clean = body.asset_id.strip()[:36] if body.asset_id and body.asset_id.strip() else None
        now = utcnow()
        chash = compute_sha256(body.content)
        script = Script(
            id=new_id(),
            namespace=target_ns,
            domain=(body.domain.strip() or "global")[:64],
            name=sname,
            asset_id=asset_id_clean,
            runtime=body.runtime.strip()[:64],
            summary=body.summary.strip()[:500],
            content=body.content,
            content_hash=chash,
            created_at=now,
            updated_at=now,
        )
        try:
            with db_manager.session() as db:
                if asset_id_clean:
                    linked = db.get(Asset, asset_id_clean)
                    if not linked or not principal.can_read(linked.namespace or "global"):
                        raise HTTPException(status_code=404, detail="Linked asset not found")
                db.add(script)
                db.commit()
                db.refresh(script)
        except IntegrityError:
            raise HTTPException(
                status_code=409,
                detail=f"Script '{sname}' already exists in namespace '{target_ns}'.",
            )
        return script.to_dict(include_content=True)

    @router.put("/scripts/{script_id}")
    def update_script(script_id: str, body: ScriptUpdate, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            script = db.get(Script, script_id)
            if not script:
                raise HTTPException(status_code=404, detail="Script not found")
            if not principal.can_write(script.namespace or "global"):
                raise HTTPException(status_code=403, detail="Write access denied for this namespace.")
            if body.namespace is not None:
                new_ns = normalize_namespace(body.namespace)
                if not principal.can_write(new_ns):
                    raise HTTPException(
                        status_code=403, detail=f"Write access denied for target namespace '{new_ns}'."
                    )
                script.namespace = new_ns
            if body.domain is not None:
                script.domain = (body.domain.strip() or "global")[:64]
            if body.name is not None:
                try:
                    script.name = validate_script_name(body.name)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
            if body.asset_id is not None:
                asset_id_clean = body.asset_id.strip()[:36] or None
                if asset_id_clean:
                    linked = db.get(Asset, asset_id_clean)
                    if not linked or not principal.can_read(linked.namespace or "global"):
                        raise HTTPException(status_code=404, detail="Linked asset not found")
                script.asset_id = asset_id_clean
            if body.runtime is not None:
                script.runtime = body.runtime.strip()[:64]
            if body.summary is not None:
                script.summary = body.summary.strip()[:500]
            if body.content is not None:
                script.content = body.content
                script.content_hash = compute_sha256(body.content)
            script.updated_at = utcnow()
            try:
                db.commit()
                db.refresh(script)
            except IntegrityError:
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=f"Script '{script.name}' already exists in namespace '{script.namespace}'.",
                )
        return script.to_dict(include_content=True)

    @router.delete("/scripts/{script_id}")
    def delete_script(script_id: str, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            script = db.get(Script, script_id)
            if not script:
                raise HTTPException(status_code=404, detail="Script not found")
            if not principal.can_write(script.namespace or "global"):
                raise HTTPException(status_code=403, detail="Write access denied for this namespace.")
            db.delete(script)
            db.commit()
        return {"deleted": True, "id": script_id}

    # ----------------- Inbox Queue & Approval Gate -----------------
    @router.get("/inbox")
    def list_inbox(
        request: Request,
        namespace: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default="all"),
        limit: int = Query(default=100),
    ):
        principal = get_principal(request)
        req_ns = None if (not namespace or namespace == "all") else namespace.strip()
        try:
            eff_read_ns = principal.effective_read_ns(req_ns)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

        with db_manager.session() as db:
            stmt = select(InboxItem).order_by(InboxItem.created_at.desc()).limit(min(limit, 300))
            if eff_read_ns is not None:
                if not eff_read_ns:
                    return {"count": 0, "auto_ingest": settings.inbox_auto_ingest, "items": []}
                stmt = stmt.where(InboxItem.namespace.in_(eff_read_ns))
            if status and status != "all":
                stmt = stmt.where(InboxItem.status == status)
            rows = db.execute(stmt).scalars().all()
        return {
            "count": len(rows),
            "auto_ingest": settings.inbox_auto_ingest,
            "items": [r.to_dict() for r in rows],
        }

    @router.post("/inbox")
    def submit_inbox(body: InboxSubmit, request: Request):
        principal = get_principal(request)
        if contains_secret(body.raw_content):
            raise HTTPException(status_code=400, detail="Content contains a potential secret/API key.")
        try:
            target_ns = principal.resolve_write_ns(explicit_ns=body.namespace)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        domain = (body.domain.strip() or "global")[:64]
        chash = compute_content_hash(domain, body.raw_content, namespace=target_ns)

        with db_manager.session() as db:
            if not body.force:
                existing = db_manager.find_active_duplicate_inbox(db, chash)
                if existing:
                    return {"deduplicated": True, "item": existing.to_dict()}

            item = InboxItem(
                id=new_id(),
                namespace=target_ns,
                domain=domain,
                suggested_type=body.suggested_type if body.suggested_type in VALID_ASSET_TYPES else None,
                title_hint=body.title_hint.strip()[:255] if body.title_hint else None,
                raw_content=body.raw_content.strip(),
                source=body.source.strip()[:64] or "dashboard",
                content_hash=chash,
                status="pending",
                created_at=utcnow(),
            )
            db.add(item)
            db.commit()
            db.refresh(item)
            data = item.to_dict()

        if settings.inbox_auto_ingest:
            worker.enqueue(data["id"])
        return {
            "deduplicated": False,
            "auto_ingest": settings.inbox_auto_ingest,
            "item": data,
        }

    @router.post("/inbox/{inbox_id}/approve")
    def approve_inbox(
        inbox_id: str,
        request: Request,
        body: Optional[InboxApproveRequest] = Body(default=None),
    ):
        principal = get_principal(request)
        with db_manager.session() as db:
            item = db.get(InboxItem, inbox_id)
            if not item:
                raise HTTPException(status_code=404, detail="Inbox item not found")
            if not principal.can_write(item.namespace or "global"):
                raise HTTPException(status_code=403, detail="Write access denied for this namespace.")
            if item.status not in {"pending", "failed", "ignored"}:
                raise HTTPException(
                    status_code=400,
                    detail=f"Inbox item in status '{item.status}' cannot be approved.",
                )

            if body is not None:
                if body.namespace is not None:
                    new_ns = normalize_namespace(body.namespace)
                    if not principal.can_write(new_ns):
                        raise HTTPException(
                            status_code=403,
                            detail=f"Write access denied for target namespace '{new_ns}'.",
                        )
                    item.namespace = new_ns
                if body.domain is not None:
                    item.domain = (body.domain.strip() or "global")[:64]
                if body.suggested_type is not None:
                    if body.suggested_type and body.suggested_type not in VALID_ASSET_TYPES:
                        raise HTTPException(status_code=400, detail=f"Invalid suggested_type: {body.suggested_type}")
                    item.suggested_type = body.suggested_type or None
                if body.title_hint is not None:
                    item.title_hint = body.title_hint.strip()[:255] or None

            item.content_hash = compute_content_hash(
                item.domain, item.raw_content, namespace=item.namespace
            )
            item.status = "pending"
            item.process_note = "Approved manually"
            db.commit()
            db.refresh(item)
            data = item.to_dict()

        worker.enqueue(inbox_id)
        return {"approved": True, "queued": True, "id": inbox_id, "item": data}

    @router.post("/inbox/{inbox_id}/reprocess")
    def reprocess_inbox(inbox_id: str, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            item = db.get(InboxItem, inbox_id)
            if not item:
                raise HTTPException(status_code=404, detail="Inbox item not found")
            if not principal.can_write(item.namespace or "global"):
                raise HTTPException(status_code=403, detail="Write access denied for this namespace.")
            item.status = "pending"
            item.process_note = None
            db.commit()
        worker.enqueue(inbox_id)
        return {"queued": True, "id": inbox_id}

    @router.post("/inbox/{inbox_id}/ignore")
    def ignore_inbox(inbox_id: str, request: Request):
        principal = get_principal(request)
        with db_manager.session() as db:
            item = db.get(InboxItem, inbox_id)
            if not item:
                raise HTTPException(status_code=404, detail="Inbox item not found")
            if not principal.can_write(item.namespace or "global"):
                raise HTTPException(status_code=403, detail="Write access denied for this namespace.")
            item.status = "ignored"
            item.process_note = "Ignored manually via Dashboard"
            item.processed_at = utcnow()
            db.commit()
        return {"ignored": True, "id": inbox_id}

    # ----------------- Token ACL Management (Admin Only) -----------------
    @router.get("/tokens")
    def list_tokens(request: Request):
        require_admin(get_principal(request))
        with db_manager.session() as db:
            rows = db.execute(select(AccessToken).order_by(AccessToken.created_at.desc())).scalars().all()
        return {"count": len(rows), "items": [r.to_dict() for r in rows]}

    @router.post("/tokens")
    def create_token(body: TokenCreate, request: Request):
        require_admin(get_principal(request))
        raw_token = generate_token()
        tok = AccessToken(
            id=new_id(),
            label=body.label.strip()[:64],
            token_hash=hash_token(raw_token),
            allowed_read_ns=dumps_list(["*"] if body.is_admin else body.allowed_read_ns),
            allowed_write_ns=dumps_list(["*"] if body.is_admin else body.allowed_write_ns),
            is_admin=bool(body.is_admin),
            enabled=bool(body.enabled),
            created_at=utcnow(),
        )
        with db_manager.session() as db:
            db.add(tok)
            db.commit()
            db.refresh(tok)
            info = tok.to_dict()
        return {"token": raw_token, "item": info}

    @router.put("/tokens/{token_id}")
    def update_token(token_id: str, body: TokenUpdate, request: Request):
        require_admin(get_principal(request))
        with db_manager.session() as db:
            tok = db.get(AccessToken, token_id)
            if not tok:
                raise HTTPException(status_code=404, detail="Token not found")
            if body.label is not None:
                tok.label = body.label.strip()[:64]
            was_admin = bool(tok.is_admin)
            if body.is_admin is not None:
                tok.is_admin = bool(body.is_admin)
            if body.allowed_read_ns is not None:
                tok.allowed_read_ns = dumps_list(["*"] if tok.is_admin else body.allowed_read_ns)
            elif was_admin and not tok.is_admin:
                tok.allowed_read_ns = dumps_list(["global"])
            if body.allowed_write_ns is not None:
                tok.allowed_write_ns = dumps_list(["*"] if tok.is_admin else body.allowed_write_ns)
            elif was_admin and not tok.is_admin:
                tok.allowed_write_ns = dumps_list([])
            if body.enabled is not None:
                tok.enabled = bool(body.enabled)
            db.commit()
            db.refresh(tok)
            return tok.to_dict()

    @router.delete("/tokens/{token_id}")
    def delete_token(token_id: str, request: Request):
        require_admin(get_principal(request))
        with db_manager.session() as db:
            tok = db.get(AccessToken, token_id)
            if not tok:
                raise HTTPException(status_code=404, detail="Token not found")
            db.delete(tok)
            db.commit()
        return {"deleted": True, "id": token_id}

    # ----------------- Rolling Snapshots & JSON Backup -----------------
    @router.get("/snapshots/status")
    def snapshot_status(request: Request):
        require_admin(get_principal(request))
        return db_manager.get_snapshot_status()

    @router.post("/snapshots/run")
    def snapshot_run(body: SnapshotRunRequest, request: Request):
        require_admin(get_principal(request))
        return db_manager.run_rolling_snapshot(force=body.force)

    @router.get("/snapshots/diff")
    def snapshot_diff(request: Request, target: str = Query(default="latest")):
        require_admin(get_principal(request))
        try:
            return db_manager.diff_with_snapshot(target=target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/snapshots/restore")
    def snapshot_restore(body: SnapshotRestoreRequest, request: Request):
        principal = get_principal(request)
        require_admin(principal)
        try:
            if body.asset_id:
                restored = db_manager.restore_single_from_snapshot(body.asset_id, target=body.target)
                if not restored:
                    raise HTTPException(status_code=404, detail="Asset not found in snapshot")
                search_index.rebuild(db_manager)
                return {"mode": "single", "asset": restored}
            res = db_manager.restore_all_from_snapshot(target=body.target)
            search_index.rebuild(db_manager)
            return {"mode": "full", **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/export")
    def export_json(request: Request):
        principal = get_principal(request)
        eff_read_ns = principal.effective_read_ns()
        return db_manager.export_json_bundle(allowed_read_ns=eff_read_ns)

    @router.post("/import")
    def import_json(body: ImportBundleRequest, request: Request):
        principal = get_principal(request)
        if body.mode not in {"merge", "replace"}:
            raise HTTPException(status_code=400, detail="mode must be 'merge' or 'replace'")
        if body.mode == "replace":
            require_admin(principal)
        write_ns = None if principal.can_write_all() else list(principal.allowed_write_ns)
        try:
            res = db_manager.import_json_bundle(
                body.bundle, mode=body.mode, allowed_write_ns=write_ns
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        search_index.rebuild(db_manager)
        return res

    # ----------------- MCP Playground & Scanner -----------------
    @router.get("/mcp/tools")
    def list_mcp_tools():
        return {"tools": TOOLS_SPEC}

    @router.post("/mcp/test")
    def test_mcp_tool(body: MCPTestRequest, request: Request):
        principal = get_principal(request)
        scoped_ns = body.namespace or request.query_params.get("ns") or request.headers.get("X-Context-Namespace")
        res, is_error = mcp_handler.call_tool(
            body.tool, body.arguments, principal=principal, scoped_ns=scoped_ns
        )
        return {"isError": is_error, "result": res}

    @router.post("/scanner/trigger")
    def trigger_session_scan(request: Request):
        require_admin(get_principal(request))
        if not settings.session_scan_dirs:
            return {"scanned": False, "message": "SESSION_SCAN_DIRS is not configured in .env."}
        count = worker.scan_session_directories()
        return {"scanned": True, "enqueued": count}

    return router
