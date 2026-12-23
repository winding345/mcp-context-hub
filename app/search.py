from __future__ import annotations

import fnmatch
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select

from app.database import Asset, DatabaseManager, loads_list

try:
    import jieba  # type: ignore

    _HAS_JIEBA = True
except ImportError:
    _HAS_JIEBA = False

_ASCII_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.\-/]*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_GLOB_CHARS = set("*?[")
_CONTENT_INDEX_MAX_CHARS = 8000


def tokenize(text: str) -> List[str]:
    if not text:
        return []
    tokens: List[str] = []
    lowered = text.lower()

    for m in _ASCII_TOKEN_RE.findall(lowered):
        tokens.append(m)
        parts = re.split(r"[_.\-/]+", m)
        if len(parts) > 1:
            tokens.extend(p for p in parts if len(p) >= 2)

    for run in _CJK_RUN_RE.findall(lowered):
        if _HAS_JIEBA:
            tokens.extend(w for w in jieba.cut_for_search(run) if w.strip())
        else:
            if len(run) == 1:
                tokens.append(run)
            else:
                for i in range(len(run) - 1):
                    tokens.append(run[i : i + 2])
    return tokens


def _ns_allowed(doc_ns: str, allowed_ns: Optional[Sequence[str]]) -> bool:
    if allowed_ns is None or "*" in allowed_ns:
        return True
    return doc_ns in allowed_ns


@dataclass
class IndexedDoc:
    id: str
    namespace: str
    type: str
    domain: str
    title: str
    summary: str
    tags: List[str]
    triggers: List[str]
    updated_at: str
    term_weights: Counter = field(default_factory=Counter)
    doc_len: float = 0.0
    raw_blob: str = ""
    content_lower: str = ""


