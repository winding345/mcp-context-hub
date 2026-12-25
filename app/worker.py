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
from sqlalchemy import select, update

from app.config import Settings
from app.database import (
    Asset,
    DatabaseManager,
    InboxItem,
    VALID_ASSET_TYPES,
    dumps_list,
    loads_list,
    new_id,
    normalize_namespace,
    utcnow,
)
from app.search import InMemorySearchIndex

logger = logging.getLogger("mcp_context_hub.worker")

_SECRET_PATTERNS = [
    re.compile(r"sk-[a-zA-Z0-9_\-]{20,}"),
    re.compile(r"ghp_[a-zA-Z0-9]{20,}"),
    re.compile(r"github_pat_[a-zA-Z0-9_]{20,}"),
    re.compile(r"glpat-[a-zA-Z0-9\-_]{20,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[baprs]-[0-9a-zA-Z\-]{10,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?:mysql|postgres|postgresql|mongodb|redis)(?:\+[a-z0-9]+)?://[^:\s/@]+:[^@\s/]+@"),
]

_PREFIX_RULES: List[Tuple[str, re.Pattern]] = [
    ("pitfall", re.compile(r"^(?:#*\s*)?(?:踩坑(?:记录|复盘|总结)?|坑点|避坑|故障排查|pitfall)\s*[:：\-]", re.I)),
    ("rule", re.compile(r"^(?:#*\s*)?(?:规则|红线|规范|铁律|禁令|rule)\s*[:：\-]", re.I)),
    ("skill", re.compile(r"^(?:#*\s*)?(?:技能|脚本(?:用法)?|操作手册|流程|sop|skill)\s*[:：\-]", re.I)),
    ("decision", re.compile(r"^(?:#*\s*)?(?:adr[\s\-]*\d*|架构决策|技术选型|决策|decision)\s*[:：\-]", re.I)),
    ("fact", re.compile(r"^(?:#*\s*)?(?:事实|背景|说明|fact)\s*[:：\-]", re.I)),
]

_WEIGHTED_KEYWORDS: Dict[str, List[Tuple[str, float]]] = {
    "rule": [
        ("严禁", 3.5),
        ("禁止", 3.0),
        ("红线", 3.5),
        ("铁律", 3.5),
        ("规范", 2.5),
        ("must not", 3.0),
        ("forbidden", 3.0),
        ("never ", 2.2),
        ("必须", 1.0),
        ("always ", 1.0),
    ],
    "pitfall": [
        ("踩坑", 4.0),
        ("坑点", 3.5),
        ("避坑", 3.5),
        ("报错", 3.0),
        ("异常", 2.5),
        ("故障", 2.5),
        ("死锁", 2.5),
        ("内存泄漏", 3.0),
        ("pitfall", 4.0),
        ("workaround", 3.0),
        ("traceback", 3.0),
        ("exception", 2.5),
        ("database is locked", 3.5),
        ("timeout", 2.0),
        ("超时", 2.0),
        ("修复", 1.5),
        ("error", 1.5),
        ("bug", 2.0),
    ],
    "skill": [
        ("操作手册", 3.5),
        ("脚本", 3.0),
        ("命令模板", 3.5),
        ("用法", 2.5),
        ("步骤", 2.2),
        ("workflow", 3.0),
        ("how to", 2.5),
        ("```bash", 2.5),
        ("```sh", 2.5),
        ("python ", 2.0),
        ("--dry-run", 2.0),
        ("script", 2.5),
        ("cli", 1.5),
    ],
    "decision": [
        ("adr", 3.5),
        ("选型", 3.5),
        ("架构决策", 4.0),
        ("方案对比", 3.5),
        ("trade-off", 3.5),
        ("decision", 3.0),
        ("架构", 2.0),
        ("决策", 2.5),
        ("权衡", 2.5),
        ("chosen", 2.0),
    ],
}

