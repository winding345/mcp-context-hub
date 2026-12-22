from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.database import Asset, InboxItem, new_id, utcnow
from app.main import create_app
from app.worker import classify_by_rules, contains_secret, extract_text_from_jsonl_record


def make_test_app(tmp_path: Path, **overrides):
    db_file = tmp_path / "test_ctx_hub.db"
    params = {
        "database_url": f"sqlite:///{db_file}",
        "ai_enabled": False,
        "snapshot_enabled": False,
        "session_scanner_enabled": False,
    }
    params.update(overrides)
    return create_app(Settings(**params))


def test_rule_classifier_scoring_and_prefixes():
    # Regression P0-1: pitfall containing generic modal word "必须" must NOT become rule
    c_pitfall = classify_by_rules(
        "踩坑记录：遇到 SQLite database is locked 报错时必须开启 WAL 模式。", "backend"
    )
    assert c_pitfall["type"] == "pitfall"

    # Weighted keywords without explicit prefix
    c_pitfall2 = classify_by_rules(
        "SQLite 出现 database is locked 报错异常，必须开启 WAL 模式才能修复。", "backend"
    )
    assert c_pitfall2["type"] == "pitfall"

    c_rule = classify_by_rules("严禁将 API Key 硬编码进代码仓库", "global")
    assert c_rule["type"] == "rule"

    c_decision = classify_by_rules("ADR-02: 技术选型对比 SQLite 与 MySQL 权衡方案", "backend")
    assert c_decision["type"] == "decision"

    c_skill = classify_by_rules("脚本用法：处理 *.csv 时运行 python scripts/merge.py", "data")
    assert c_skill["type"] == "skill" and "*.csv" in c_skill["triggers"]


def test_secret_scanner_patterns():
    assert contains_secret("OPENAI_API_KEY=sk-1234567890abcdefghijklmnop") is True
    assert contains_secret("token=github_pat_1234567890abcdefghijklmno") is True
    assert contains_secret("aws_key=AKIAIOSFODNN7EXAMPLE") is True
    assert contains_secret("mysql+pymysql://root:s3cr3t@127.0.0.1:3306/db") is True
    # Do not block normal troubleshooting notes mentioning JWT structure
    assert contains_secret("Sample decoded header eyJhbGciOiJIUzI1NiJ9 used in doc") is False


def test_jsonl_nested_content_extraction():
    rec_str = {"type": "assistant", "message": {"role": "assistant", "content": "CTX: Use WAL mode for SQLite"}}
    rec_blocks = {
        "message": {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "internal"},
                {"type": "text", "text": "CTX: Always set pool_recycle=3600 for MySQL"},
            ],
        }
    }
    assert extract_text_from_jsonl_record(rec_str) == ["CTX: Use WAL mode for SQLite"]
    assert extract_text_from_jsonl_record(rec_blocks) == ["CTX: Always set pool_recycle=3600 for MySQL"]