class InMemorySearchIndex:
    """
    Database-agnostic, thread-safe multi-layer retrieval index with hard namespace ACL filtering.
    Scripts are NEVER indexed here (zero BM25 pollution and zero LLM token waste).
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._docs: Dict[str, IndexedDoc] = {}
        self._df: Counter = Counter()
        self._avg_len: float = 1.0

    def _build_doc(self, asset: Asset) -> IndexedDoc:
        tags = loads_list(asset.tags)
        triggers = loads_list(asset.triggers)
        content_slice = (asset.content or "")[:_CONTENT_INDEX_MAX_CHARS]

        weights: Counter = Counter()
        for t in tokenize(asset.title):
            weights[t] += 3.0
        for t in tokenize(" ".join(tags)):
            weights[t] += 2.5
        for t in tokenize(" ".join(triggers)):
            weights[t] += 2.5
        for t in tokenize(asset.summary):
            weights[t] += 1.5
        for t in tokenize(content_slice):
            weights[t] += 0.5

        doc_len = sum(weights.values()) or 1.0
        raw_blob = " ".join([asset.title, asset.summary, " ".join(tags), " ".join(triggers)]).lower()
        return IndexedDoc(
            id=asset.id,
            namespace=asset.namespace or "global",
            type=asset.type,
            domain=asset.domain,
            title=asset.title,
            summary=asset.summary,
            tags=tags,
            triggers=triggers,
            updated_at=asset.updated_at.isoformat() if asset.updated_at else "",
            term_weights=weights,
            doc_len=doc_len,
            raw_blob=raw_blob,
            content_lower=content_slice.lower(),
        )

    def _recompute_stats(self) -> None:
        df: Counter = Counter()
        total_len = 0.0
        for doc in self._docs.values():
            for term in doc.term_weights.keys():
                df[term] += 1
            total_len += doc.doc_len
        self._df = df
        self._avg_len = (total_len / len(self._docs)) if self._docs else 1.0

    def rebuild(self, db_manager: DatabaseManager) -> int:
        with db_manager.session() as db:
            rows = db.execute(select(Asset).where(Asset.status == "active")).scalars().all()
        with self._lock:
            self._docs = {row.id: self._build_doc(row) for row in rows}
            self._recompute_stats()
            return len(self._docs)

    def upsert(self, asset: Asset) -> None:
        with self._lock:
            if asset.status != "active":
                self._docs.pop(asset.id, None)
            else:
                self._docs[asset.id] = self._build_doc(asset)
            self._recompute_stats()

    def remove(self, asset_id: str) -> None:
        with self._lock:
            if asset_id in self._docs:
                del self._docs[asset_id]
                self._recompute_stats()

    def list_domains(self, allowed_ns: Optional[Sequence[str]] = None) -> List[str]:
        with self._lock:
            domains = sorted(
                {doc.domain for doc in self._docs.values() if _ns_allowed(doc.namespace, allowed_ns)}
            )
            if "global" not in domains:
                domains.insert(0, "global")
            return domains

    def list_namespaces(self, allowed_ns: Optional[Sequence[str]] = None) -> List[str]:
        with self._lock:
            found = {doc.namespace for doc in self._docs.values() if _ns_allowed(doc.namespace, allowed_ns)}
            if allowed_ns is None or "*" in allowed_ns:
                found.add("global")
            else:
                for ns in allowed_ns:
                    if ns and ns != "*":
                        found.add(ns)
            return sorted(found)

    def stats(self, allowed_ns: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        with self._lock:
            visible = [d for d in self._docs.values() if _ns_allowed(d.namespace, allowed_ns)]
            by_type: Counter = Counter(d.type for d in visible)
            by_domain: Counter = Counter(d.domain for d in visible)
            by_namespace: Counter = Counter(d.namespace for d in visible)
            return {
                "indexed_active_count": len(visible),
                "by_type": dict(by_type),
                "by_domain": dict(by_domain),
                "by_namespace": dict(by_namespace),
                "tokenizer": "jieba+ascii" if _HAS_JIEBA else "cjk-bigram+ascii",
            }

    def get_rules(
        self,
        domain: str = "global",
        allowed_ns: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        target_domain = (domain or "global").strip() or "global"
        with self._lock:
            matched = [
                d
                for d in self._docs.values()
                if d.type == "rule"
                and _ns_allowed(d.namespace, allowed_ns)
                and (d.domain == target_domain or d.domain == "global")
            ]
        matched.sort(key=lambda d: d.updated_at, reverse=True)
        matched.sort(key=lambda d: 0 if d.domain == target_domain and target_domain != "global" else 1)
        return [
            {
                "id": d.id,
                "namespace": d.namespace,
                "type": d.type,
                "domain": d.domain,
                "title": d.title,
                "summary": d.summary,
                "tags": d.tags,
            }
            for d in matched
        ]

    def match_skills(
        self,
        query: str = "",
        file_paths: Optional[Sequence[str]] = None,
        domain: Optional[str] = None,
        limit: int = 5,
        allowed_ns: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        q_lower = (query or "").strip().lower()
        q_tokens = set(tokenize(q_lower))
        norm_paths = [str(p).replace("\\", "/").strip() for p in (file_paths or []) if str(p).strip()]
        target_domain = domain.strip() if domain else None

        results = []
        with self._lock:
            candidates = [
                d
                for d in self._docs.values()
                if d.type == "skill"
                and _ns_allowed(d.namespace, allowed_ns)
                and (not target_domain or d.domain == target_domain or d.domain == "global")
            ]

            for doc in candidates:
                score = 0.0
                reasons: List[str] = []

                for trig in doc.triggers:
                    trig_clean = trig.strip()
                    if not trig_clean:
                        continue
                    trig_lower = trig_clean.lower()

                    if any(ch in trig_clean for ch in _GLOB_CHARS) or "." in trig_clean:
                        for fp in norm_paths:
                            base = PurePosixPath(fp).name
                            if fnmatch.fnmatch(fp.lower(), trig_lower) or fnmatch.fnmatch(base.lower(), trig_lower):
                                score += 6.0
                                reasons.append(f"file:{trig_clean}")
                                break

                    if q_lower and (trig_lower in q_lower or q_lower in trig_lower):
                        score += 5.0
                        reasons.append(f"trigger:{trig_clean}")
                    elif q_tokens:
                        trig_tokens = set(tokenize(trig_lower))
                        overlap = q_tokens & trig_tokens
                        if overlap:
                            score += 2.2 * (len(overlap) / max(1, len(trig_tokens)))
                            reasons.append(f"intent:{trig_clean}")

                if q_tokens:
                    overlap_score = sum(
                        min(doc.term_weights[t], 3.0) for t in q_tokens if t in doc.term_weights
                    )
                    if overlap_score > 0:
                        score += overlap_score * 0.6

                if not q_lower and not norm_paths:
                    score = 1.0
                    reasons.append("domain_list")

                if score > 0:
                    if target_domain and doc.domain == target_domain:
                        score += 0.5
                    results.append(
                        {
                            "id": doc.id,
                            "namespace": doc.namespace,
                            "type": doc.type,
                            "domain": doc.domain,
                            "title": doc.title,
                            "summary": doc.summary,
                            "triggers": doc.triggers,
                            "tags": doc.tags,
                            "score": round(score, 3),
                            "matched_reasons": reasons[:4],
                        }
                    )

        results.sort(key=lambda r: r["score"], reverse=True)
        return results[: max(1, min(limit, 15))]

    def search(
        self,
        query: str,
        domain: Optional[str] = None,
        asset_type: Optional[str] = None,
        limit: int = 8,
        allowed_ns: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        q_clean = (query or "").strip()
        q_lower = q_clean.lower()
        q_tokens = tokenize(q_lower)
        target_domain = domain.strip() if domain else None
        target_type = asset_type.strip() if asset_type else None

        with self._lock:
            pool = [
                d
                for d in self._docs.values()
                if _ns_allowed(d.namespace, allowed_ns)
                and (not target_domain or d.domain == target_domain or d.domain == "global")
                and (not target_type or d.type == target_type)
            ]

            if not q_clean:
                pool.sort(key=lambda d: d.updated_at, reverse=True)
                return [
                    {
                        "id": d.id,
                        "namespace": d.namespace,
                        "type": d.type,
                        "domain": d.domain,
                        "title": d.title,
                        "summary": d.summary,
                        "tags": d.tags,
                        "score": 1.0,
                    }
                    for d in pool[: max(1, min(limit, 30))]
                ]

            n_docs = max(1, len(self._docs))
            k1 = 1.5
            b = 0.75
            scored = []

            for doc in pool:
                bm25 = 0.0
                for term in set(q_tokens):
                    tf = doc.term_weights.get(term, 0.0)
                    if tf <= 0:
                        continue
                    df = self._df.get(term, 0)
                    idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
                    denom = tf + k1 * (1.0 - b + b * (doc.doc_len / self._avg_len))
                    bm25 += idf * ((tf * (k1 + 1.0)) / denom)

                if q_lower in doc.title.lower():
                    bm25 += 4.0
                elif q_lower in doc.raw_blob:
                    bm25 += 2.0
                elif len(q_lower) >= 2 and q_lower in doc.content_lower:
                    bm25 += 1.0

                if bm25 > 0:
                    if target_domain and doc.domain == target_domain and target_domain != "global":
                        bm25 *= 1.15
                    scored.append(
                        {
                            "id": doc.id,
                            "namespace": doc.namespace,
                            "type": doc.type,
                            "domain": doc.domain,
                            "title": doc.title,
                            "summary": doc.summary,
                            "tags": doc.tags,
                            "triggers": doc.triggers if doc.type == "skill" else [],
                            "score": round(bm25, 3),
                        }
                    )

        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[: max(1, min(limit, 30))]
