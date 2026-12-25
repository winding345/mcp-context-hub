from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Union

from app import __version__
from app.auth import AuthPrincipal, OPEN_PRINCIPAL
from app.config import Settings
from app.database import (
    Asset,
    DatabaseManager,
    InboxItem,
    VALID_ASSET_TYPES,
    new_id,
    utcnow,
)
from app.search import InMemorySearchIndex
from app.worker import BackgroundWorker, compute_content_hash, contains_secret

MCP_PROTOCOL_VERSION = "2025-03-26"

TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "name": "ctx_get_rules",
        "description": (
            "Fetch all active hard rules and constraints for a domain (plus global rules) within authorized namespaces. "
            "Call this when entering a project/domain to avoid violating team or personal red lines."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {
                    "type": "string",
                    "description": "Project or domain name (default: 'global').",
                    "default": "global",
                },
                "namespace": {
                    "type": "string",
                    "description": "Optional namespace filter (must be allowed by the active token).",
                },
            },
        },
    },
    {
        "name": "ctx_match_skills",
        "description": (
            "Find relevant reusable Skills (SOP workflows and local/remote script contracts) "
            "by user intent query and/or current file paths. Call this BEFORE writing boilerplate scripts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Task intent or keywords (e.g., 'merge csv files', 'deploy docker').",
                    "default": "",
                },
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Current working file paths or filenames (e.g., ['Dockerfile', 'data.csv']).",
                },
                "domain": {
                    "type": "string",
                    "description": "Optional domain filter (always includes 'global').",
                },
                "namespace": {
                    "type": "string",
                    "description": "Optional namespace filter (must be allowed by the active token).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of matched skills to return (1-15).",
                    "default": 5,
                },
            },
        },
    },
    {
        "name": "ctx_search",
        "description": (
            "Multi-layer search across active context assets (rules, skills, facts, decisions, pitfalls). "
            "Returns lightweight summary cards to save context tokens. Use ctx_read(id) to load full content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords, error messages, or topic.",
                },
                "domain": {
                    "type": "string",
                    "description": "Optional domain filter (always includes 'global').",
                },
                "namespace": {
                    "type": "string",
                    "description": "Optional namespace filter (must be allowed by the active token).",
                },
                "type": {
                    "type": "string",
                    "enum": list(VALID_ASSET_TYPES),
                    "description": "Optional asset type filter.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max summary cards to return (1-30, default 8).",
                    "default": 8,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "ctx_read",
        "description": (
            "Read the full Markdown content and metadata of a specific active asset by its ID. "
            "Archived or unauthorized assets are hidden by default. Linked scripts are returned as lightweight download metadata only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "Asset ID returned by ctx_search, ctx_match_skills, or ctx_get_rules.",
                },
                "include_archived": {
                    "type": "boolean",
                    "description": "Set true only if explicitly inspecting an archived historical asset.",
                    "default": False,
                },
            },
            "required": ["id"],
        },
    },
    {
        "name": "ctx_submit",
        "description": (
            "Submit a reusable conclusion, pitfall, architectural decision, rule, or script contract "
            "to the inbox. If you already saw a similar active asset via ctx_search, note in raw_content whether "
            "this refines or replaces it. Depending on INBOX_AUTO_INGEST, it is either queued automatically or awaits manual approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_content": {
                    "type": "string",
                    "description": "Clear Markdown or plain text describing the asset (at least 10 chars, no secrets).",
                },
                "namespace": {
                    "type": "string",
                    "description": "Target namespace (must be writable by the active token).",
                },
                "domain": {
                    "type": "string",
                    "description": "Target project/domain name (default: 'global').",
                    "default": "global",
                },
                "suggested_type": {
                    "type": "string",
                    "enum": list(VALID_ASSET_TYPES),
                    "description": "Optional hint: rule | skill | fact | decision | pitfall.",
                },
                "title_hint": {
                    "type": "string",
                    "description": "Optional concise title suggestion.",
                },
                "source": {
                    "type": "string",
                    "description": "Calling agent name (e.g., 'claude-code', 'codex', 'cursor').",
                    "default": "mcp",
                },
                "force": {
                    "type": "boolean",
                    "description": "Set true to bypass content-hash deduplication and force submission.",
                    "default": False,
                },
            },
            "required": ["raw_content"],
        },
    },
]