_GLOB_RE = re.compile(r"(?:\*\.[a-zA-Z0-9]{1,8}|Dockerfile|Makefile|package\.json|requirements\.txt|pom\.xml)")
_HASHTAG_RE = re.compile(r"(?:^|\s)#([a-zA-Z0-9_\-\u4e00-\u9fff]{2,24})")
_BACKTICK_RE = re.compile(r"`([a-zA-Z0-9_.\-]{2,32})`")


def compute_content_hash(domain: str, raw_content: str, namespace: str = "global") -> str:
    ns_norm = normalize_namespace(namespace).lower()
    dom_norm = (domain or "global").strip().lower() or "global"
    body_norm = " ".join(raw_content.strip().split())
    return hashlib.sha256(f"{ns_norm}::{dom_norm}::{body_norm}".encode("utf-8")).hexdigest()


def contains_secret(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_PATTERNS)


def extract_text_from_jsonl_record(obj: Any) -> List[str]:
    out: List[str] = []

    def _collect(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if s:
                out.append(s)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    s = item.strip()
                    if s:
                        out.append(s)
                elif isinstance(item, dict):
                    if "text" in item and isinstance(item["text"], str):
                        s = item["text"].strip()
                        if s:
                            out.append(s)
                    elif "content" in item:
                        _collect(item["content"])
        elif isinstance(val, dict):
            if "content" in val:
                _collect(val["content"])
            if "text" in val and isinstance(val["text"], str):
                s = val["text"].strip()
                if s:
                    out.append(s)
            if "parts" in val:
                _collect(val["parts"])

    if not isinstance(obj, dict):
        return out

    if "message" in obj:
        _collect(obj["message"])
    if "payload" in obj:
        _collect(obj["payload"])
    if "content" in obj:
        _collect(obj["content"])
    if "text" in obj and isinstance(obj["text"], str):
        _collect(obj["text"])
    if "parts" in obj:
        _collect(obj["parts"])

    return out


def classify_by_rules(
    raw_content: str,
    domain: str,
    suggested_type: Optional[str] = None,
    title_hint: Optional[str] = None,
    namespace: str = "global",
) -> Dict[str, Any]:
    text = raw_content.strip()
    lowered = text.lower()
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")

    asset_type: Optional[str] = None
    reason = "Classified via deterministic rules"

    if suggested_type and suggested_type in VALID_ASSET_TYPES:
        asset_type = suggested_type
        reason = f"Used explicit suggested_type '{suggested_type}'"
    else:
        for candidate, pattern in _PREFIX_RULES:
            if pattern.match(first_line):
                asset_type = candidate
                reason = f"Matched explicit prefix for '{candidate}'"
                break

        if asset_type is None:
            scores: Dict[str, float] = {k: 0.0 for k in _WEIGHTED_KEYWORDS}
            for cat, pairs in _WEIGHTED_KEYWORDS.items():
                for kw, weight in pairs:
                    if kw in lowered:
                        scores[cat] += weight
            best_cat = max(scores, key=lambda k: scores[k])
            if scores[best_cat] > 0:
                asset_type = best_cat
                reason = f"Matched weighted keywords for '{best_cat}' (score={scores[best_cat]:.1f})"
            else:
                asset_type = "fact"
                reason = "Defaulted to 'fact' (no strong category signals)"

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
        "namespace": normalize_namespace(namespace),
        "type": asset_type,
        "domain": domain or "global",
        "title": title,
        "summary": summary,
        "content": text,
        "tags": tags[:8],
        "triggers": triggers[:8],
        "reason": reason,
    }


