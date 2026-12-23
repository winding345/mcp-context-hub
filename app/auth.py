from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.config import Settings
from app.database import DatabaseManager, loads_list


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_token() -> str:
    return f"mch_{secrets.token_hex(16)}"


@dataclass
class AuthPrincipal:
    id: str
    label: str
    is_admin: bool
    allowed_read_ns: List[str] = field(default_factory=list)
    allowed_write_ns: List[str] = field(default_factory=list)
    auth_mode: str = "open"  # open | env_token | db_token

    def can_read_all(self) -> bool:
        return self.is_admin or "*" in self.allowed_read_ns

    def can_write_all(self) -> bool:
        return self.is_admin or "*" in self.allowed_write_ns

    def can_read(self, namespace: str) -> bool:
        ns = (namespace or "global").strip() or "global"
        return self.can_read_all() or ns in self.allowed_read_ns

    def can_write(self, namespace: str) -> bool:
        ns = (namespace or "global").strip() or "global"
        return self.can_write_all() or ns in self.allowed_write_ns

    def effective_read_ns(self, requested_ns: Optional[str] = None) -> Optional[List[str]]:
        if requested_ns and requested_ns.strip():
            ns = requested_ns.strip()
            if not self.can_read(ns):
                raise PermissionError(f"Read access denied for namespace '{ns}'.")
            return [ns]
        if self.can_read_all():
            return None
        return list(self.allowed_read_ns)

    def resolve_write_ns(
        self,
        explicit_ns: Optional[str] = None,
        scoped_ns: Optional[str] = None,
    ) -> str:
        if explicit_ns and explicit_ns.strip():
            target = explicit_ns.strip()[:64]
        elif scoped_ns and scoped_ns.strip():
            target = scoped_ns.strip()[:64]
        elif not self.can_write_all() and len(self.allowed_write_ns) == 1:
            target = self.allowed_write_ns[0]
        elif self.can_write("global"):
            target = "global"
        else:
            raise ValueError(
                "Target 'namespace' is required because this token has no default writable namespace."
            )

        if not self.can_write(target):
            raise PermissionError(f"Write access denied for namespace '{target}'.")
        return target

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "is_admin": self.is_admin,
            "allowed_read_ns": ["*"] if self.can_read_all() else list(self.allowed_read_ns),
            "allowed_write_ns": ["*"] if self.can_write_all() else list(self.allowed_write_ns),
            "auth_mode": self.auth_mode,
        }


OPEN_PRINCIPAL = AuthPrincipal(
    id="open",
    label="open-access",
    is_admin=True,
    allowed_read_ns=["*"],
    allowed_write_ns=["*"],
    auth_mode="open",
)

ENV_ADMIN_PRINCIPAL = AuthPrincipal(
    id="env-admin",
    label="env-admin",
    is_admin=True,
    allowed_read_ns=["*"],
    allowed_write_ns=["*"],
    auth_mode="env_token",
)


def authenticate_bearer(
    cfg: Settings, db_manager: DatabaseManager, auth_header: str
) -> Optional[AuthPrincipal]:
    has_env = bool(cfg.api_token)
    enabled_tokens = db_manager.list_enabled_tokens()
    if not has_env and not enabled_tokens:
        return OPEN_PRINCIPAL

    if not auth_header:
        return None

    if has_env:
        expected_bytes = f"Bearer {cfg.api_token}".encode("utf-8")
        if hmac.compare_digest(auth_header.encode("utf-8"), expected_bytes):
            return ENV_ADMIN_PRINCIPAL

    if not auth_header.startswith("Bearer "):
        return None
    raw_token = auth_header[7:].strip()
    if not raw_token:
        return None

    candidate_hash_bytes = hash_token(raw_token).encode("utf-8")
    for tok in enabled_tokens:
        if hmac.compare_digest(candidate_hash_bytes, tok.token_hash.encode("utf-8")):
            read_ns = loads_list(tok.allowed_read_ns)
            write_ns = loads_list(tok.allowed_write_ns)
            if tok.is_admin:
                read_ns = ["*"]
                write_ns = ["*"]
            return AuthPrincipal(
                id=tok.id,
                label=tok.label,
                is_admin=bool(tok.is_admin),
                allowed_read_ns=read_ns,
                allowed_write_ns=write_ns,
                auth_mode="db_token",
            )

    return None