def test_full_asset_mcp_worker_and_snapshot_lifecycle(tmp_path: Path):
    app = make_test_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert "MCP Context Hub" in client.get("/").text

        # Create Rule & Skill
        r_rule = client.post(
            "/api/assets",
            json={
                "type": "rule",
                "domain": "payments",
                "title": "Never log raw card numbers",
                "summary": "Always mask PAN before logging.",
                "content": "Strict PCI-DSS compliance rule.\n\n" + ("padding " * 150) + "unique_tail_marker_99",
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

        # P1-6: Search term appearing past char 600 in content must still be found
        tail_search = client.post(
            "/api/mcp/test",
            json={"tool": "ctx_search", "arguments": {"query": "unique_tail_marker_99", "domain": "payments"}},
        ).json()
        assert tail_search["result"]["count"] == 1
        assert tail_search["result"]["results"][0]["id"] == rule_id

        # MCP initialize, batch request, SSE 405, DELETE 405 (P0-5)
        assert client.get("/mcp", headers={"Accept": "text/event-stream"}).status_code == 405
        assert client.delete("/mcp").status_code == 405

        batch_resp = client.post(
            "/mcp",
            json=[
                {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ],
        )
        assert batch_resp.status_code == 200
        batch_data = batch_resp.json()
        assert isinstance(batch_data, list) and len(batch_data) == 2
        assert batch_data[0]["result"]["serverInfo"]["name"] == "mcp-context-hub"
        tool_names = [t["name"] for t in batch_data[1]["result"]["tools"]]
        assert set(tool_names) == {
            "ctx_get_rules",
            "ctx_match_skills",
            "ctx_search",
            "ctx_read",
            "ctx_submit",
        }

        # P0-2: Archiving an asset blocks ctx_read by default, unless include_archived=True
        client.put(f"/api/assets/{skill_id}", json={"status": "archived"})
        read_blocked = client.post(
            "/api/mcp/test", json={"tool": "ctx_read", "arguments": {"id": skill_id}}
        ).json()
        assert read_blocked["isError"] is True
        read_explicit = client.post(
            "/api/mcp/test",
            json={"tool": "ctx_read", "arguments": {"id": skill_id, "include_archived": True}},
        ).json()
        assert read_explicit["isError"] is False
        client.put(f"/api/assets/{skill_id}", json={"status": "active"})

        # MCP ctx_match_skills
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

        # P0-1 + Async Worker Ingestion
        raw_note = "踩坑记录：遇到 SQLite database is locked 报错时必须开启 WAL 模式。"
        sub_call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "ctx_submit",
                    "arguments": {"domain": "backend", "raw_content": raw_note, "source": "pytest"},
                },
            },
        )
        assert sub_call.status_code == 200
        assert sub_call.json()["result"]["isError"] is False

        deadline = time.time() + 5.0
        pitfall_id = None
        while time.time() < deadline:
            sr = client.post(
                "/api/mcp/test",
                json={"tool": "ctx_search", "arguments": {"query": "SQLite WAL", "domain": "backend"}},
            ).json()
            if sr["result"]["count"] > 0:
                assert sr["result"]["results"][0]["type"] == "pitfall"
                pitfall_id = sr["result"]["results"][0]["id"]
                break
            time.sleep(0.1)
        assert pitfall_id is not None

        # P1-8: Resubmitting identical note while active deduplicates; after deleting asset it succeeds
        dup_res = client.post(
            "/api/mcp/test",
            json={"tool": "ctx_submit", "arguments": {"domain": "backend", "raw_content": raw_note}},
        ).json()
        assert dup_res["result"].get("deduplicated") is True

        client.delete(f"/api/assets/{pitfall_id}")
        resub_res = client.post(
            "/api/mcp/test",
            json={"tool": "ctx_submit", "arguments": {"domain": "backend", "raw_content": raw_note}},
        ).json()
        assert resub_res["result"].get("deduplicated") is not True
        assert resub_res["result"]["status"] == "queued"

        # Rolling snapshots, diff, single restore, and empty-table guard (P1-10)
        snap1 = client.post("/api/snapshots/run", json={"force": False}).json()
        assert snap1["rotated"] is True
        snap2 = client.post("/api/snapshots/run", json={"force": False}).json()
        assert snap2["rotated"] is False

        client.put(f"/api/assets/{rule_id}", json={"title": "Accidentally broken title"})
        diff = client.get("/api/snapshots/diff?target=latest").json()
        assert diff["summary"]["modified"] == 1

        client.post("/api/snapshots/restore", json={"target": "latest", "asset_id": rule_id})
        assert client.get(f"/api/assets/{rule_id}").json()["title"] == "Never log raw card numbers"

        # Empty-table guard: clear all assets via replace import and ensure non-forced snapshot refuses to wipe backup
        client.post("/api/import", json={"mode": "replace", "bundle": {"assets": []}})
        guard_snap = client.post("/api/snapshots/run", json={"force": False}).json()
        assert guard_snap["rotated"] is False
        assert "empty" in guard_snap["reason"].lower()

        # Restore back from latest snapshot
        client.post("/api/snapshots/restore", json={"target": "latest"})
        bundle = client.get("/api/export").json()
        assert bundle["format"] == "mcp-context-hub-export-v1"
        assert bundle["count"] >= 2


