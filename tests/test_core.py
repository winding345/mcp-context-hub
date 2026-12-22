from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_test_app(tmp_path: Path):
    db_file = tmp_path / "test_ctx_hub.db"
    cfg = Settings(
        database_url=f"sqlite:///{db_file}",
        ai_enabled=False,
        snapshot_enabled=False,
        session_scanner_enabled=False,
    )
    return create_app(cfg)


def test_full_asset_mcp_worker_and_snapshot_lifecycle(tmp_path: Path):
    app = make_test_app(tmp_path)
    with TestClient(app) as client:
        # 1. Health & Dashboard
        assert client.get("/health").status_code == 200
        assert "MCP Context Hub" in client.get("/").text

        # 2. Create Rule & Skill via REST API
        r_rule = client.post(
            "/api/assets",
            json={
                "type": "rule",
                "domain": "payments",
                "title": "Never log raw card numbers",
                "summary": "Always mask PAN before logging.",
                "content": "Strict PCI-DSS compliance rule.",
                "tags": ["security", "logging"],
            },
        )
        assert r_rule.status_code == 200
        rule_id = r_rule.json()["id"]

        r_skill = client.post(
            "/api/assets",
            json={
                "type": "skill",
                "domain": "global",
                "title": "CSV Merger CLI",
                "summary": "Run scripts/merge_csv.py to merge CSV files.",
                "content": "```bash\npython scripts/merge_csv.py --input raw/\n```",
                "tags": ["csv", "python"],
                "triggers": ["*.csv", "merge csv", "合并csv"],
            },
        )
        assert r_skill.status_code == 200
        skill_id = r_skill.json()["id"]

        # 3. MCP initialize & tools/list
        init_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_resp.status_code == 200
        assert init_resp.json()["result"]["serverInfo"]["name"] == "mcp-context-hub"

        tools_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in tools_resp.json()["result"]["tools"]]
        assert set(tool_names) == {
            "ctx_get_rules",
            "ctx_match_skills",
            "ctx_search",
            "ctx_read",
            "ctx_submit",
        }

        # 4. MCP ctx_get_rules & ctx_match_skills (glob + intent)
        rules_call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "ctx_get_rules", "arguments": {"domain": "payments"}},
            },
        )
        assert rules_call.status_code == 200
        assert rule_id in rules_call.json()["result"]["content"][0]["text"]

        skill_call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "ctx_match_skills",
                    "arguments": {"query": "帮我合并csv", "file_paths": ["orders.csv"]},
                },
            },
        )
        assert skill_id in skill_call.json()["result"]["content"][0]["text"]

        # 5. MCP ctx_submit -> async background worker processes into assets
        sub_call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "ctx_submit",
                    "arguments": {
                        "domain": "backend",
                        "raw_content": "踩坑记录：遇到 SQLite database is locked 报错时必须开启 WAL 模式。",
                        "source": "pytest",
                    },
                },
            },
        )
        assert sub_call.status_code == 200
        assert sub_call.json()["result"]["isError"] is False

        deadline = time.time() + 5.0
        found_pitfall = False
        while time.time() < deadline:
            sr = client.post(
                "/api/mcp/test",
                json={"tool": "ctx_search", "arguments": {"query": "SQLite WAL", "domain": "backend"}},
            ).json()
            if sr["result"]["count"] > 0:
                found_pitfall = True
                assert sr["result"]["results"][0]["type"] == "pitfall"
                break
            time.sleep(0.1)
        assert found_pitfall, "Background worker did not ingest inbox item in time"

        # 6. Rolling snapshots, diff, and single-item restore
        snap1 = client.post("/api/snapshots/run", json={"force": False}).json()
        assert snap1["rotated"] is True

        snap2 = client.post("/api/snapshots/run", json={"force": False}).json()
        assert snap2["rotated"] is False

        client.put(f"/api/assets/{rule_id}", json={"title": "Accidentally broken title"})
        diff = client.get("/api/snapshots/diff?target=latest").json()
        assert diff["summary"]["modified"] == 1

        client.post("/api/snapshots/restore", json={"target": "latest", "asset_id": rule_id})
        restored = client.get(f"/api/assets/{rule_id}").json()
        assert restored["title"] == "Never log raw card numbers"

        # 7. JSON export & import
        bundle = client.get("/api/export").json()
        assert bundle["format"] == "mcp-context-hub-export-v1"
        assert bundle["count"] >= 3
        imp = client.post("/api/import", json={"mode": "merge", "bundle": bundle}).json()
        assert imp["updated"] >= 3
