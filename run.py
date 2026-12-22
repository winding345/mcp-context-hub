from __future__ import annotations

import argparse
import uvicorn

from app.config import settings
from app.database import Asset, DatabaseManager, dumps_list, new_id, utcnow


SAMPLE_ASSETS = [
    {
        "type": "rule",
        "domain": "global",
        "title": "Never commit secrets or push directly to main",
        "summary": "All changes must go through a feature branch PR; never hardcode API keys or credentials.",
        "content": (
            "## Mandatory Engineering Red Lines\n\n"
            "1. **No direct pushes to `main`** — always open a PR and pass CI checks.\n"
            "2. **Zero hardcoded secrets** — load tokens via `.env` or environment variables.\n"
            "3. **Keep PRs focused** — separate refactoring from feature changes."
        ),
        "tags": ["git", "security", "workflow"],
        "triggers": [],
    },
    {
        "type": "skill",
        "domain": "global",
        "title": "Batch CSV Cleaner & Merger Script",
        "summary": "Use the local Python utility scripts/merge_csv.py instead of writing ad-hoc pandas scripts.",
        "content": (
            "## When to Use\n"
            "Whenever cleaning, deduplicating, or merging multiple `.csv` files.\n\n"
            "## Command Template\n"
            "```bash\n"
            "python scripts/merge_csv.py --input ./raw_csv --output ./merged.csv --dedup-col id\n"
            "```\n\n"
            "## Notes\n"
            "- Supports `--dry-run` to preview row counts without writing files.\n"
            "- Automatically handles UTF-8 BOM and GBK encodings."
        ),
        "tags": ["csv", "python", "script"],
        "triggers": ["*.csv", "merge csv", "合并csv", "清洗csv"],
    },
    {
        "type": "pitfall",
        "domain": "backend",
        "title": "SQLite 'database is locked' under concurrent writers",
        "summary": "Enable WAL mode and busy_timeout on every SQLite connection to allow concurrent reads during writes.",
        "content": (
            "## Symptom\n"
            "`sqlite3.OperationalError: database is locked` when multiple clients query while a background worker writes.\n\n"
            "## Root Cause\n"
            "Default rollback journal mode blocks readers during active write transactions.\n\n"
            "## Fix\n"
            "Execute `PRAGMA journal_mode=WAL;` and `PRAGMA busy_timeout=10000;` on connection open, "
            "and serialize writes through a single worker queue."
        ),
        "tags": ["sqlite", "concurrency", "wal"],
        "triggers": [],
    },
    {
        "type": "decision",
        "domain": "backend",
        "title": "ADR-01: In-Memory Search Index Over DB-Specific Full-Text",
        "summary": "Use an in-memory BM25 index synced with SQLAlchemy so SQLite, MySQL, and PostgreSQL behave identically.",
        "content": (
            "## Context\n"
            "SQLite FTS5, MySQL ngram FULLTEXT, and Postgres tsvector have incompatible SQL dialects and CJK tokenizers.\n\n"
            "## Decision\n"
            "Store canonical records in any relational DB via SQLAlchemy, and index active metadata in memory on startup.\n\n"
            "## Trade-off\n"
            "Ideal for personal/team scale (< 50k assets); zero dialect branching and sub-millisecond queries."
        ),
        "tags": ["architecture", "search", "database"],
        "triggers": [],
    },
]


def seed_demo_data() -> None:
    settings.ensure_sqlite_dir()
    dbm = DatabaseManager(settings.database_url)
    dbm.init_db()
    now = utcnow()
    with dbm.session() as db:
        existing = db.query(Asset).count()
        if existing > 0:
            print(f"Database already has {existing} assets; skipping seed.")
            return
        for row in SAMPLE_ASSETS:
            db.add(
                Asset(
                    id=new_id(),
                    type=row["type"],
                    domain=row["domain"],
                    title=row["title"],
                    summary=row["summary"],
                    content=row["content"],
                    tags=dumps_list(row["tags"]),
                    triggers=dumps_list(row["triggers"]),
                    status="active",
                    source="seed",
                    created_at=now,
                    updated_at=now,
                )
            )
        db.commit()
    dbm.run_rolling_snapshot(force=True)
    print(f"Seeded {len(SAMPLE_ASSETS)} sample assets and initialized latest snapshot.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MCP Context Hub server (MCP + Dashboard)")
    parser.add_argument("--host", default=settings.host, help="Bind host")
    parser.add_argument("--port", type=int, default=settings.port, help="Bind port")
    parser.add_argument("--seed", action="store_true", help="Seed sample assets if DB is empty")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload for development")
    args = parser.parse_args()

    if args.seed:
        seed_demo_data()

    print(f"Starting MCP Context Hub at http://{args.host}:{args.port} (MCP: /mcp, Dashboard: /)")
    uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
