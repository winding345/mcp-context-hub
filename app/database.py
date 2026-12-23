from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    delete,
    event,
    func,
    insert,
    inspect,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

logger = logging.getLogger("mcp_context_hub.database")

VALID_ASSET_TYPES = ("rule", "skill", "fact", "decision", "pitfall")
VALID_ASSET_STATUSES = ("active", "archived")
VALID_INBOX_STATUSES = ("pending", "processing", "done", "ignored", "failed")

_SAFE_SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9._\-]{1,128}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def compute_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def normalize_namespace(ns: Optional[str]) -> str:
    cleaned = (ns or "global").strip()[:64]
    return cleaned or "global"


def validate_script_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or cleaned in {".", ".."} or ".." in cleaned or not _SAFE_SCRIPT_NAME_RE.match(cleaned):
        raise ValueError(
            "Invalid script name. Use 1-128 characters from [A-Za-z0-9._-] without path separators or '..'."
        )
    return cleaned


def dumps_list(values: Optional[Sequence[str]]) -> str:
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


# --------------------------------------------------
# Assets & Rolling Backup Tables
# --------------------------------------------------
class AssetColumnsMixin:
    """Shared column blueprint for assets main table and the two rolling backup tables."""

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64), nullable=False, default="global")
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
            "namespace": self.namespace or "global",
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
    "namespace",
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
    __table_args__ = (
        Index("idx_assets_ns_status_domain_type", "namespace", "status", "domain", "type"),
    )


class AssetBakLatest(AssetColumnsMixin, Base):
    __tablename__ = "assets_bak_latest"


class AssetBakPrev(AssetColumnsMixin, Base):
    __tablename__ = "assets_bak_prev"