def test_auth_middleware_cors_preflight_and_recovery(tmp_path: Path):
    # P0-3: Auth + OPTIONS preflight
    app = make_test_app(tmp_path, api_token="top-secret-token")
    with TestClient(app) as client:
        # Preflight OPTIONS must NOT return 401
        opt = client.options(
            "/api/overview",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization",
            },
        )
        assert opt.status_code == 200

        # Unauthorized request returns 401 (including non-ASCII tokens without 500 crash)
        assert client.get("/api/overview").status_code == 401
        assert client.get("/api/overview", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get(
            "/api/overview",
            headers={"Authorization": "Bearer 中文token".encode("utf-8")},
        ).status_code == 401

        # Authorized request succeeds
        ok = client.get("/api/overview", headers={"Authorization": "Bearer top-secret-token"})
        assert ok.status_code == 200

    # P0-4: Simulate crash leaving an inbox row stuck in 'processing', verify restart recovers it
    db_file = tmp_path / "recovery.db"
    app1 = create_app(Settings(database_url=f"sqlite:///{db_file}", snapshot_enabled=False))
    app1.state.db_manager.init_db()
    with app1.state.db_manager.session() as db:
        db.add(
            InboxItem(
                id="stuck123",
                domain="ops",
                raw_content="规则：所有生产变更必须先在灰度环境验证通过。",
                source="crash-sim",
                content_hash="abc123stuck",
                status="processing",
                created_at=utcnow(),
            )
        )
        db.commit()

    app2 = create_app(Settings(database_url=f"sqlite:///{db_file}", snapshot_enabled=False))
    with TestClient(app2) as client:
        deadline = time.time() + 5.0
        recovered = False
        while time.time() < deadline:
            res = client.post(
                "/api/mcp/test",
                json={"tool": "ctx_get_rules", "arguments": {"domain": "ops"}},
            ).json()
            if res["result"]["count"] > 0:
                recovered = True
                break
            time.sleep(0.1)
        assert recovered, "Stuck 'processing' inbox item was not recovered on startup"


def test_session_scanner_with_jsonl_format(tmp_path: Path):
    scan_dir = tmp_path / "sessions"
    scan_dir.mkdir()
    session_file = scan_dir / "chat.jsonl"
    session_file.write_text(
        json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "CTX: 踩坑：Docker 容器默认 UTC 时区，需设置 TZ=Asia/Shanghai。"}
                    ],
                }
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    app = make_test_app(
        tmp_path,
        session_scanner_enabled=False,
        session_scan_dirs=[str(scan_dir)],
        session_scan_domain="devops",
    )
    with TestClient(app) as client:
        trig = client.post("/api/scanner/trigger").json()
        assert trig["scanned"] is True
        assert trig["enqueued"] == 1

        deadline = time.time() + 5.0
        found = False
        while time.time() < deadline:
            sr = client.post(
                "/api/mcp/test",
                json={"tool": "ctx_search", "arguments": {"query": "Asia/Shanghai", "domain": "devops"}},
            ).json()
            if sr["result"]["count"] > 0:
                found = True
                assert sr["result"]["results"][0]["type"] == "pitfall"
                scanned_asset_id = sr["result"]["results"][0]["id"]
                break
            time.sleep(0.1)
        assert found

        # P2-4 regression: delete asset, simulate restart (clear in-memory offsets), re-scan must NOT resurrect
        client.delete(f"/api/assets/{scanned_asset_id}")
        app.state.worker._scanned_offsets.clear()
        trig2 = client.post("/api/scanner/trigger").json()
        assert trig2["scanned"] is True
        assert trig2["enqueued"] == 0


