from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy import select

from app.config import Settings
from app.database import (
    Asset,
    DatabaseManager,
    InboxItem,
    VALID_ASSET_TYPES,
    dumps_list,
    loads_list,
    new_id,
    utcnow,
)
from app.search import InMemorySearchIndex

logger = logging.getLogger("mcp_context_hub.worker")

_SECRET_PATTERNS = [
    re.compile(r"sk-[a-zA-Z0-9]{20,}"),
    re.compile(r"ghp_[a-zA-Z0-9]{20,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
]

_RULE_KEYWORDS = ("严禁", "禁止", "必须", "红线", "规范", "铁律", "must not", "never ", "always ", "forbidden", "rule:")
_SKILL_KEYWORDS = ("步骤", "操作手册", "脚本", "命令", "用法", "workflow", "how to", "script", "cli", "```bash", "```sh", "python ")
_PITFALL_KEYWORDS = ("踩坑", "坑点", "报错", "异常", "超时", "修复", "pitfall", "bug", "error", "exception", "timeout", "workaround")
_DECISION_KEYWORDS = ("架构", "选型", "决策", "决定", "方案对比", "trade-off", "adr", "decision", "chosen")
_GLOB_RE = re.compile(r"(?:\*\.[a-zA-Z0-9]{1,8}|Dockerfile|Makefile|package\.json|requirements\.txt|pom\.xml)")
_HASHTAG_RE = re.compile(r"(?:^|\s)#([a-zA-Z0-9_\-\u4e00-\u9fff]{2,24})")
_BACKTICK_RE = re.compile(r"`([a-zA-Z0-9_.\-]{2,32})`")


def compute_content_hash(domain: str, raw_content: str) -> str:
    norm = f"{domain.strip().lower()}::{' '.join(raw_content.strip().split())}"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def contains_secret(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_PATTERNS)


def classify_by_rules(
    raw_content: str,
    domain: str,
    suggested_type: Optional[str] = None,
    title_hint: Optional[str] = None,
) -> Dict[str, Any]:
    """Fast, deterministic rule-based classifier & field extractor (zero AI cost)."""
    text = raw_content.strip()
    lowered = text.lower()

    if suggested_type and suggested_type in VALID_ASSET_TYPES:
        asset_type = suggested_type
    elif any(k in lowered for k in _RULE_KEYWORDS):
        asset_type = "rule"
    elif any(k in lowered for k in _SKILL_KEYWORDS):
        asset_type = "skill"
    elif any(k in lowered for k in _PITFALL_KEYWORDS):
        asset_type = "pitfall"
    elif any(k in lowered for k in _DECISION_KEYWORDS):
        asset_type = "decision"
    else:
        asset_type = "fact"

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if title_hint and title_hint.strip():
        title = title_hint.strip()[:120]
    elif lines and lines[0].startswith("#"):
        title = lines[0].lstrip("#").strip()[:120]
    elif lines:
        first = re.split(r"[。！？.!?]", lines[0])[0].strip()
        title = (first or lines[0])[:80]
    else:
        title = f"{asset_type.capitalize()} note ({domain})"

    plain = re.sub(r"```[\s\S]*?```", " ", text)
    plain = re.sub(r"[#>*`\[\]]+", "", plain)
    plain = " ".join(plain.split())
    summary = plain[:180] + ("..." if len(plain) > 180 else "")

    tags: List[str] = []
    tags.extend(_HASHTAG_RE.findall(text))
    for bt in _BACKTICK_RE.findall(text):
        if len(tags) < 6 and "/" not in bt and " " not in bt:
            tags.append(bt.lower())

    triggers: List[str] = []
    if asset_type == "skill":
        triggers.extend(_GLOB_RE.findall(text))
        if title and len(title) <= 40:
            triggers.append(title)

    return {
        "action": "ADD",
        "target_id": None,
        "type": asset_type,
        "domain": domain or "global",
        "title": title,
        "summary": summary,
        "content": text,
        "tags": tags[:8],
        "triggers": triggers[:8],
        "reason": "Classified via deterministic rules",
    }


def classify_by_ai(
    settings: Settings,
    raw_content: str,
    domain: str,
    suggested_type: Optional[str],
    title_hint: Optional[str],
    similar_assets: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Optional OpenAI-compatible LLM classifier with four-state decision (ADD/UPDATE/SUPERSEDE/NOOP)."""
    existing_ctx = json.dumps(similar_assets, ensure_ascii=False, indent=2)
    system_prompt = (
        "You are a context librarian for a shared developer AI hub (MCP Context Hub). "
        "Classify the incoming note into one of: rule, skill, fact, decision, pitfall. "
        "Compare it against existing active assets in the same domain and choose an action:\n"
        "- ADD: genuinely new asset\n"
        "- UPDATE: refines/enriches an existing asset (provide target_id)\n"
        "- SUPERSEDE: contradicts/replaces an outdated asset (provide target_id; the old one will be archived)\n"
        "- NOOP: duplicate or trivial noise (provide target_id if duplicate)\n"
        "Return ONLY valid JSON with keys: action, target_id, type, title, summary, content, tags, triggers, reason. "
        "Keep summary under 160 characters. Keep tags and triggers as short string arrays."
    )
    user_prompt = (
        f"Domain: {domain}\n"
        f"Suggested type: {suggested_type or 'none'}\n"
        f"Title hint: {title_hint or 'none'}\n\n"
        f"Existing similar active assets:\n{existing_ctx}\n\n"
        f"Incoming raw note:\n{raw_content}"
    )

    url = f"{settings.ai_base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.ai_api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": settings.ai_model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    with httpx.Client(timeout=settings.ai_timeout) as client:
        resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()

    raw_reply = body["choices"][0]["message"]["content"].strip()
    if raw_reply.startswith("```"):
        raw_reply = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_reply, flags=re.S)
    parsed = json.loads(raw_reply)

    action = str(parsed.get("action", "ADD")).upper()
    if action not in {"ADD", "UPDATE", "SUPERSEDE", "NOOP"}:
        action = "ADD"
    atype = parsed.get("type") if parsed.get("type") in VALID_ASSET_TYPES else (suggested_type or "fact")

    return {
        "action": action,
        "target_id": parsed.get("target_id"),
        "type": atype,
        "domain": domain or "global",
        "title": str(parsed.get("title") or title_hint or "Untitled Note")[:255],
        "summary": str(parsed.get("summary") or "")[:500],
        "content": str(parsed.get("content") or raw_content),
        "tags": parsed.get("tags") if isinstance(parsed.get("tags"), list) else [],
        "triggers": parsed.get("triggers") if isinstance(parsed.get("triggers"), list) else [],
        "reason": str(parsed.get("reason") or "Classified via AI"),
    }


class BackgroundWorker:
    """
    Single background daemon thread handling:
      1. Async inbox ingestion queue (rule-based or optional AI)
      2. Daily idle rolling snapshot (assets -> assets_bak_latest -> assets_bak_prev)
      3. Optional scheduled session directory scanner (off by default)
    """

    def __init__(
        self,
        settings: Settings,
        db_manager: DatabaseManager,
        search_index: InMemorySearchIndex,
    ) -> None:
        self.settings = settings
        self.db_manager = db_manager
        self.search_index = search_index
        self._queue: queue.Queue[str] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_snapshot_date: Optional[date] = None
        self._last_scan_ts: float = 0.0
        self._scanned_offsets: Dict[str, Tuple[float, int]] = {}
        self.processed_count: int = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._load_pending_from_db()
        self._thread = threading.Thread(target=self._run_loop, name="mcp-context-hub-worker", daemon=True)
        self._thread.start()
        logger.info("BackgroundWorker started.")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        logger.info("BackgroundWorker stopped.")

    def enqueue(self, inbox_id: str) -> None:
        self._queue.put(inbox_id)

    def queue_size(self) -> int:
        return self._queue.qsize()

    def _load_pending_from_db(self) -> None:
        with self.db_manager.session() as db:
            rows = (
                db.execute(
                    select(InboxItem.id)
                    .where(InboxItem.status == "pending")
                    .order_by(InboxItem.created_at.asc())
                )
                .scalars()
                .all()
            )
        for iid in rows:
            self._queue.put(iid)

    def _run_loop(self) -> None:
        last_housekeeping = 0.0
        while not self._stop_event.is_set():
            try:
                inbox_id = self._queue.get(timeout=1.0)
                try:
                    self.process_inbox_item(inbox_id)
                finally:
                    self._queue.task_done()
            except queue.Empty:
                pass
            except Exception as exc:
                logger.exception("Worker error while processing inbox item: %s", exc)

            now_ts = time.time()
            if now_ts - last_housekeeping >= 30.0:
                last_housekeeping = now_ts
                self._maybe_run_daily_snapshot()
                self._maybe_scan_sessions(now_ts)

    def process_inbox_item(self, inbox_id: str) -> Optional[Dict[str, Any]]:
        with self.db_manager.session() as db:
            item = db.get(InboxItem, inbox_id)
            if not item or item.status not in {"pending", "failed"}:
                return None
            item.status = "processing"
            db.commit()

            raw_content = item.raw_content
            domain = item.domain or "global"
            suggested_type = item.suggested_type
            title_hint = item.title_hint
            source = item.source

        if contains_secret(raw_content):
            with self.db_manager.session() as db:
                item = db.get(InboxItem, inbox_id)
                if item:
                    item.status = "ignored"
                    item.process_note = "Rejected: potential secret/API key detected."
                    item.processed_at = utcnow()
                    db.commit()
            return None

        plan: Dict[str, Any]
        if self.settings.ai_enabled and self.settings.ai_api_key:
            similar = self.search_index.search(raw_content[:200], domain=domain, limit=5)
            try:
                plan = classify_by_ai(
                    self.settings, raw_content, domain, suggested_type, title_hint, similar
                )
            except Exception as exc:
                logger.warning("AI classification failed, falling back to rules: %s", exc)
                plan = classify_by_rules(raw_content, domain, suggested_type, title_hint)
                plan["reason"] = f"Rule fallback (AI error: {exc})"
        else:
            plan = classify_by_rules(raw_content, domain, suggested_type, title_hint)

        now = utcnow()
        action = plan["action"]
        created_or_updated_asset: Optional[Asset] = None
        archived_old_id: Optional[str] = None

        with self.db_manager.session() as db:
            item = db.get(InboxItem, inbox_id)
            if not item:
                return None

            if action == "NOOP":
                item.status = "ignored"
                item.result_asset_id = plan.get("target_id")
                item.process_note = f"NOOP: {plan.get('reason', 'Duplicate or noise')}"
                item.processed_at = now
                db.commit()
                self.processed_count += 1
                return None

            if action == "UPDATE" and plan.get("target_id"):
                existing = db.get(Asset, plan["target_id"])
                if existing:
                    existing.type = plan["type"]
                    existing.title = plan["title"]
                    existing.summary = plan["summary"]
                    existing.content = plan["content"]
                    existing.tags = dumps_list(plan.get("tags"))
                    existing.triggers = dumps_list(plan.get("triggers"))
                    existing.updated_at = now
                    created_or_updated_asset = existing
                else:
                    action = "ADD"

            if action in {"ADD", "SUPERSEDE"}:
                if action == "SUPERSEDE" and plan.get("target_id"):
                    old = db.get(Asset, plan["target_id"])
                    if old and old.status == "active":
                        old.status = "archived"
                        old.updated_at = now
                        archived_old_id = old.id

                if action == "ADD" and not (self.settings.ai_enabled and self.settings.ai_api_key):
                    dup = db.execute(
                        select(Asset).where(
                            Asset.status == "active",
                            Asset.domain == domain,
                            Asset.title == plan["title"],
                        )
                    ).scalar_one_or_none()
                    if dup:
                        dup.summary = plan["summary"]
                        dup.content = plan["content"]
                        dup.tags = dumps_list(loads_list(dup.tags) + plan.get("tags", []))
                        dup.triggers = dumps_list(loads_list(dup.triggers) + plan.get("triggers", []))
                        dup.updated_at = now
                        created_or_updated_asset = dup
                        action = "UPDATE"

                if created_or_updated_asset is None:
                    created_or_updated_asset = Asset(
                        id=new_id(),
                        type=plan["type"],
                        domain=domain,
                        title=plan["title"],
                        summary=plan["summary"],
                        content=plan["content"],
                        tags=dumps_list(plan.get("tags")),
                        triggers=dumps_list(plan.get("triggers")),
                        status="active",
                        source=source or "mcp",
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(created_or_updated_asset)

            item.status = "done"
            item.result_asset_id = created_or_updated_asset.id if created_or_updated_asset else None
            note_prefix = f"{action}" + (f" (archived {archived_old_id})" if archived_old_id else "")
            item.process_note = f"{note_prefix}: {plan.get('reason', '')}"
            item.processed_at = now
            db.commit()

            if created_or_updated_asset:
                db.refresh(created_or_updated_asset)

        if archived_old_id:
            self.search_index.remove(archived_old_id)
        if created_or_updated_asset:
            self.search_index.upsert(created_or_updated_asset)

        self.processed_count += 1
        return created_or_updated_asset.to_dict() if created_or_updated_asset else None

    def _maybe_run_daily_snapshot(self) -> None:
        if not self.settings.snapshot_enabled:
            return
        now_local = datetime.now()
        today = now_local.date()
        if now_local.hour == self.settings.snapshot_hour and self._last_snapshot_date != today:
            try:
                res = self.db_manager.run_rolling_snapshot(force=False)
                self._last_snapshot_date = today
                logger.info("Daily rolling snapshot check: %s", res)
            except Exception as exc:
                logger.exception("Daily rolling snapshot failed: %s", exc)

    def _maybe_scan_sessions(self, now_ts: float) -> None:
        if not self.settings.session_scanner_enabled or not self.settings.session_scan_dirs:
            return
        interval_sec = self.settings.session_scan_interval_minutes * 60
        if now_ts - self._last_scan_ts < interval_sec:
            return
        self._last_scan_ts = now_ts
        try:
            found = self.scan_session_directories()
            if found:
                logger.info("Session scanner enqueued %d candidate notes.", found)
        except Exception as exc:
            logger.exception("Session scanner error: %s", exc)

    def scan_session_directories(self) -> int:
        """
        Scans configured session export folders (.md / .txt / .jsonl) for explicitly marked
        context blocks (CTX: / @ctx / [CTX]) and submits them into the standard inbox queue.
        """
        enqueued = 0
        marker_re = re.compile(
            r"(?:^|\n)(?:CTX:|@ctx|\[CTX\]|KB:|@kb|\[KB\])\s*(.+?)(?=\n\n|\Z)", re.S | re.I
        )

        for raw_dir in self.settings.session_scan_dirs:
            base = Path(raw_dir).expanduser()
            if not base.exists() or not base.is_dir():
                continue

            for path in base.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in {".md", ".txt", ".jsonl"}:
                    continue
                stat = path.stat()
                key = str(path.resolve())
                prev = self._scanned_offsets.get(key)
                if prev and prev[0] == stat.st_mtime and prev[1] == stat.st_size:
                    continue

                try:
                    raw_text = path.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue

                self._scanned_offsets[key] = (stat.st_mtime, stat.st_size)

                text_chunks: List[str] = []
                if path.suffix.lower() == ".jsonl":
                    for line in raw_text.splitlines()[-200:]:
                        try:
                            obj = json.loads(line)
                            content = obj.get("content") or obj.get("text") or ""
                            if isinstance(content, str) and content.strip():
                                text_chunks.append(content)
                        except Exception:
                            continue
                else:
                    text_chunks.append(raw_text)

                joined = "\n\n".join(text_chunks)
                matches = [m.strip() for m in marker_re.findall(joined) if len(m.strip()) >= 15]

                for snippet in matches:
                    chash = compute_content_hash(self.settings.session_scan_domain, snippet)
                    with self.db_manager.session() as db:
                        exists = db.execute(
                            select(InboxItem.id).where(InboxItem.content_hash == chash)
                        ).scalar_one_or_none()
                        if exists:
                            continue
                        inbox = InboxItem(
                            id=new_id(),
                            domain=self.settings.session_scan_domain,
                            raw_content=snippet,
                            source="session-scanner",
                            content_hash=chash,
                            status="pending",
                            created_at=utcnow(),
                        )
                        db.add(inbox)
                        db.commit()
                        self.enqueue(inbox.id)
                        enqueued += 1

        return enqueued