# --------------------------------------------------
# Scripts & Rolling Backup Tables (Isolated from BM25/LLM)
# --------------------------------------------------
class ScriptColumnsMixin:
    """Shared column blueprint for scripts main table and the two rolling backup tables."""

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64), nullable=False, default="global")
    domain: Mapped[str] = mapped_column(String(64), nullable=False, default="global")
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    asset_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    runtime: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    summary: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    @property
    def download_url(self) -> str:
        return f"/scripts/{self.namespace or 'global'}/{self.name}"

    def to_dict(self, include_content: bool = False) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "id": self.id,
            "namespace": self.namespace or "global",
            "domain": self.domain,
            "name": self.name,
            "asset_id": self.asset_id,
            "runtime": self.runtime,
            "summary": self.summary,
            "content_hash": self.content_hash,
            "download_url": self.download_url,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_content:
            data["content"] = self.content
        return data

    def to_mcp_meta(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "runtime": self.runtime,
            "sha256": self.content_hash,
            "download_url": self.download_url,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


SCRIPT_COLUMN_NAMES = [
    "id",
    "namespace",
    "domain",
    "name",
    "asset_id",
    "runtime",
    "summary",
    "content",
    "content_hash",
    "created_at",
    "updated_at",
]


class Script(ScriptColumnsMixin, Base):
    __tablename__ = "scripts"
    __table_args__ = (
        UniqueConstraint("namespace", "name", name="uq_scripts_ns_name"),
        Index("idx_scripts_ns_domain", "namespace", "domain"),
        Index("idx_scripts_asset_id", "asset_id"),
    )


class ScriptBakLatest(ScriptColumnsMixin, Base):
    __tablename__ = "scripts_bak_latest"


class ScriptBakPrev(ScriptColumnsMixin, Base):
    __tablename__ = "scripts_bak_prev"


# --------------------------------------------------
# Async Inbox Queue
# --------------------------------------------------
class InboxItem(Base):
    __tablename__ = "inbox"
    __table_args__ = (
        Index("idx_inbox_status_created", "status", "created_at"),
        Index("idx_inbox_hash", "content_hash"),
        Index("idx_inbox_ns_status", "namespace", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    namespace: Mapped[str] = mapped_column(String(64), nullable=False, default="global")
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
            "namespace": self.namespace or "global",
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


# --------------------------------------------------
# Lightweight Token -> Namespace ACL Table
# --------------------------------------------------
class AccessToken(Base):
    __tablename__ = "access_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    label: Mapped[str] = mapped_column(String(64), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    allowed_read_ns: Mapped[str] = mapped_column(Text, nullable=False, default='["global"]')
    allowed_write_ns: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "allowed_read_ns": loads_list(self.allowed_read_ns),
            "allowed_write_ns": loads_list(self.allowed_write_ns),
            "is_admin": bool(self.is_admin),
            "enabled": bool(self.enabled),
            "created_at": self.created_at.isoformat() if self.created_at else None,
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
        # First migrate any pre-v1.2.0 tables missing the `namespace` column before create_all
        self._ensure_namespace_columns()
        Base.metadata.create_all(self.engine)
        self._ensure_namespace_columns()

    def _ensure_namespace_columns(self) -> None:
        """Idempotent schema upgrade for v1.1.x databases missing the `namespace` column."""
        target_tables = ("assets", "assets_bak_latest", "assets_bak_prev", "inbox")
        with self.engine.begin() as conn:
            inspector = inspect(conn)
            existing_tables = set(inspector.get_table_names())
            for tbl in target_tables:
                if tbl not in existing_tables:
                    continue
                cols = {c["name"] for c in inspector.get_columns(tbl)}
                if "namespace" not in cols:
                    logger.info("Migrating table '%s': adding column 'namespace' (default 'global')", tbl)
                    conn.execute(
                        text(f"ALTER TABLE {tbl} ADD COLUMN namespace VARCHAR(64) NOT NULL DEFAULT 'global'")
                    )

    def session(self) -> Session:
        return self.SessionLocal()

    # --------------------------------------------------
    # Access Token Helpers
    # --------------------------------------------------
    def has_enabled_tokens(self) -> bool:
        with self.session() as db:
            cnt = db.execute(
                select(func.count(AccessToken.id)).where(AccessToken.enabled == True)  # noqa: E712
            ).scalar_one()
            return int(cnt or 0) > 0

    def list_enabled_tokens(self) -> List[AccessToken]:
        with self.session() as db:
            return list(
                db.execute(
                    select(AccessToken).where(AccessToken.enabled == True)  # noqa: E712
                )
                .scalars()
                .all()
            )

    # --------------------------------------------------
    # Linked Scripts Helper (for MCP ctx_read / ctx_match_skills)
    # --------------------------------------------------
    def get_linked_scripts_meta(
        self, asset_ids: Sequence[str], allowed_read_ns: Optional[Sequence[str]] = None
    ) -> Dict[str, List[Dict[str, Any]]]:
        ids = [aid for aid in asset_ids if aid]
        if not ids:
            return {}
        with self.session() as db:
            stmt = select(Script).where(Script.asset_id.in_(ids)).order_by(Script.name.asc())
            if allowed_read_ns is not None and "*" not in allowed_read_ns:
                if not allowed_read_ns:
                    return {}
                stmt = stmt.where(Script.namespace.in_(list(allowed_read_ns)))
            rows = db.execute(stmt).scalars().all()

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            if row.asset_id:
                grouped.setdefault(row.asset_id, []).append(row.to_mcp_meta())
        return grouped

    # --------------------------------------------------
    # Active-Aware Inbox Deduplication Helper
    # --------------------------------------------------
    def find_active_duplicate_inbox(self, db: Session, content_hash: str) -> Optional[InboxItem]:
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
    # Rolling Backup Tables (assets & scripts -> latest -> prev)
    # --------------------------------------------------
    def _table_signature(self, db: Session, model) -> Tuple[int, Optional[datetime]]:
        row = db.execute(select(func.count(model.id), func.max(model.updated_at))).one()
        return int(row[0] or 0), row[1]

    def get_snapshot_status(self) -> Dict[str, Any]:
        with self.session() as db:
            main_cnt, main_max = self._table_signature(db, Asset)
            lat_cnt, lat_max = self._table_signature(db, AssetBakLatest)
            prev_cnt, prev_max = self._table_signature(db, AssetBakPrev)
            assets_changed = (main_cnt != lat_cnt) or (main_max != lat_max)

            s_main_cnt, s_main_max = self._table_signature(db, Script)
            s_lat_cnt, s_lat_max = self._table_signature(db, ScriptBakLatest)
            s_prev_cnt, s_prev_max = self._table_signature(db, ScriptBakPrev)
            scripts_changed = (s_main_cnt != s_lat_cnt) or (s_main_max != s_lat_max)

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
                "has_unsaved_changes": assets_changed or scripts_changed,
                "scripts": {
                    "main": {
                        "table": "scripts",
                        "count": s_main_cnt,
                        "max_updated_at": s_main_max.isoformat() if s_main_max else None,
                    },
                    "latest": {
                        "table": "scripts_bak_latest",
                        "count": s_lat_cnt,
                        "max_updated_at": s_lat_max.isoformat() if s_lat_max else None,
                    },
                    "prev": {
                        "table": "scripts_bak_prev",
                        "count": s_prev_cnt,
                        "max_updated_at": s_prev_max.isoformat() if s_prev_max else None,
                    },
                    "has_unsaved_changes": scripts_changed,
                },
            }

    def run_rolling_snapshot(self, force: bool = False) -> Dict[str, Any]:
        """Atomically rotate latest -> prev and copy main -> latest for both assets and scripts."""
        with self.session() as db:
            a_main_sig = self._table_signature(db, Asset)
            a_lat_sig = self._table_signature(db, AssetBakLatest)
            s_main_sig = self._table_signature(db, Script)
            s_lat_sig = self._table_signature(db, ScriptBakLatest)

            if not force and a_main_sig[0] == 0 and a_lat_sig[0] > 0:
                return {
                    "rotated": False,
                    "reason": (
                        "Skipped snapshot: main assets table is empty while latest backup has "
                        f"{a_lat_sig[0]} rows. Use force=true to override."
                    ),
                    "main_count": a_main_sig[0],
                    "latest_count": a_lat_sig[0],
                    "scripts_main_count": s_main_sig[0],
                    "scripts_latest_count": s_lat_sig[0],
                }

            if not force and s_main_sig[0] == 0 and s_lat_sig[0] > 0:
                return {
                    "rotated": False,
                    "reason": (
                        "Skipped snapshot: main scripts table is empty while latest scripts backup has "
                        f"{s_lat_sig[0]} rows. Use force=true to override."
                    ),
                    "main_count": a_main_sig[0],
                    "latest_count": a_lat_sig[0],
                    "scripts_main_count": s_main_sig[0],
                    "scripts_latest_count": s_lat_sig[0],
                }

            if not force and a_main_sig == a_lat_sig and s_main_sig == s_lat_sig:
                return {
                    "rotated": False,
                    "reason": "No changes detected since latest snapshot.",
                    "main_count": a_main_sig[0],
                    "latest_count": a_lat_sig[0],
                    "scripts_main_count": s_main_sig[0],
                    "scripts_latest_count": s_lat_sig[0],
                }

            # Rotate assets
            a_latest_rows = db.execute(select(AssetBakLatest)).scalars().all()
            a_main_rows = db.execute(select(Asset)).scalars().all()
            a_latest_payload = [{col: getattr(r, col) for col in ASSET_COLUMN_NAMES} for r in a_latest_rows]
            a_main_payload = [{col: getattr(r, col) for col in ASSET_COLUMN_NAMES} for r in a_main_rows]

            db.execute(delete(AssetBakPrev))
            if a_latest_payload:
                db.execute(insert(AssetBakPrev), a_latest_payload)
            db.execute(delete(AssetBakLatest))
            if a_main_payload:
                db.execute(insert(AssetBakLatest), a_main_payload)

            # Rotate scripts
            s_latest_rows = db.execute(select(ScriptBakLatest)).scalars().all()
            s_main_rows = db.execute(select(Script)).scalars().all()
            s_latest_payload = [{col: getattr(r, col) for col in SCRIPT_COLUMN_NAMES} for r in s_latest_rows]
            s_main_payload = [{col: getattr(r, col) for col in SCRIPT_COLUMN_NAMES} for r in s_main_rows]

            db.execute(delete(ScriptBakPrev))
            if s_latest_payload:
                db.execute(insert(ScriptBakPrev), s_latest_payload)
            db.execute(delete(ScriptBakLatest))
            if s_main_payload:
                db.execute(insert(ScriptBakLatest), s_main_payload)

            db.commit()
            return {
                "rotated": True,
                "reason": "Snapshot rotated successfully.",
                "latest_count": len(a_main_payload),
                "prev_count": len(a_latest_payload),
                "scripts_latest_count": len(s_main_payload),
                "scripts_prev_count": len(s_latest_payload),
            }

    def _resolve_backup_model(self, target: str):
        if target == "latest":
            return AssetBakLatest
        if target == "prev":
            return AssetBakPrev
        raise ValueError("Backup target must be 'latest' or 'prev'.")

    def _resolve_script_backup_model(self, target: str):
        if target == "latest":
            return ScriptBakLatest
        if target == "prev":
            return ScriptBakPrev
        raise ValueError("Backup target must be 'latest' or 'prev'.")

    def diff_with_snapshot(self, target: str = "latest") -> Dict[str, Any]:
        bak_model = self._resolve_backup_model(target)
        s_bak_model = self._resolve_script_backup_model(target)
        with self.session() as db:
            main_map = {r.id: r.to_dict() for r in db.execute(select(Asset)).scalars().all()}
            bak_map = {r.id: r.to_dict() for r in db.execute(select(bak_model)).scalars().all()}
            s_main_map = {r.id: r.to_dict(include_content=True) for r in db.execute(select(Script)).scalars().all()}
            s_bak_map = {r.id: r.to_dict(include_content=True) for r in db.execute(select(s_bak_model)).scalars().all()}

        added, removed, modified = [], [], []
        compare_keys = ("namespace", "type", "domain", "title", "summary", "content", "tags", "triggers", "status")
        for aid, cur in main_map.items():
            if aid not in bak_map:
                added.append({"id": aid, "current": cur, "backup": None})
            else:
                old = bak_map[aid]
                changed_fields = [k for k in compare_keys if cur.get(k) != old.get(k)]
                if changed_fields:
                    modified.append({"id": aid, "changed_fields": changed_fields, "current": cur, "backup": old})
        for aid, old in bak_map.items():
            if aid not in main_map:
                removed.append({"id": aid, "current": None, "backup": old})

        s_added, s_removed, s_modified = [], [], []
        s_compare = ("namespace", "domain", "name", "asset_id", "runtime", "summary", "content_hash")
        for sid, cur in s_main_map.items():
            if sid not in s_bak_map:
                s_added.append({"id": sid, "current": cur, "backup": None})
            else:
                old = s_bak_map[sid]
                changed_fields = [k for k in s_compare if cur.get(k) != old.get(k)]
                if changed_fields:
                    s_modified.append({"id": sid, "changed_fields": changed_fields, "current": cur, "backup": old})
        for sid, old in s_bak_map.items():
            if sid not in s_main_map:
                s_removed.append({"id": sid, "current": None, "backup": old})

        return {
            "target": target,
            "summary": {"added": len(added), "modified": len(modified), "removed": len(removed)},
            "added": added,
            "modified": modified,
            "removed": removed,
            "scripts_diff": {
                "summary": {"added": len(s_added), "modified": len(s_modified), "removed": len(s_removed)},
                "added": s_added,
                "modified": s_modified,
                "removed": s_removed,
            },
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
        s_bak_model = self._resolve_script_backup_model(target)
        with self.session() as db:
            a_rows = db.execute(select(bak_model)).scalars().all()
            a_payload = [{col: getattr(r, col) for col in ASSET_COLUMN_NAMES} for r in a_rows]
            db.execute(delete(Asset))
            if a_payload:
                db.execute(insert(Asset), a_payload)

            s_rows = db.execute(select(s_bak_model)).scalars().all()
            s_payload = [{col: getattr(r, col) for col in SCRIPT_COLUMN_NAMES} for r in s_rows]
            db.execute(delete(Script))
            if s_payload:
                db.execute(insert(Script), s_payload)

            db.commit()
            return {
                "restored_count": len(a_payload),
                "scripts_restored_count": len(s_payload),
                "target": target,
            }

    # --------------------------------------------------
    # JSON v2 Export & v1/v2 Compatible Import
    # --------------------------------------------------
    def export_json_bundle(self, allowed_read_ns: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        with self.session() as db:
            a_stmt = select(Asset).order_by(Asset.updated_at.desc())
            s_stmt = select(Script).order_by(Script.updated_at.desc())
            if allowed_read_ns is not None and "*" not in allowed_read_ns:
                ns_list = list(allowed_read_ns)
                if not ns_list:
                    assets, scripts = [], []
                else:
                    assets = [
                        r.to_dict(include_content=True)
                        for r in db.execute(a_stmt.where(Asset.namespace.in_(ns_list))).scalars().all()
                    ]
                    scripts = [
                        r.to_dict(include_content=True)
                        for r in db.execute(s_stmt.where(Script.namespace.in_(ns_list))).scalars().all()
                    ]
            else:
                assets = [r.to_dict(include_content=True) for r in db.execute(a_stmt).scalars().all()]
                scripts = [r.to_dict(include_content=True) for r in db.execute(s_stmt).scalars().all()]

        return {
            "format": "mcp-context-hub-export-v2",
            "exported_at": utcnow().isoformat(),
            "count": len(assets),
            "scripts_count": len(scripts),
            "assets": assets,
            "scripts": scripts,
        }

    def import_json_bundle(
        self,
        bundle: Dict[str, Any],
        mode: str = "merge",
        allowed_write_ns: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Import JSON export (v1 & v2 compatible). mode='merge' upserts; mode='replace' clears tables first."""
        items = bundle.get("assets")
        if not isinstance(items, list):
            raise ValueError("Invalid JSON bundle: missing 'assets' list.")

        raw_scripts = bundle.get("scripts")
        if raw_scripts is None:
            raw_scripts = []
        if not isinstance(raw_scripts, list):
            raise ValueError("Invalid JSON bundle: 'scripts' must be a list if present.")

        def _check_write_ns(ns: str) -> None:
            if allowed_write_ns is not None and "*" not in allowed_write_ns:
                if ns not in allowed_write_ns:
                    raise PermissionError(f"Write access denied for namespace '{ns}'.")

        for raw in items:
            if isinstance(raw, dict) and raw.get("title"):
                _check_write_ns(normalize_namespace(raw.get("namespace")))
        for raw in raw_scripts:
            if isinstance(raw, dict) and raw.get("name"):
                _check_write_ns(normalize_namespace(raw.get("namespace")))

        imported = 0
        updated = 0
        scripts_imported = 0
        scripts_updated = 0
        now = utcnow()

        with self.session() as db:
            if mode == "replace":
                db.execute(delete(Asset))
                db.execute(delete(Script))

            for raw in items:
                if not isinstance(raw, dict) or not raw.get("title"):
                    continue
                aid = str(raw.get("id") or new_id())[:36]
                ns = normalize_namespace(raw.get("namespace"))
                atype = raw.get("type") if raw.get("type") in VALID_ASSET_TYPES else "fact"
                astatus = raw.get("status") if raw.get("status") in VALID_ASSET_STATUSES else "active"
                domain = str(raw.get("domain") or "global").strip()[:64] or "global"
                title = str(raw.get("title")).strip()[:255]
                summary = str(raw.get("summary") or "").strip()[:500]
                content = str(raw.get("content") or "")
                tags = dumps_list(
                    raw.get("tags") if isinstance(raw.get("tags"), list) else loads_list(str(raw.get("tags") or ""))
                )
                triggers = dumps_list(
                    raw.get("triggers")
                    if isinstance(raw.get("triggers"), list)
                    else loads_list(str(raw.get("triggers") or ""))
                )
                source = str(raw.get("source") or "import").strip()[:64]

                existing = db.get(Asset, aid)
                if existing:
                    _check_write_ns(existing.namespace or "global")
                    existing.namespace = ns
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
                            namespace=ns,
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

            for raw in raw_scripts:
                if not isinstance(raw, dict) or not raw.get("name"):
                    continue
                sid = str(raw.get("id") or new_id())[:36]
                ns = normalize_namespace(raw.get("namespace"))
                sname = validate_script_name(str(raw.get("name")))
                domain = str(raw.get("domain") or "global").strip()[:64] or "global"
                asset_id = str(raw.get("asset_id")).strip()[:36] if raw.get("asset_id") else None
                runtime = str(raw.get("runtime") or "").strip()[:64]
                summary = str(raw.get("summary") or "").strip()[:500]
                content = str(raw.get("content") or "")
                chash = compute_sha256(content)

                existing = db.get(Script, sid)
                if not existing:
                    existing = db.execute(
                        select(Script).where(Script.namespace == ns, Script.name == sname)
                    ).scalar_one_or_none()

                if existing:
                    _check_write_ns(existing.namespace or "global")
                    existing.namespace = ns
                    existing.domain = domain
                    existing.name = sname
                    existing.asset_id = asset_id
                    existing.runtime = runtime
                    existing.summary = summary
                    existing.content = content
                    existing.content_hash = chash
                    existing.updated_at = now
                    scripts_updated += 1
                else:
                    db.add(
                        Script(
                            id=sid,
                            namespace=ns,
                            domain=domain,
                            name=sname,
                            asset_id=asset_id,
                            runtime=runtime,
                            summary=summary,
                            content=content,
                            content_hash=chash,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    scripts_imported += 1

            db.commit()

        return {
            "imported": imported,
            "updated": updated,
            "scripts_imported": scripts_imported,
            "scripts_updated": scripts_updated,
            "mode": mode,
        }