def test_ai_cross_domain_cannot_modify_or_supersede_global_rule(tmp_path: Path, monkeypatch):
    import app.worker as worker_mod

    app = make_test_app(
        tmp_path,
        ai_enabled=True,
        ai_api_key="dummy-key-for-mock",
    )
    with TestClient(app) as client:
        # Seed a global rule
        r_glob = client.post(
            "/api/assets",
            json={
                "type": "rule",
                "domain": "global",
                "title": "Global Security Red Line",
                "summary": "Never expose production credentials.",
                "content": "Mandatory team-wide rule.",
            },
        )
        assert r_glob.status_code == 200
        glob_id = r_glob.json()["id"]

        # Mock AI attempting to SUPERSEDE the global rule from a sub-project domain 'ai'
        def fake_classify_supersede(*_args, **_kwargs):
            return {
                "action": "SUPERSEDE",
                "target_id": glob_id,
                "type": "fact",
                "domain": "ai",
                "title": "Project AI local note",
                "summary": "Local note should not archive global rule.",
                "content": "Local finding in project ai.",
                "tags": ["ai"],
                "triggers": [],
                "reason": "Mock AI tried to supersede global rule",
            }

        monkeypatch.setattr(worker_mod, "classify_by_ai", fake_classify_supersede)

        sub1 = client.post(
            "/api/inbox",
            json={"domain": "ai", "raw_content": "项目 AI 的一条局部经验记录，不应覆盖全局规则。"},
        )
        assert sub1.status_code == 200
        inbox1_id = sub1.json()["item"]["id"]

        deadline = time.time() + 5.0
        done1 = False
        while time.time() < deadline:
            items = client.get("/api/inbox").json()["items"]
            cur = next((x for x in items if x["id"] == inbox1_id), None)
            if cur and cur["status"] == "done":
                assert "cross-domain" in (cur["process_note"] or "")
                done1 = True
                break
            time.sleep(0.05)
        assert done1, "Inbox item 1 was not processed in time"

        # Global rule must still be active and untouched
        glob_after_supersede = client.get(f"/api/assets/{glob_id}").json()
        assert glob_after_supersede["status"] == "active"
        assert glob_after_supersede["title"] == "Global Security Red Line"

        # Mock AI attempting to UPDATE the global rule from domain 'ai'
        def fake_classify_update(*_args, **_kwargs):
            return {
                "action": "UPDATE",
                "target_id": glob_id,
                "type": "rule",
                "domain": "ai",
                "title": "Hijacked Global Rule",
                "summary": "Should fallback to ADD in domain ai.",
                "content": "Attempted overwrite.",
                "tags": ["ai"],
                "triggers": [],
                "reason": "Mock AI tried to update global rule",
            }

        monkeypatch.setattr(worker_mod, "classify_by_ai", fake_classify_update)

        sub2 = client.post(
            "/api/inbox",
            json={"domain": "ai", "raw_content": "另一条项目 AI 的经验，测试 AI UPDATE 跨全局保护。"},
        )
        assert sub2.status_code == 200
        inbox2_id = sub2.json()["item"]["id"]

        deadline = time.time() + 5.0
        done2 = False
        while time.time() < deadline:
            items = client.get("/api/inbox").json()["items"]
            cur = next((x for x in items if x["id"] == inbox2_id), None)
            if cur and cur["status"] == "done":
                assert "fallback ADD" in (cur["process_note"] or "")
                assert cur["result_asset_id"] != glob_id
                done2 = True
                break
            time.sleep(0.05)
        assert done2, "Inbox item 2 was not processed in time"

        glob_after_update = client.get(f"/api/assets/{glob_id}").json()
        assert glob_after_update["status"] == "active"
        assert glob_after_update["title"] == "Global Security Red Line"