class MCPHandler:
    """Lightweight JSON-RPC 2.0 MCP server handler (Streamable HTTP compatible, namespace ACL enforced)."""

    def __init__(
        self,
        settings: Settings,
        db_manager: DatabaseManager,
        search_index: InMemorySearchIndex,
        worker: BackgroundWorker,
    ) -> None:
        self.settings = settings
        self.db_manager = db_manager
        self.search_index = search_index
        self.worker = worker

    def handle_payload(
        self,
        payload: Any,
        principal: AuthPrincipal = OPEN_PRINCIPAL,
        scoped_ns: Optional[str] = None,
    ) -> Union[Dict[str, Any], List[Dict[str, Any]], None]:
        if isinstance(payload, list):
            if not payload:
                return self._err(None, -32600, "Invalid Request: empty batch")
            responses: List[Dict[str, Any]] = []
            for item in payload:
                if not isinstance(item, dict):
                    responses.append(self._err(None, -32600, "Invalid Request: batch item must be an object"))
                    continue
                res = self.handle_jsonrpc(item, principal=principal, scoped_ns=scoped_ns)
                if res is not None:
                    responses.append(res)
            return responses if responses else None

        if isinstance(payload, dict):
            return self.handle_jsonrpc(payload, principal=principal, scoped_ns=scoped_ns)

        return self._err(None, -32600, "Invalid Request: expected JSON object or batch array")

    def handle_jsonrpc(
        self,
        payload: Dict[str, Any],
        principal: AuthPrincipal = OPEN_PRINCIPAL,
        scoped_ns: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(payload, dict):
            return self._err(None, -32600, "Invalid Request")

        req_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params") or {}

        if not isinstance(method, str) or not method:
            return self._err(req_id, -32600, "Invalid Request: missing 'method'")

        if method.startswith("notifications/") or ("id" not in payload):
            return None

        if method == "initialize":
            return self._ok(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "mcp-context-hub", "version": __version__},
                },
            )

        if method == "ping":
            return self._ok(req_id, {})

        if method == "tools/list":
            return self._ok(req_id, {"tools": TOOLS_SPEC})

        if method == "tools/call":
            if not isinstance(params, dict):
                return self._err(req_id, -32602, "Invalid params: expected object")
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return self._err(req_id, -32602, "Invalid params: 'arguments' must be an object")
            result, is_error = self.call_tool(
                str(tool_name or ""), arguments, principal=principal, scoped_ns=scoped_ns
            )
            text_out = json.dumps(result, ensure_ascii=False, indent=2)
            return self._ok(
                req_id,
                {
                    "content": [{"type": "text", "text": text_out}],
                    "isError": is_error,
                },
            )

        return self._err(req_id, -32601, f"Method not found: {method}")

    def _resolve_effective_read_ns(
        self, principal: AuthPrincipal, explicit_ns: Optional[str], scoped_ns: Optional[str]
    ) -> Optional[List[str]]:
        target = (explicit_ns or "").strip() or (scoped_ns or "").strip() or None
        return principal.effective_read_ns(target)

    def call_tool(
        self,
        name: str,
        args: Dict[str, Any],
        principal: AuthPrincipal = OPEN_PRINCIPAL,
        scoped_ns: Optional[str] = None,
    ) -> tuple[Dict[str, Any], bool]:
        try:
            if name == "ctx_get_rules":
                domain = str(args.get("domain") or "global").strip()
                eff_read_ns = self._resolve_effective_read_ns(
                    principal, args.get("namespace"), scoped_ns
                )
                rules = self.search_index.get_rules(domain, allowed_ns=eff_read_ns)
                return {
                    "domain": domain,
                    "count": len(rules),
                    "rules": rules,
                    "hint": "Call ctx_read(id) if you need full details of a rule.",
                }, False

            if name == "ctx_match_skills":
                query = str(args.get("query") or "")
                file_paths = args.get("file_paths") or []
                if not isinstance(file_paths, list):
                    return {"error": "Parameter 'file_paths' must be an array of strings."}, True
                domain = args.get("domain")
                limit = int(args.get("limit") or 5)
                eff_read_ns = self._resolve_effective_read_ns(
                    principal, args.get("namespace"), scoped_ns
                )
                matches = self.search_index.match_skills(
                    query=query,
                    file_paths=file_paths,
                    domain=domain,
                    limit=limit,
                    allowed_ns=eff_read_ns,
                )
                if matches:
                    linked_map = self.db_manager.get_linked_scripts_meta(
                        [m["id"] for m in matches], allowed_read_ns=eff_read_ns
                    )
                    for m in matches:
                        if m["id"] in linked_map:
                            m["scripts"] = linked_map[m["id"]]
                return {
                    "count": len(matches),
                    "skills": matches,
                    "hint": "Call ctx_read(id) to view exact steps or script download links before executing.",
                }, False

            if name == "ctx_search":
                query = str(args.get("query") or "").strip()
                if not query:
                    return {
                        "error": "Parameter 'query' is required and cannot be empty. Provide keywords or an error snippet."
                    }, True
                asset_type = args.get("type")
                if asset_type and asset_type not in VALID_ASSET_TYPES:
                    return {
                        "error": f"Invalid type '{asset_type}'. Valid types are: {list(VALID_ASSET_TYPES)}."
                    }, True
                domain = args.get("domain")
                limit = int(args.get("limit") or 8)
                eff_read_ns = self._resolve_effective_read_ns(
                    principal, args.get("namespace"), scoped_ns
                )
                cards = self.search_index.search(
                    query=query,
                    domain=domain,
                    asset_type=asset_type,
                    limit=limit,
                    allowed_ns=eff_read_ns,
                )
                return {
                    "query": query,
                    "count": len(cards),
                    "results": cards,
                    "available_domains": self.search_index.list_domains(allowed_ns=eff_read_ns),
                    "hint": "Use ctx_read(id) to inspect the full content of relevant cards.",
                }, False

            if name == "ctx_read":
                asset_id = str(args.get("id") or "").strip()
                include_archived = bool(args.get("include_archived", False))
                if not asset_id:
                    return {
                        "error": "Parameter 'id' is required. Get valid IDs from ctx_search or ctx_match_skills."
                    }, True
                eff_read_ns = self._resolve_effective_read_ns(principal, None, scoped_ns)
                with self.db_manager.session() as db:
                    asset = db.get(Asset, asset_id)

                if not asset:
                    return {
                        "error": f"Asset '{asset_id}' not found. Run ctx_search first to obtain a valid active asset ID."
                    }, True
                asset_ns = asset.namespace or "global"
                if eff_read_ns is not None and asset_ns not in eff_read_ns:
                    return {
                        "error": f"Asset '{asset_id}' not found. Run ctx_search first to obtain a valid active asset ID."
                    }, True
                if asset.status != "active" and not include_archived:
                    return {
                        "error": (
                            f"Asset '{asset_id}' is archived and excluded from active context. "
                            "Run ctx_search to find the current active version, or pass include_archived=true to inspect it."
                        )
                    }, True

                payload = asset.to_dict(include_content=True)
                linked_map = self.db_manager.get_linked_scripts_meta(
                    [asset.id], allowed_read_ns=eff_read_ns
                )
                if asset.id in linked_map:
                    payload["scripts"] = linked_map[asset.id]
                return payload, False

            if name == "ctx_submit":
                raw_content = str(args.get("raw_content") or "").strip()
                if len(raw_content) < 10:
                    return {
                        "error": "Parameter 'raw_content' is too short (min 10 chars). Include clear context and conclusion."
                    }, True
                if contains_secret(raw_content):
                    return {
                        "error": "Submission rejected: content appears to contain a secret/API key or credential. Redact sensitive values and retry."
                    }, True

                target_ns = principal.resolve_write_ns(
                    explicit_ns=args.get("namespace"), scoped_ns=scoped_ns
                )
                domain = str(args.get("domain") or "global").strip()[:64] or "global"
                suggested_type = args.get("suggested_type")
                if suggested_type and suggested_type not in VALID_ASSET_TYPES:
                    return {
                        "error": f"Invalid suggested_type '{suggested_type}'. Must be one of {list(VALID_ASSET_TYPES)}."
                    }, True

                title_hint = str(args.get("title_hint") or "").strip()[:255] or None
                source = str(args.get("source") or "mcp").strip()[:64] or "mcp"
                force = bool(args.get("force", False))
                chash = compute_content_hash(domain, raw_content, namespace=target_ns)

                with self.db_manager.session() as db:
                    if not force:
                        existing = self.db_manager.find_active_duplicate_inbox(db, chash)
                        if existing:
                            return {
                                "accepted": True,
                                "deduplicated": True,
                                "inbox_id": existing.id,
                                "namespace": existing.namespace,
                                "status": existing.status,
                                "result_asset_id": existing.result_asset_id,
                                "message": "Identical active submission already exists. Pass force=true to queue again.",
                            }, False

                    inbox = InboxItem(
                        id=new_id(),
                        namespace=target_ns,
                        domain=domain,
                        suggested_type=suggested_type,
                        title_hint=title_hint,
                        raw_content=raw_content,
                        source=source,
                        content_hash=chash,
                        status="pending",
                        created_at=utcnow(),
                    )
                    db.add(inbox)
                    db.commit()
                    inbox_id = inbox.id

                if self.settings.inbox_auto_ingest:
                    self.worker.enqueue(inbox_id)
                    return {
                        "accepted": True,
                        "inbox_id": inbox_id,
                        "namespace": target_ns,
                        "status": "queued",
                        "message": "Queued for async background classification and storage.",
                    }, False

                return {
                    "accepted": True,
                    "inbox_id": inbox_id,
                    "namespace": target_ns,
                    "status": "pending",
                    "message": "Saved to inbox awaiting manual approval (INBOX_AUTO_INGEST=false).",
                }, False

            return {"error": f"Unknown tool '{name}'. Available tools: {[t['name'] for t in TOOLS_SPEC]}"}, True

        except PermissionError as exc:
            return {"error": f"Forbidden: {exc}"}, True
        except ValueError as exc:
            return {"error": str(exc)}, True
        except Exception as exc:
            return {"error": f"Tool execution error: {exc}"}, True

    @staticmethod
    def _ok(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
