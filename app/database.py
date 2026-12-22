from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import (
    DateTime,
    Index,
    String,
    Text,
    create_engine,
    delete,
    event,
    func,
    insert,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

VALID_ASSET_TYPES = ("rule", "skill", "fact", "decision", "pitfall")
VALID_ASSET_STATUSES = ("active", "archived")
VALID_INBOX_STATUSES = ("pending", "processing", "done", "ignored", "failed")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def dumps_list(values: Optional[List[str]]) -> str:
    cleaned = [str(v).strip() for v in (values or []) if str(v).strip()]
    seen = set()
    uniq = []
    for item in cleaned:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            uniq.append(item)
    return json.dumps(uniq, ensure_ascii=False)


def loads_list(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return [x.strip() for x in raw.split(",") if x.strip()]


class Base(DeclarativeBase):
    pass


class AssetColumnsMixin:
    """Shared column blueprint for main table and the two rolling backup tables."""

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    type: Mapped[str] = mapped_column(String(16), nullable=False, default="fact")
    domain: Mapped[str] = mapped_column(String(64), nullable=False, default="global")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tags: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    triggers: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    def to_dict(self, include_content: bool = True) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "domain": self.domain,
            "title": self.title,
            "summary": self.summary,
            "tags": loads_list(self.tags),
            "triggers": loads_list(self.triggers),
            "status": self.status,
            "source": self.source,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_content:
            data["content"] = self.content
        return data


ASSET_COLUMN_NAMES = [
    "id",
    "type",
    "domain",
    "title",
    "summary",
    "content",
    "tags",
    "triggers",
    "status",
    "source",
    "created_at",
    "updated_at",
]


class Asset(AssetColumnsMixin, Base):
    __tablename__ = "assets"
    __table_args__ = (Index("idx_assets_status_domain_type", "status", "domain", "type"),)


class AssetBakLatest(AssetColumnsMixin, Base):
    __tablename__ = "assets_bak_latest"


class AssetBakPrev(AssetColumnsMixin, Base):
    __tablename__ = "assets_bak_prev"


class InboxItem(Base):
    __tablename__ = "inbox"
    __table_args__ = (
        Index("idx_inbox_status_created", "status", "created_at"),
        Index("idx_inbox_hash", "content_hash"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    domain: Mapped[str] = mapped_column(String(64), nullable=False, default="global")
    suggested_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    title_hint: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    raw_content: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="mcp")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    result_asset_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    process_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "domain": self.domain,
            "suggested_type": self.suggested_type,
            "title_hint": self.title_hint,
            "raw_content": self.raw_content,
            "source": self.source,
            "content_hash": self.content_hash,
            "status": self.status,
            "result_asset_id": self.result_asset_id,
            "process_note": self.process_note,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "processed_at": self.processed_at.isoformat() if self.processed_at else None,
        }


class DatabaseManager:
    """Cross-database SQLAlchemy manager (SQLite / MySQL / PostgreSQL)."""

    def __init__(self, database_url: str):
        self.database_url = database_url
        connect_args = {}
        engine_kwargs: Dict[str, Any] = {"pool_pre_ping": True}

        if database_url.startswith("sqlite"):
            connect_args = {"check_same_thread": False, "timeout": 30}
        else:
            engine_kwargs["pool_recycle"] = 3600

        self.engine = create_engine(database_url, connect_args=connect_args, **engine_kwargs)

        if database_url.startswith("sqlite"):
            @event.listens_for(self.engine, "connect")
            def _set_sqlite_pragma(dbapi_connection, _connection_record):
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA synchronous=NORMAL;")
                cursor.execute("PRAGMA busy_timeout=10000;")
                cursor.close()

        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)

    def init_db(self) -> None:
        Base.metadata.create_all(self.engine)

    def session(self) -> Session:
        return self.SessionLocal()

    # --------------------------------------------------
    # Active-Aware Inbox Deduplication Helper
    # --------------------------------------------------
    def find_active_duplicate_inbox(self, db: Session, content_hash: str) -> Optional[InboxItem]:
        """
        Return an existing inbox item ONLY if it is currently queued/processing, OR
        was already ingested into a still-active asset. Allows re-submission after
        an asset is archived/deleted or an earlier inbox entry was ignored/failed.
        """
        candidates = (
            db.execute(
                select(InboxItem)
                .where(InboxItem.content_hash == content_hash)
                .order_by(InboxItem.created_at.desc())
            )
            .scalars()
            .all()
        )
        for item in candidates:
            if item.status in {"pending", "processing"}:
                return item
            if item.status == "done" and item.result_asset_id:
                asset = db.get(Asset, item.result_asset_id)
                if asset is not None and asset.status == "active":
                    return item
        return None

    # --------------------------------------------------
    # Rolling Backup Tables (assets -> latest -> prev)
    # --------------------------------------------------
    def _table_signature(self, db: Session, model) -> Tuple[int, Optional[datetime]]:
        row = db.execute(select(func.count(model.id), func.max(model.updated_at))).one()
        return int(row[0] or 0), row[1]

    def get_snapshot_status(self) -> Dict[str, Any]:
        with self.session() as db:
            main_cnt, main_max = self._table_signature(db, Asset)
            lat_cnt, lat_max = self._table_signature(db, AssetBakLatest)
            prev_cnt, prev_max = self._table_signature(db, AssetBakPrev)
            has_changes = (main_cnt != lat_cnt) or (main_max != lat_max)
            return {
                "main": {
                    "table": "assets",
                    "count": main_cnt,
                    "max_updated_at": main_max.isoformat() if main_max else None,
                },
                "latest": {
                    "table": "assets_bak_latest",
                    "count": lat_cnt,
                    "max_updated_at": lat_max.isoformat() if lat_max else None,
                },
                "prev": {
                    "table": "assets_bak_prev",
                    "count": prev_cnt,
                    "max_updated_at": prev_max.isoformat() if prev_max else None,
                },
                "has_unsaved_changes": has_changes,
            }

    def run_rolling_snapshot(self, force: bool = False) -> Dict[str, Any]:
        """Atomically rotate assets_bak_latest -> assets_bak_prev and copy assets -> assets_bak_latest."""
        with self.session() as db:
            main_sig = self._table_signature(db, Asset)
            latest_sig = self._table_signature(db, AssetBakLatest)

            # Empty-table guard: prevent an accidental full wipe from overwriting valid snapshots
            if not force and main_sig[0] == 0 and latest_sig[0] > 0:
                return {
                    "rotated": False,
                    "reason": (
                        "Skipped snapshot: main assets table is empty while latest backup has "
                        f"{latest_sig[0]} rows. Use force=true to override."
                    ),
                    "main_count": main_sig[0],
                    "latest_count": latest_sig[0],
                }

            if not force and main_sig == latest_sig:
                return {
                    "rotated": False,
                    "reason": "No changes detected since latest snapshot.",
                    "main_count": main_sig[0],
                    "latest_count": latest_sig[0],
                }

            latest_rows = db.execute(select(AssetBakLatest)).scalars().all()
            main_rows = db.execute(select(Asset)).scalars().all()

            latest_payload = [
                {col: getattr(r, col) for col in ASSET_COLUMN_NAMES} for r in latest_rows
            ]
            main_payload = [
                {col: getattr(r, col) for col in ASSET_COLUMN_NAMES} for r in main_rows
            ]

            db.execute(delete(AssetBakPrev))
            if latest_payload:
                db.execute(insert(AssetBakPrev), latest_payload)

            db.execute(delete(AssetBakLatest))
            if main_payload:
                db.execute(insert(AssetBakLatest), main_payload)

            db.commit()
            return {
                "rotated": True,
                "reason": "Snapshot rotated successfully.",
                "latest_count": len(main_payload),
                "prev_count": len(latest_payload),
            }

    def _resolve_backup_model(self, target: str):
        if target == "latest":
            return AssetBakLatest
        if target == "prev":
            return AssetBakPrev
        raise ValueError("Backup target must be 'latest' or 'prev'.")

    def diff_with_snapshot(self, target: str = "latest") -> Dict[str, Any]:
        bak_model = self._resolve_backup_model(target)
        with self.session() as db:
            main_map = {r.id: r.to_dict() for r in db.execute(select(Asset)).scalars().all()}
            bak_map = {r.id: r.to_dict() for r in db.execute(select(bak_model)).scalars().all()}

        added = []
        removed = []
        modified = []

        for aid, cur in main_map.items():
            if aid not in bak_map:
                added.append({"id": aid, "current": cur, "backup": None})
            else:
                old = bak_map[aid]
                compare_keys = ("type", "domain", "title", "summary", "content", "tags", "triggers", "status")
                changed_fields = [k for k in compare_keys if cur.get(k) != old.get(k)]
                if changed_fields:
                    modified.append({
                        "id": aid,
                        "changed_fields": changed_fields,
                        "current": cur,
                        "backup": old,
                    })

        for aid, old in bak_map.items():
            if aid not in main_map:
                removed.append({"id": aid, "current": None, "backup": old})

        return {
            "target": target,
            "summary": {
                "added": len(added),
                "modified": len(modified),
                "removed": len(removed),
            },
            "added": added,
            "modified": modified,
            "removed": removed,
        }

    def restore_single_from_snapshot(self, asset_id: str, target: str = "latest") -> Optional[Dict[str, Any]]:
        bak_model = self._resolve_backup_model(target)
        with self.session() as db:
            bak = db.get(bak_model, asset_id)
            if not bak:
                return None
            existing = db.get(Asset, asset_id)
            now = utcnow()
            if existing:
                for col in ASSET_COLUMN_NAMES:
                    if col != "id":
                        setattr(existing, col, getattr(bak, col))
                existing.updated_at = now
                obj = existing
            else:
                payload = {col: getattr(bak, col) for col in ASSET_COLUMN_NAMES}
                payload["updated_at"] = now
                obj = Asset(**payload)
                db.add(obj)
            db.commit()
            db.refresh(obj)
            return obj.to_dict()

    def restore_all_from_snapshot(self, target: str = "latest") -> Dict[str, Any]:
        bak_model = self._resolve_backup_model(target)
        with self.session() as db:
            bak_rows = db.execute(select(bak_model)).scalars().all()
            payload = [{col: getattr(r, col) for col in ASSET_COLUMN_NAMES} for r in bak_rows]
            db.execute(delete(Asset))
            if payload:
                db.execute(insert(Asset), payload)
            db.commit()
            return {"restored_count": len(payload), "target": target}

    # --------------------------------------------------
    # JSON Export & Import (Cross-DB Migration / Git Backup)
    # --------------------------------------------------
    def export_json_bundle(self) -> Dict[str, Any]:
        with self.session() as db:
            assets = [r.to_dict() for r in db.execute(select(Asset).order_by(Asset.updated_at.desc())).scalars().all()]
        return {
            "format": "mcp-context-hub-export-v1",
            "exported_at": utcnow().isoformat(),
            "count": len(assets),
            "assets": assets,
        }

    def import_json_bundle(self, bundle: Dict[str, Any], mode: str = "merge") -> Dict[str, Any]:
        """Import JSON export. mode='merge' upserts by id; mode='replace' clears assets first."""
        items = bundle.get("assets")
        if not isinstance(items, list):
            raise ValueError("Invalid JSON bundle: missing 'assets' list.")

        imported = 0
        updated = 0
        now = utcnow()

        with self.session() as db:
            if mode == "replace":
                db.execute(delete(Asset))

            for raw in items:
                if not isinstance(raw, dict) or not raw.get("title"):
                    continue
                aid = str(raw.get("id") or new_id())[:36]
                atype = raw.get("type") if raw.get("type") in VALID_ASSET_TYPES else "fact"
                astatus = raw.get("status") if raw.get("status") in VALID_ASSET_STATUSES else "active"
                domain = str(raw.get("domain") or "global").strip()[:64] or "global"
                title = str(raw.get("title")).strip()[:255]
                summary = str(raw.get("summary") or "").strip()[:500]
                content = str(raw.get("content") or "")
                tags = dumps_list(raw.get("tags") if isinstance(raw.get("tags"), list) else loads_list(str(raw.get("tags") or "")))
                triggers = dumps_list(raw.get("triggers") if isinstance(raw.get("triggers"), list) else loads_list(str(raw.get("triggers") or "")))
                source = str(raw.get("source") or "import").strip()[:64]

                existing = db.get(Asset, aid)
                if existing:
                    existing.type = atype
                    existing.domain = domain
                    existing.title = title
                    existing.summary = summary
                    existing.content = content
                    existing.tags = tags
                    existing.triggers = triggers
                    existing.status = astatus
                    existing.source = source
                    existing.updated_at = now
                    updated += 1
                else:
                    db.add(
                        Asset(
                            id=aid,
                            type=atype,
                            domain=domain,
                            title=title,
                            summary=summary,
                            content=content,
                            tags=tags,
                            triggers=triggers,
                            status=astatus,
                            source=source,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    imported += 1

            db.commit()

        return {"imported": imported, "updated": updated, "mode": mode}
