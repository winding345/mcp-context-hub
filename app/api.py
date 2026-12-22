from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.config import Settings
from app.database import (
    Asset,
    DatabaseManager,
    InboxItem,
    VALID_ASSET_STATUSES,
    VALID_ASSET_TYPES,
    dumps_list,
    new_id,
    utcnow,
)
from app.mcp_server import MCPHandler, TOOLS_SPEC
from app.search import InMemorySearchIndex
from app.worker import BackgroundWorker, compute_content_hash, contains_secret


class AssetCreate(BaseModel):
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
    domain: str = Field(default="global")
    suggested_type: Optional[str] = None
    title_hint: Optional[str] = None
    source: str = Field(default="dashboard")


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


def build_api_router(
    settings: Settings,
    db_manager: DatabaseManager,
    search_index: InMemorySearchIndex,
    worker: BackgroundWorker,
    mcp_handler: MCPHandler,
) -> APIRouter:
    router = APIRouter(prefix="/api", tags=["dashboard"])

    @router.get("/overview")
    def get_overview():
        with db_manager.session() as db:
            total_assets = db.execute(select(func.count(Asset.id))).scalar_one()
            active_assets = db.execute(
                select(func.count(Asset.id)).where(Asset.status == "active")
            ).scalar_one()
            archived_assets = total_assets - active_assets
            inbox_pending = db.execute(
                select(func.count(InboxItem.id)).where(InboxItem.status.in_(["pending", "processing"]))
            ).scalar_one()
            inbox_total = db.execute(select(func.count(InboxItem.id))).scalar_one()

        return {
            "counts": {
                "total_assets": total_assets,
                "active_assets": active_assets,
                "archived_assets": archived_assets,
                "inbox_pending": inbox_pending,
                "inbox_total": inbox_total,
                "worker_queue": worker.queue_size(),
                "worker_processed": worker.processed_count,
            },
            "index": search_index.stats(),
            "snapshots": db_manager.get_snapshot_status(),
            "config": settings.public_summary(),
        }

    @router.get("/assets")
    def list_assets(
        q: Optional[str] = Query(default=None),
        domain: Optional[str] = Query(default=None),
        type: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default="active"),
    ):
        with db_manager.session() as db:
            stmt = select(Asset).order_by(Asset.updated_at.desc())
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

        return {
            "count": len(items),
            "domains": search_index.list_domains(),
            "items": items,
        }

    @router.get("/assets/{asset_id}")
    def get_asset(asset_id: str):
        with db_manager.session() as db:
            asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")
        return asset.to_dict(include_content=True)

    @router.post("/assets")
    def create_asset(body: AssetCreate):
        if body.type not in VALID_ASSET_TYPES:
            raise HTTPException(status_code=400, detail=f"Invalid type: {body.type}")
        if body.status not in VALID_ASSET_STATUSES:
            raise HTTPException(status_code=400, detail=f"Invalid status: {body.status}")

        now = utcnow()
        summary = body.summary.strip() or " ".join(body.content.split())[:160]
        asset = Asset(
            id=new_id(),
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
    def update_asset(asset_id: str, body: AssetUpdate):
        with db_manager.session() as db:
            asset = db.get(Asset, asset_id)
            if not asset:
                raise HTTPException(status_code=404, detail="Asset not found")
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
    def delete_asset(asset_id: str):
        with db_manager.session() as db:
            asset = db.get(Asset, asset_id)
            if not asset:
                raise HTTPException(status_code=404, detail="Asset not found")
            db.delete(asset)
            db.commit()
        search_index.remove(asset_id)
        return {"deleted": True, "id": asset_id}

    @router.get("/inbox")
    def list_inbox(status: Optional[str] = Query(default="all"), limit: int = Query(default=100)):
        with db_manager.session() as db:
            stmt = select(InboxItem).order_by(InboxItem.created_at.desc()).limit(min(limit, 300))
            if status and status != "all":
                stmt = stmt.where(InboxItem.status == status)
            rows = db.execute(stmt).scalars().all()
        return {"count": len(rows), "items": [r.to_dict() for r in rows]}

    @router.post("/inbox")
    def submit_inbox(body: InboxSubmit):
        if contains_secret(body.raw_content):
            raise HTTPException(status_code=400, detail="Content contains a potential secret/API key.")
        domain = (body.domain.strip() or "global")[:64]
        chash = compute_content_hash(domain, body.raw_content)

        with db_manager.session() as db:
            existing = db.execute(
                select(InboxItem).where(InboxItem.content_hash == chash)
            ).scalar_one_or_none()
            if existing:
                return {"deduplicated": True, "item": existing.to_dict()}

            item = InboxItem(
                id=new_id(),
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

        worker.enqueue(data["id"])
        return {"deduplicated": False, "item": data}

    @router.post("/inbox/{inbox_id}/reprocess")
    def reprocess_inbox(inbox_id: str):
        with db_manager.session() as db:
            item = db.get(InboxItem, inbox_id)
            if not item:
                raise HTTPException(status_code=404, detail="Inbox item not found")
            item.status = "pending"
            item.process_note = None
            db.commit()
        worker.enqueue(inbox_id)
        return {"queued": True, "id": inbox_id}

    @router.post("/inbox/{inbox_id}/ignore")
    def ignore_inbox(inbox_id: str):
        with db_manager.session() as db:
            item = db.get(InboxItem, inbox_id)
            if not item:
                raise HTTPException(status_code=404, detail="Inbox item not found")
            item.status = "ignored"
            item.process_note = "Ignored manually via Dashboard"
            item.processed_at = utcnow()
            db.commit()
        return {"ignored": True, "id": inbox_id}

    @router.get("/snapshots/status")
    def snapshot_status():
        return db_manager.get_snapshot_status()

    @router.post("/snapshots/run")
    def snapshot_run(body: SnapshotRunRequest):
        return db_manager.run_rolling_snapshot(force=body.force)

    @router.get("/snapshots/diff")
    def snapshot_diff(target: str = Query(default="latest")):
        try:
            return db_manager.diff_with_snapshot(target=target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/snapshots/restore")
    def snapshot_restore(body: SnapshotRestoreRequest):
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
    def export_json():
        return db_manager.export_json_bundle()

    @router.post("/import")
    def import_json(body: ImportBundleRequest):
        if body.mode not in {"merge", "replace"}:
            raise HTTPException(status_code=400, detail="mode must be 'merge' or 'replace'")
        try:
            res = db_manager.import_json_bundle(body.bundle, mode=body.mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        search_index.rebuild(db_manager)
        return res

    @router.get("/mcp/tools")
    def list_mcp_tools():
        return {"tools": TOOLS_SPEC}

    @router.post("/mcp/test")
    def test_mcp_tool(body: MCPTestRequest):
        res, is_error = mcp_handler.call_tool(body.tool, body.arguments)
        return {"isError": is_error, "result": res}

    @router.post("/scanner/trigger")
    def trigger_session_scan():
        if not settings.session_scan_dirs:
            return {"scanned": False, "message": "SESSION_SCAN_DIRS is not configured in .env."}
        count = worker.scan_session_directories()
        return {"scanned": True, "enqueued": count}

    return router
