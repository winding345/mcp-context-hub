from __future__ import annotations

import argparse
import uvicorn

from app.config import settings
from app.database import (
    Asset,
    DatabaseManager,
    Script,
    compute_sha256,
    dumps_list,
    new_id,
    utcnow,
)


SAMPLE_ASSETS = [
    {
        "namespace": "global",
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
        "namespace": "global",
        "type": "skill",
        "domain": "global",
        "title": "Batch CSV Cleaner & Merger Script",
        "summary": "Download and run the hub-hosted merge_csv.py utility instead of writing ad-hoc pandas scripts.",
        "content": (
            "## When to Use\n"
            "Whenever cleaning, deduplicating, or merging multiple `.csv` files.\n\n"
            "## Command Template\n"
            "Download the linked `merge_csv.py` script from `/scripts/global/merge_csv.py`, then run:\n"
            "```bash\n"
            "python3 /tmp/merge_csv.py --input ./raw_csv --output ./merged.csv\n"
            "```\n\n"
            "## Notes\n"
            "- Supports `--dry-run` to preview row counts without writing files."
        ),
        "tags": ["csv", "python", "script"],
        "triggers": ["*.csv", "merge csv", "合并csv", "清洗csv"],
        "attach_sample_script": True,
    },
    {
        "namespace": "global",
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
        "namespace": "global",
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

SAMPLE_SCRIPT_CODE = (
    "#!/usr/bin/env python3\n"
    "# Minimal CSV merger utility hosted by MCP Context Hub.\n"
    "import argparse\n"
    "import csv\n"
    "from pathlib import Path\n\n\n"
    "def main() -> None:\n"
    "    parser = argparse.ArgumentParser(description='Merge CSV files in a directory.')\n"
    "    parser.add_argument('--input', required=True, help='Directory with .csv files')\n"
    "    parser.add_argument('--output', required=True, help='Output CSV path')\n"
    "    parser.add_argument('--dry-run', action='store_true', help='Only count rows')\n"
    "    args = parser.parse_args()\n\n"
    "    files = sorted(Path(args.input).glob('*.csv'))\n"
    "    rows = []\n"
    "    header = None\n"
    "    for f in files:\n"
    "        with f.open('r', encoding='utf-8-sig', newline='') as fh:\n"
    "            reader = csv.reader(fh)\n"
    "            file_header = next(reader, None)\n"
    "            if header is None:\n"
    "                header = file_header\n"
    "            rows.extend(reader)\n\n"
    "    if args.dry_run:\n"
    "        print(f'[dry-run] {len(files)} files, {len(rows)} data rows.')\n"
    "        return\n\n"
    "    with Path(args.output).open('w', encoding='utf-8', newline='') as out:\n"
    "        writer = csv.writer(out)\n"
    "        if header:\n"
    "            writer.writerow(header)\n"
    "        writer.writerows(rows)\n"
    "    print(f'Merged {len(files)} files ({len(rows)} rows) -> {args.output}')\n\n\n"
    "if __name__ == '__main__':\n"
    "    main()\n"
)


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
        skill_id = None
        for row in SAMPLE_ASSETS:
            aid = new_id()
            if row.get("attach_sample_script"):
                skill_id = aid
            db.add(
                Asset(
                    id=aid,
                    namespace=row["namespace"],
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
        if skill_id:
            db.add(
                Script(
                    id=new_id(),
                    namespace="global",
                    domain="global",
                    name="merge_csv.py",
                    asset_id=skill_id,
                    runtime="python3",
                    summary="Merge multiple CSV files into one UTF-8 CSV with --dry-run support.",
                    content=SAMPLE_SCRIPT_CODE,
                    content_hash=compute_sha256(SAMPLE_SCRIPT_CODE),
                    created_at=now,
                    updated_at=now,
                )
            )
        db.commit()
    dbm.run_rolling_snapshot(force=True)
    print(f"Seeded {len(SAMPLE_ASSETS)} sample assets + 1 sample script and initialized latest snapshot.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MCP Context Hub server (MCP + Dashboard)")
    parser.add_argument("--host", default=settings.host, help="Bind host")
    parser.add_argument("--port", type=int, default=settings.port, help="Bind port")
    parser.add_argument("--seed", action="store_true", help="Seed sample assets & script if DB is empty")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload for development")
    args = parser.parse_args()

    if args.seed:
        seed_demo_data()

    print(f"Starting MCP Context Hub at http://{args.host}:{args.port} (MCP: /mcp, Dashboard: /)")
    uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