def classify_by_ai(
    settings: Settings,
    raw_content: str,
    domain: str,
    suggested_type: Optional[str],
    title_hint: Optional[str],
    similar_assets: List[Dict[str, Any]],
    namespace: str = "global",
) -> Dict[str, Any]:
    existing_ctx = json.dumps(similar_assets, ensure_ascii=False, indent=2)
    system_prompt = (
        "You are a strict context librarian and quality reviewer for a shared developer AI hub (MCP Context Hub). "
        "Classify the incoming note into one of: rule, skill, fact, decision, pitfall. "
        "Compare it against ALL existing active assets in the SAME namespace (even across different domains!) "
        "and choose an action:\n"
        "- ADD: genuinely new knowledge or skill\n"
        "- UPDATE: refines, corrects, or enriches an existing asset (provide target_id from the given list; "
        "keep the existing asset's specific domain unless clearly wrong)\n"
        "- SUPERSEDE: contradicts or replaces an outdated asset (provide target_id; the old one will be archived)\n"
        "- NOOP: duplicate, one-off chatter, or trivial noise (provide target_id if duplicate)\n\n"
        "Skill format & quality review (when type='skill'):\n"
        "- Ensure summary (<= 160 chars) states clearly WHEN to use this skill.\n"
        "- Ensure triggers are concrete, high-signal Chinese/English keywords (CLI names, error messages, task intents).\n"
        "- Structure content cleanly with prerequisites, actionable steps/commands, and pitfalls/verification.\n"
        "- Do NOT strip useful commands, fixed recipient lists, IDs, paths, or concrete parameters; only strip "
        "conversational fluff or temporary log dumps. Never silently drop non-secret facts — if you notice "
        "likely PII, hard-coded lists, or stale/deprecated references, keep them intact and flag them in `reason`.\n"
        "- If the note pastes a large reusable script inline (> ~40 lines of code), note in `reason` that it "
        "should be uploaded via /api/scripts instead of stuffed into LLM context.\n"
        "- If you notice likely stale/deprecated references or missing key details, flag them clearly in `reason`.\n\n"
        "Domain refinement:\n"
        "- If incoming domain is 'global' but the note clearly belongs to a specific domain (e.g., matching an existing "
        "asset's domain or a clear topic like backend/frontend/database/devops/infra/workflow), set `domain` accordingly.\n\n"
        "Return ONLY valid JSON with keys: action, target_id, type, domain, title, summary, content, tags, triggers, reason."
    )
    user_prompt = (
        f"Namespace: {namespace}\n"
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

    refined_domain = str(parsed.get("domain") or domain or "global").strip()[:64] or (domain or "global")
    return {
        "action": action,
        "target_id": parsed.get("target_id"),
        "namespace": normalize_namespace(namespace),
        "type": atype,
        "domain": refined_domain,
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
      1. Async inbox ingestion queue (auto-ingest or manual-approve mode)
      2. Daily idle rolling snapshot (assets & scripts -> latest -> prev)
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
        logger.info("BackgroundWorker started (inbox_auto_ingest=%s).", self.settings.inbox_auto_ingest)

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
            db.execute(
                update(InboxItem)
                .where(InboxItem.status == "processing")
                .values(status="pending", process_note="Recovered from interrupted processing")
            )
            db.commit()

            if not self.settings.inbox_auto_ingest:
                return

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
            namespace = normalize_namespace(item.namespace)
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
            # Search across the entire namespace (not locked to domain) so notes submitted
            # under 'global' can still merge into existing domain-specific assets.
            # Namespace ACL boundary remains strictly enforced via allowed_ns=[namespace].
            similar = self.search_index.search(
                raw_content[:300], domain=None, limit=8, allowed_ns=[namespace]
            )
            try:
                plan = classify_by_ai(
                    self.settings,
                    raw_content,
                    domain,
                    suggested_type,
                    title_hint,
                    similar,
                    namespace=namespace,
                )
            except Exception as exc:
                logger.warning("AI classification failed, falling back to rules: %s", exc)
                plan = classify_by_rules(
                    raw_content, domain, suggested_type, title_hint, namespace=namespace
                )
                plan["reason"] = f"Rule fallback (AI error: {exc})"
        else:
            plan = classify_by_rules(
                raw_content, domain, suggested_type, title_hint, namespace=namespace
            )

        now = utcnow()
        action = plan["action"]
        created_or_updated_asset: Optional[Asset] = None
        archived_old_id: Optional[str] = None
        guard_note = ""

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
                if (
                    existing
                    and existing.status == "active"
                    and (existing.namespace or "global") == namespace
                ):
                    existing.type = plan["type"]
                    # Preserve an existing specific domain when merging from a generic submission
                    if existing.domain == "global" and plan.get("domain") and plan["domain"] != "global":
                        existing.domain = plan["domain"][:64]
                    existing.title = plan["title"]
                    existing.summary = plan["summary"]
                    existing.content = plan["content"]
                    existing.tags = dumps_list(plan.get("tags"))
                    existing.triggers = dumps_list(plan.get("triggers"))
                    existing.updated_at = now
                    created_or_updated_asset = existing
                else:
                    action = "ADD"
                    guard_note = " [fallback ADD: target missing, archived, or cross-namespace]"

            if action in {"ADD", "SUPERSEDE"}:
                superseded_domain: Optional[str] = None
                if action == "SUPERSEDE" and plan.get("target_id"):
                    old = db.get(Asset, plan["target_id"])
                    if (
                        old
                        and old.status == "active"
                        and (old.namespace or "global") == namespace
                    ):
                        old.status = "archived"
                        old.updated_at = now
                        archived_old_id = old.id
                        superseded_domain = old.domain
                    else:
                        guard_note = (
                            " [supersede target ignored: missing, archived, or cross-namespace]"
                        )

                target_domain = domain
                if domain == "global":
                    if plan.get("domain") and plan["domain"] != "global":
                        target_domain = plan["domain"][:64]
                    elif superseded_domain and superseded_domain != "global":
                        target_domain = superseded_domain

                if action == "ADD" and not (self.settings.ai_enabled and self.settings.ai_api_key):
                    dup = db.execute(
                        select(Asset).where(
                            Asset.status == "active",
                            Asset.namespace == namespace,
                            Asset.domain == target_domain,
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
                        namespace=namespace,
                        type=plan["type"],
                        domain=target_domain,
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
            item.process_note = f"{note_prefix}: {plan.get('reason', '')}{guard_note}"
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
        if now_local.hour >= self.settings.snapshot_hour and self._last_snapshot_date != today:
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
                logger.info("Session scanner recorded %d candidate notes.", found)
        except Exception as exc:
            logger.exception("Session scanner error: %s", exc)

    def scan_session_directories(self) -> int:
        enqueued = 0
        marker_re = re.compile(
            r"(?:^|\n)(?:CTX:|@ctx|\[CTX\]|KB:|@kb|\[KB\])\s*(.+?)(?=\n\n|\Z)", re.S | re.I
        )
        target_ns = normalize_namespace(self.settings.session_scan_namespace)
        target_domain = self.settings.session_scan_domain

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
                    for line in raw_text.splitlines()[-300:]:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            text_chunks.extend(extract_text_from_jsonl_record(obj))
                        except Exception:
                            continue
                else:
                    text_chunks.append(raw_text)

                joined = "\n\n".join(text_chunks)
                matches = [m.strip() for m in marker_re.findall(joined) if len(m.strip()) >= 15]

                for snippet in matches:
                    if contains_secret(snippet):
                        continue
                    chash = compute_content_hash(target_domain, snippet, namespace=target_ns)
                    with self.db_manager.session() as db:
                        already_scanned = db.execute(
                            select(InboxItem.id).where(
                                InboxItem.source == "session-scanner",
                                InboxItem.content_hash == chash,
                            )
                        ).scalar_one_or_none()
                        if already_scanned is not None:
                            continue
                        if self.db_manager.find_active_duplicate_inbox(db, chash) is not None:
                            continue
                        inbox = InboxItem(
                            id=new_id(),
                            namespace=target_ns,
                            domain=target_domain,
                            raw_content=snippet,
                            source="session-scanner",
                            content_hash=chash,
                            status="pending",
                            created_at=utcnow(),
                        )
                        db.add(inbox)
                        db.commit()
                        inbox_id = inbox.id

                    if self.settings.inbox_auto_ingest:
                        self.enqueue(inbox_id)
                    enqueued += 1

        return enqueued
