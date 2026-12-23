from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from dotenv import load_dotenv

load_dotenv()


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _as_list(value: str | None, default: List[str] | None = None) -> List[str]:
    if not value:
        return list(default) if default else []
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass
class Settings:
    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _as_int(os.getenv("PORT"), 8080))
    cors_origins: List[str] = field(
        default_factory=lambda: _as_list(os.getenv("CORS_ORIGINS"), default=["*"])
    )
    database_url: str = field(
        default_factory=lambda: os.getenv("DATABASE_URL", "sqlite:///./data/mcp_context_hub.db")
    )
    api_token: str = field(default_factory=lambda: os.getenv("API_TOKEN", "").strip())

    # Inbox auto-ingest vs manual approval gate
    inbox_auto_ingest: bool = field(
        default_factory=lambda: _as_bool(os.getenv("INBOX_AUTO_INGEST"), True)
    )

    # Optional AI classifier (OpenAI-compatible)
    ai_enabled: bool = field(default_factory=lambda: _as_bool(os.getenv("AI_ENABLED"), False))
    ai_base_url: str = field(
        default_factory=lambda: os.getenv("AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    )
    ai_api_key: str = field(default_factory=lambda: os.getenv("AI_API_KEY", "").strip())
    ai_model: str = field(default_factory=lambda: os.getenv("AI_MODEL", "gpt-4o-mini").strip())
    ai_timeout: int = field(default_factory=lambda: _as_int(os.getenv("AI_TIMEOUT"), 30))

    # Daily idle rolling snapshot
    snapshot_enabled: bool = field(
        default_factory=lambda: _as_bool(os.getenv("SNAPSHOT_ENABLED"), True)
    )
    snapshot_hour: int = field(
        default_factory=lambda: max(0, min(23, _as_int(os.getenv("SNAPSHOT_HOUR"), 3)))
    )

    # Optional scheduled session scanner
    session_scanner_enabled: bool = field(
        default_factory=lambda: _as_bool(os.getenv("SESSION_SCANNER_ENABLED"), False)
    )
    session_scan_dirs: List[str] = field(
        default_factory=lambda: _as_list(os.getenv("SESSION_SCAN_DIRS"))
    )
    session_scan_interval_minutes: int = field(
        default_factory=lambda: max(1, _as_int(os.getenv("SESSION_SCAN_INTERVAL_MINUTES"), 30))
    )
    session_scan_namespace: str = field(
        default_factory=lambda: os.getenv("SESSION_SCAN_NAMESPACE", "global").strip() or "global"
    )
    session_scan_domain: str = field(
        default_factory=lambda: os.getenv("SESSION_SCAN_DOMAIN", "global").strip() or "global"
    )

    def ensure_sqlite_dir(self) -> None:
        if self.database_url.startswith("sqlite:///"):
            raw_path = self.database_url[len("sqlite:///") :]
            if raw_path and raw_path != ":memory:":
                db_path = Path(raw_path)
                if db_path.parent:
                    db_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def db_dialect(self) -> str:
        prefix = self.database_url.split(":", 1)[0]
        return prefix.split("+", 1)[0]

    def public_summary(self, db_has_tokens: bool = False) -> dict:
        return {
            "host": self.host,
            "port": self.port,
            "db_dialect": self.db_dialect,
            "auth_enabled": bool(self.api_token) or db_has_tokens,
            "env_admin_token_set": bool(self.api_token),
            "inbox_auto_ingest": self.inbox_auto_ingest,
            "ai_enabled": self.ai_enabled and bool(self.ai_api_key),
            "ai_model": self.ai_model if self.ai_enabled else None,
            "snapshot_enabled": self.snapshot_enabled,
            "snapshot_hour": self.snapshot_hour,
            "session_scanner_enabled": self.session_scanner_enabled,
            "session_scan_dirs": self.session_scan_dirs,
            "session_scan_interval_minutes": self.session_scan_interval_minutes,
            "session_scan_namespace": self.session_scan_namespace,
            "session_scan_domain": self.session_scan_domain,
        }


settings = Settings()
