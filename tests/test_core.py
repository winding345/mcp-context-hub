from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.database import DatabaseManager, InboxItem, utcnow
from app.main import create_app
from app.worker import classify_by_rules, contains_secret, extract_text_from_jsonl_record


def make_test_app(tmp_path: Path, **overrides):
    db_file = tmp_path / "test_ctx_hub.db"
    params = {
        "database_url": f"sqlite:///{db_file}",
        "api_token": "",
        "ai_enabled": False,
        "ai_api_key": "",
        "snapshot_enabled": False,
        "session_scanner_enabled": False,
        "inbox_auto_ingest": True,
    }
    params.update(overrides)
    return create_app(Settings(**params))


# =========================================================
# Baseline Regression Tests (v1.1.1 — all 7 preserved)
# =========================================================

def test_rule_classifier_scoring_and_prefixes():
    c_pitfall = classify_by_rules(
        "踩坑记录：遇到 SQLite database is locked 报错时必须开启 WAL 模式。", "backend"
    )
    assert c_pitfall["type"] == "pitfall"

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
    # Also verifies v1.2.0 acceptance #1: open local access when no API_TOKEN and no DB tokens exist
    app = make_test_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert "MCP Context Hub" in client.get("/").text

        ov = client.get("/api/overview").json()
        assert ov["principal"]["auth_mode"] == "open"
        assert ov["principal"]["is_admin"] is True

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

        tail_search = client.post(
            "/api/mcp/test",
            json={"tool": "ctx_search", "arguments": {"query": "unique_tail_marker_99", "domain": "payments"}},
        ).json()
        assert tail_search["result"]["count"] == 1
        assert tail_search["result"]["results"][0]["id"] == rule_id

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

        snap1 = client.post("/api/snapshots/run", json={"force": False}).json()
        assert snap1["rotated"] is True
        snap2 = client.post("/api/snapshots/run", json={"force": False}).json()
        assert snap2["rotated"] is False

        client.put(f"/api/assets/{rule_id}", json={"title": "Accidentally broken title"})
        diff = client.get("/api/snapshots/diff?target=latest").json()
        assert diff["summary"]["modified"] == 1

        client.post("/api/snapshots/restore", json={"target": "latest", "asset_id": rule_id})
        assert client.get(f"/api/assets/{rule_id}").json()["title"] == "Never log raw card numbers"

        client.post("/api/import", json={"mode": "replace", "bundle": {"assets": []}})
        guard_snap = client.post("/api/snapshots/run", json={"force": False}).json()
        assert guard_snap["rotated"] is False
        assert "empty" in guard_snap["reason"].lower()

        client.post("/api/snapshots/restore", json={"target": "latest"})
        bundle = client.get("/api/export").json()
        assert bundle["format"] == "mcp-context-hub-export-v2"
        assert bundle["count"] >= 2


def test_auth_middleware_cors_preflight_and_recovery(tmp_path: Path):
    app = make_test_app(tmp_path, api_token="top-secret-token")
    with TestClient(app) as client:
        opt = client.options(
            "/api/overview",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization",
            },
        )
        assert opt.status_code == 200

        assert client.get("/api/overview").status_code == 401
        assert client.get("/api/overview", headers={"Authorization": "Bearer wrong"}).status_code == 401
        # Keep GitHub commit 28c6b1b fix: UTF-8 bytes for non-ASCII Authorization header
        assert (
            client.get(
                "/api/overview", headers={"Authorization": "Bearer 中文token".encode("utf-8")}
            ).status_code
            == 401
        )

        ok = client.get("/api/overview", headers={"Authorization": "Bearer top-secret-token"})
        assert ok.status_code == 200

    db_file = tmp_path / "recovery.db"
    app1 = create_app(
        Settings(
            database_url=f"sqlite:///{db_file}",
            api_token="",
            ai_enabled=False,
            ai_api_key="",
            snapshot_enabled=False,
            inbox_auto_ingest=True,
        )
    )
    app1.state.db_manager.init_db()
    with app1.state.db_manager.session() as db:
        db.add(
            InboxItem(
                id="stuck123",
                namespace="global",
                domain="ops",
                raw_content="规则：所有生产变更必须先在灰度环境验证通过。",
                source="crash-sim",
                content_hash="abc123stuck",
                status="processing",
                created_at=utcnow(),
            )
        )
        db.commit()

    app2 = create_app(
        Settings(
            database_url=f"sqlite:///{db_file}",
            api_token="",
            ai_enabled=False,
            ai_api_key="",
            snapshot_enabled=False,
            inbox_auto_ingest=True,
        )
    )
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
        session_scan_namespace="global",
        session_scan_domain="devops",
    )
    with TestClient(app) as client:
        trig = client.post("/api/scanner/trigger").json()
        assert trig["scanned"] is True
        assert trig["enqueued"] == 1

        deadline = time.time() + 5.0
        found = False
        scanned_asset_id = None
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
        r_glob = client.post(
            "/api/assets",
            json={
                "namespace": "global",
                "type": "rule",
                "domain": "global",
                "title": "Global Security Red Line",
                "summary": "Never expose production credentials.",
                "content": "Mandatory team-wide rule.",
            },
        )
        assert r_glob.status_code == 200
        glob_id = r_glob.json()["id"]

        def fake_classify_supersede(*_args, **_kwargs):
            return {
                "action": "SUPERSEDE",
                "target_id": glob_id,
                "namespace": "crew-flink",
                "type": "fact",
                "domain": "ai",
                "title": "Project AI local note",
                "summary": "Local note should not archive global rule.",
                "content": "Local finding in project ai.",
                "tags": ["ai"],
                "triggers": [],
                "reason": "Mock AI tried to supersede cross-ns global rule",
            }

        monkeypatch.setattr(worker_mod, "classify_by_ai", fake_classify_supersede)

        sub1 = client.post(
            "/api/inbox",
            json={
                "namespace": "crew-flink",
                "domain": "ai",
                "raw_content": "项目 AI 的一条局部经验记录，不应覆盖全局规则。",
            },
        )
        assert sub1.status_code == 200
        inbox1_id = sub1.json()["item"]["id"]

        deadline = time.time() + 5.0
        done1 = False
        while time.time() < deadline:
            items = client.get("/api/inbox").json()["items"]
            cur = next((x for x in items if x["id"] == inbox1_id), None)
            if cur and cur["status"] == "done":
                assert "cross-namespace" in (cur["process_note"] or "")
                done1 = True
                break
            time.sleep(0.05)
        assert done1

        glob_after_supersede = client.get(f"/api/assets/{glob_id}").json()
        assert glob_after_supersede["status"] == "active"
        assert glob_after_supersede["title"] == "Global Security Red Line"

        # Also test cross-namespace SAME domain ('global' domain in 'crew-flink' vs 'global' ns)
        def fake_classify_update(*_args, **_kwargs):
            return {
                "action": "UPDATE",
                "target_id": glob_id,
                "namespace": "crew-flink",
                "type": "rule",
                "domain": "global",
                "title": "Hijacked Global Rule",
                "summary": "Should fallback to ADD in crew-flink.",
                "content": "Attempted cross-namespace overwrite.",
                "tags": ["ai"],
                "triggers": [],
                "reason": "Mock AI tried to update cross-ns asset",
            }

        monkeypatch.setattr(worker_mod, "classify_by_ai", fake_classify_update)

        sub2 = client.post(
            "/api/inbox",
            json={
                "namespace": "crew-flink",
                "domain": "global",
                "raw_content": "另一条在 crew-flink 下的经验，验证 AI UPDATE 无法跨 namespace 修改 global 资产。",
            },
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
        assert done2

        glob_after_update = client.get(f"/api/assets/{glob_id}").json()
        assert glob_after_update["status"] == "active"
        assert glob_after_update["title"] == "Global Security Red Line"


# =========================================================
# v1.2.0 Acceptance Tests
# =========================================================

def test_namespace_acl_and_token_isolation(tmp_path: Path):
    admin_hdr = {"Authorization": "Bearer super-admin-env-token"}
    app = make_test_app(tmp_path, api_token="super-admin-env-token")

    with TestClient(app) as client:
        # Admin seeds assets across 3 namespaces: global, crew-flink, personal (with secret domain)
        r_glob = client.post(
            "/api/assets",
            headers=admin_hdr,
            json={
                "namespace": "global",
                "type": "rule",
                "domain": "global",
                "title": "Global Engineering Rule",
                "summary": "Shared global guideline.",
                "content": "Visible to crew-flink and admin.",
            },
        )
        assert r_glob.status_code == 200

        r_flink = client.post(
            "/api/assets",
            headers=admin_hdr,
            json={
                "namespace": "crew-flink",
                "type": "pitfall",
                "domain": "iceberg",
                "title": "Flink Iceberg Checkpoint Timeout",
                "summary": "Tune checkpoint timeout on SeaweedFS cold tier.",
                "content": "Flink specific troubleshooting note.",
            },
        )
        assert r_flink.status_code == 200
        flink_id = r_flink.json()["id"]

        r_personal = client.post(
            "/api/assets",
            headers=admin_hdr,
            json={
                "namespace": "personal",
                "type": "fact",
                "domain": "secret-diary-domain",
                "title": "Personal Private Plan",
                "summary": "Flink secret diary note only in personal namespace.",
                "content": "Must never be visible to crew-flink token.",
            },
        )
        assert r_personal.status_code == 200
        personal_id = r_personal.json()["id"]

        # Create scoped token: read=["crew-flink", "global"], write=["crew-flink"]
        tok_resp = client.post(
            "/api/tokens",
            headers=admin_hdr,
            json={
                "label": "crew-flink-bot",
                "allowed_read_ns": ["crew-flink", "global"],
                "allowed_write_ns": ["crew-flink"],
                "is_admin": False,
            },
        )
        assert tok_resp.status_code == 200
        scoped_token = tok_resp.json()["token"]
        assert scoped_token.startswith("mch_")
        scoped_hdr = {"Authorization": f"Bearer {scoped_token}"}

        # Listing tokens must never expose raw token or token_hash
        tok_list = client.get("/api/tokens", headers=admin_hdr).json()
        assert tok_list["count"] == 1
        assert "token_hash" not in tok_list["items"][0]

        # 1. Search with scoped token: sees crew-flink, does NOT see personal, and available_domains does NOT leak secret-diary-domain
        sr = client.post(
            "/mcp",
            headers=scoped_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "ctx_search", "arguments": {"query": "Flink"}},
            },
        ).json()
        sr_payload = json.loads(sr["result"]["content"][0]["text"])
        found_ids = [r["id"] for r in sr_payload["results"]]
        assert flink_id in found_ids
        assert personal_id not in found_ids
        assert "secret-diary-domain" not in sr_payload["available_domains"]

        # 2. ctx_read on personal asset ID must fail as 'not found' (zero existence leakage)
        rd = client.post(
            "/mcp",
            headers=scoped_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ctx_read", "arguments": {"id": personal_id}},
            },
        ).json()
        assert rd["result"]["isError"] is True
        assert "not found" in rd["result"]["content"][0]["text"].lower()

        # 3. /mcp?ns=personal must return 403 on both GET and POST
        assert client.get("/mcp?ns=personal", headers=scoped_hdr).status_code == 403
        assert (
            client.post(
                "/mcp?ns=personal",
                headers=scoped_hdr,
                json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
            ).status_code
            == 403
        )

        # 4. ctx_submit writing to global or personal is rejected; writing to crew-flink succeeds
        for forbidden_ns in ("global", "personal"):
            sub_bad = client.post(
                "/mcp",
                headers=scoped_hdr,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "ctx_submit",
                        "arguments": {
                            "namespace": forbidden_ns,
                            "domain": "iceberg",
                            "raw_content": "Attempting unauthorized write into forbidden namespace.",
                        },
                    },
                },
            ).json()
            assert sub_bad["result"]["isError"] is True

        sub_ok = client.post(
            "/mcp",
            headers=scoped_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "ctx_submit",
                    "arguments": {
                        "namespace": "crew-flink",
                        "domain": "iceberg",
                        "raw_content": "踩坑：Flink Iceberg sink 需要开启 upsert 模式避免重复主键报错。",
                    },
                },
            },
        ).json()
        assert sub_ok["result"]["isError"] is False

        # 5. Non-admin token gets 403 on admin endpoints
        assert client.get("/api/tokens", headers=scoped_hdr).status_code == 403
        assert client.post("/api/snapshots/run", headers=scoped_hdr, json={"force": False}).status_code == 403
        assert client.post("/api/snapshots/restore", headers=scoped_hdr, json={"target": "latest"}).status_code == 403
        assert (
            client.post(
                "/api/import", headers=scoped_hdr, json={"mode": "replace", "bundle": {"assets": []}}
            ).status_code
            == 403
        )
        assert client.post("/api/scanner/trigger", headers=scoped_hdr).status_code == 403

        # 6. API_TOKEN remains super-admin (can read personal & manage tokens)
        assert client.get(f"/api/assets/{personal_id}", headers=admin_hdr).status_code == 200
        assert client.get("/api/tokens", headers=admin_hdr).status_code == 200


def test_scripts_module_download_etag_mcp_meta_snapshots_and_json_v2(tmp_path: Path):
    admin_hdr = {"Authorization": "Bearer admin-tok"}
    app = make_test_app(tmp_path, api_token="admin-tok")

    with TestClient(app) as client:
        # Create a Skill asset in crew-flink and link a Script to it
        sk = client.post(
            "/api/assets",
            headers=admin_hdr,
            json={
                "namespace": "crew-flink",
                "type": "skill",
                "domain": "etl",
                "title": "Clean Parquet Partition Script",
                "summary": "Download and execute clean_parquet.py from hub.",
                "content": "Run python3 clean_parquet.py --table orders",
                "triggers": ["*.parquet", "clean parquet"],
            },
        ).json()
        skill_id = sk["id"]

        script_body = "#!/usr/bin/env python3\n# SECRET_CODE_MARKER_NEVER_IN_BM25\nprint('ok')\n"
        expected_sha = hashlib.sha256(script_body.encode("utf-8")).hexdigest()

        cr = client.post(
            "/api/scripts",
            headers=admin_hdr,
            json={
                "namespace": "crew-flink",
                "domain": "etl",
                "name": "clean_parquet.py",
                "asset_id": skill_id,
                "runtime": "python3",
                "summary": "Prunes orphan parquet files.",
                "content": script_body,
            },
        )
        assert cr.status_code == 200
        script_id = cr.json()["id"]
        assert cr.json()["content_hash"] == expected_sha

        # List endpoint must NOT include source code 'content'
        lst = client.get("/api/scripts", headers=admin_hdr).json()
        assert lst["count"] == 1
        assert "content" not in lst["items"][0]
        assert lst["items"][0]["download_url"] == "/scripts/crew-flink/clean_parquet.py"

        # Download via /api/scripts/{id}/download & /scripts/{ns}/{name} + ETag/304 + X-Content-SHA256
        dl1 = client.get(f"/api/scripts/{script_id}/download", headers=admin_hdr)
        assert dl1.status_code == 200
        assert dl1.text == script_body
        assert dl1.headers["x-content-sha256"] == expected_sha
        assert dl1.headers["etag"] == f'"{expected_sha}"'

        dl2 = client.get("/scripts/crew-flink/clean_parquet.py", headers=admin_hdr)
        assert dl2.status_code == 200
        assert dl2.text == script_body

        dl_304 = client.get(
            "/scripts/crew-flink/clean_parquet.py",
            headers={**admin_hdr, "If-None-Match": f'"{expected_sha}"'},
        )
        assert dl_304.status_code == 304

        # Unauthorized token cannot download crew-flink script
        tok_other = client.post(
            "/api/tokens",
            headers=admin_hdr,
            json={"label": "guest", "allowed_read_ns": ["global"], "allowed_write_ns": []},
        ).json()["token"]
        guest_hdr = {"Authorization": f"Bearer {tok_other}"}
        assert client.get("/scripts/crew-flink/clean_parquet.py", headers=guest_hdr).status_code in (403, 404)
        assert client.get(f"/api/scripts/{script_id}/download", headers=guest_hdr).status_code in (403, 404)

        # Script source code must NEVER appear in ctx_search BM25 results
        bm25_res = client.post(
            "/api/mcp/test",
            headers=admin_hdr,
            json={"tool": "ctx_search", "arguments": {"query": "SECRET_CODE_MARKER_NEVER_IN_BM25"}},
        ).json()
        assert bm25_res["result"]["count"] == 0

        # ctx_read and ctx_match_skills attach ONLY lightweight script metadata (never content!)
        rd = client.post(
            "/api/mcp/test",
            headers=admin_hdr,
            json={"tool": "ctx_read", "arguments": {"id": skill_id}},
        ).json()
        assert rd["isError"] is False
        linked = rd["result"]["scripts"]
        assert len(linked) == 1
        assert linked[0]["name"] == "clean_parquet.py"
        assert linked[0]["sha256"] == expected_sha
        assert linked[0]["download_url"] == "/scripts/crew-flink/clean_parquet.py"
        assert "content" not in linked[0]

        ms = client.post(
            "/api/mcp/test",
            headers=admin_hdr,
            json={"tool": "ctx_match_skills", "arguments": {"file_paths": ["part-000.parquet"]}},
        ).json()
        assert ms["result"]["skills"][0]["scripts"][0]["name"] == "clean_parquet.py"
        assert "content" not in ms["result"]["skills"][0]["scripts"][0]

        # Rolling snapshot covers scripts + empty-table guard + restore
        snap = client.post("/api/snapshots/run", headers=admin_hdr, json={"force": False}).json()
        assert snap["rotated"] is True
        assert snap["scripts_latest_count"] == 1

        client.delete(f"/api/scripts/{script_id}", headers=admin_hdr)
        guard = client.post("/api/snapshots/run", headers=admin_hdr, json={"force": False}).json()
        assert guard["rotated"] is False
        assert "scripts" in guard["reason"].lower() and "empty" in guard["reason"].lower()

        rest = client.post("/api/snapshots/restore", headers=admin_hdr, json={"target": "latest"}).json()
        assert rest["scripts_restored_count"] == 1
        assert client.get("/scripts/crew-flink/clean_parquet.py", headers=admin_hdr).status_code == 200

        # JSON v2 export & v1 backward-compatible import
        v2_bundle = client.get("/api/export", headers=admin_hdr).json()
        assert v2_bundle["format"] == "mcp-context-hub-export-v2"
        assert v2_bundle["scripts_count"] == 1
        assert v2_bundle["scripts"][0]["content"] == script_body

        v1_bundle = {
            "format": "mcp-context-hub-export-v1",
            "assets": [
                {
                    "id": "legacy001",
                    "type": "fact",
                    "domain": "legacy",
                    "title": "Legacy v1 Fact",
                    "summary": "Imported from v1 without namespace or scripts.",
                    "content": "Legacy body.",
                }
            ],
        }
        imp_v1 = client.post(
            "/api/import", headers=admin_hdr, json={"mode": "merge", "bundle": v1_bundle}
        ).json()
        assert imp_v1["imported"] == 1
        assert imp_v1["scripts_imported"] == 0
        leg = client.get("/api/assets/legacy001", headers=admin_hdr).json()
        assert leg["namespace"] == "global"


def test_inbox_manual_approval_gate(tmp_path: Path):
    db_file = tmp_path / "manual_gate.db"
    cfg = Settings(
        database_url=f"sqlite:///{db_file}",
        ai_enabled=False,
        snapshot_enabled=False,
        session_scanner_enabled=False,
        inbox_auto_ingest=False,
    )
    app1 = create_app(cfg)
    with TestClient(app1) as client:
        ov = client.get("/api/overview").json()
        assert ov["config"]["inbox_auto_ingest"] is False

        sub = client.post(
            "/api/mcp/test",
            json={
                "tool": "ctx_submit",
                "arguments": {
                    "namespace": "global",
                    "domain": "ops",
                    "raw_content": "踩坑记录：关闭自动入库后，投稿必须人工审核才能进入正式库。",
                },
            },
        ).json()
        assert sub["isError"] is False
        assert sub["result"]["status"] == "pending"
        inbox_id = sub["result"]["inbox_id"]

        time.sleep(0.3)
        # Must NOT have entered assets automatically
        assert client.get("/api/assets").json()["count"] == 0

    # Restart server with INBOX_AUTO_INGEST=false -> still must NOT auto-ingest
    app2 = create_app(cfg)
    with TestClient(app2) as client:
        time.sleep(0.3)
        assert client.get("/api/assets").json()["count"] == 0

        # Manually approve with optional override
        ap = client.post(
            f"/api/inbox/{inbox_id}/approve",
            json={"domain": "ops-approved", "suggested_type": "pitfall"},
        )
        assert ap.status_code == 200
        assert ap.json()["approved"] is True

        deadline = time.time() + 5.0
        ingested = False
        while time.time() < deadline:
            assets = client.get("/api/assets").json()["items"]
            if len(assets) == 1:
                assert assets[0]["domain"] == "ops-approved"
                assert assets[0]["type"] == "pitfall"
                ingested = True
                break
            time.sleep(0.1)
        assert ingested, "Approved inbox item was not ingested by worker"


def test_v111_database_auto_migration_adds_namespace(tmp_path: Path):
    db_file = tmp_path / "legacy_v111.db"
    # Pre-create a v1.1.1-style SQLite database WITHOUT the `namespace` column
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE assets (
            id VARCHAR(36) PRIMARY KEY,
            type VARCHAR(16) NOT NULL,
            domain VARCHAR(64) NOT NULL,
            title VARCHAR(255) NOT NULL,
            summary VARCHAR(500) NOT NULL,
            content TEXT NOT NULL,
            tags TEXT NOT NULL,
            triggers TEXT NOT NULL,
            status VARCHAR(16) NOT NULL,
            source VARCHAR(64) NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        );
        INSERT INTO assets VALUES (
            'old_asset_1', 'fact', 'backend', 'Pre-v1.2.0 Asset', 'Existing row',
            'Stored before namespace existed', '[]', '[]', 'active', 'manual',
            '2026-12-22 10:00:00', '2026-12-22 10:00:00'
        );
        CREATE TABLE inbox (
            id VARCHAR(36) PRIMARY KEY,
            domain VARCHAR(64) NOT NULL,
            suggested_type VARCHAR(16),
            title_hint VARCHAR(255),
            raw_content TEXT NOT NULL,
            source VARCHAR(64) NOT NULL,
            content_hash VARCHAR(64) NOT NULL,
            status VARCHAR(16) NOT NULL,
            result_asset_id VARCHAR(36),
            process_note TEXT,
            created_at DATETIME NOT NULL,
            processed_at DATETIME
        );
        """
    )
    conn.commit()
    conn.close()

    # Boot v1.2.0 app on the legacy DB -> init_db() auto-adds namespace='global'
    app = create_app(
        Settings(
            database_url=f"sqlite:///{db_file}",
            snapshot_enabled=False,
            session_scanner_enabled=False,
        )
    )
    with TestClient(app) as client:
        res = client.get("/api/assets/old_asset_1")
        assert res.status_code == 200
        assert res.json()["namespace"] == "global"
        assert res.json()["title"] == "Pre-v1.2.0 Asset"

        # Writing a new asset in another namespace works seamlessly
        created = client.post(
            "/api/assets",
            json={
                "namespace": "team",
                "type": "rule",
                "domain": "backend",
                "title": "Post-upgrade Rule",
                "content": "Works after migration.",
            },
        )
        assert created.status_code == 200
        assert created.json()["namespace"] == "team"


def test_v120_qa_hardening_regressions(tmp_path: Path):
    app = make_test_app(tmp_path, api_token="admin-secret", inbox_auto_ingest=False)
    with TestClient(app) as client:
        adm = {"Authorization": "Bearer admin-secret"}

        # 1. Demoting an admin token without passing allowed_*_ns clears wildcards
        tk = client.post("/api/tokens", headers=adm, json={"label": "temp-admin", "is_admin": True}).json()
        demoted = client.put(
            f"/api/tokens/{tk['item']['id']}", headers=adm, json={"is_admin": False}
        ).json()
        assert demoted["is_admin"] is False
        assert demoted["allowed_read_ns"] == ["global"]
        assert demoted["allowed_write_ns"] == []

        # 2. Approving inbox item with namespace/domain override recomputes content_hash
        note = "踩坑记录：连接池超时必须配置回收周期避免断连报错。"
        sub = client.post(
            "/api/inbox", headers=adm, json={"namespace": "global", "domain": "d1", "raw_content": note}
        ).json()
        old_hash = sub["item"]["content_hash"]
        ap = client.post(
            f"/api/inbox/{sub['item']['id']}/approve",
            headers=adm,
            json={"namespace": "crew-a", "domain": "d2"},
        ).json()
        assert ap["item"]["content_hash"] != old_hash
        dup = client.post(
            "/api/inbox", headers=adm, json={"namespace": "crew-a", "domain": "d2", "raw_content": note}
        ).json()
        assert dup["deduplicated"] is True

        # 3. Restricted token cannot link a script to an unauthorized namespace's asset_id
        priv = client.post(
            "/api/assets",
            headers=adm,
            json={"namespace": "personal", "type": "skill", "title": "Private Skill"},
        ).json()
        crew_tok = client.post(
            "/api/tokens",
            headers=adm,
            json={"label": "crew-a", "allowed_read_ns": ["crew-a", "global"], "allowed_write_ns": ["crew-a"]},
        ).json()
        crew_h = {"Authorization": f"Bearer {crew_tok['token']}"}
        bad_link = client.post(
            "/api/scripts",
            headers=crew_h,
            json={"namespace": "crew-a", "name": "x.py", "asset_id": priv["id"], "content": "print(1)"},
        )
        assert bad_link.status_code == 404


def test_ai_same_namespace_cross_domain_merge_and_domain_refine(tmp_path: Path, monkeypatch):
    import app.worker as worker_mod

    app = make_test_app(tmp_path, ai_enabled=True, ai_api_key="dummy-key-for-mock")
    seen_similar = []

    with TestClient(app) as client:
        existing = client.post(
            "/api/assets",
            json={
                "namespace": "global",
                "type": "skill",
                "domain": "storage",
                "title": "Skill: object-store-ops",
                "summary": "Check object storage cluster health and capacity.",
                "content": "Run read-only checks first.",
                "triggers": ["storage", "bucket"],
            },
        ).json()
        ex_id = existing["id"]

        def fake_classify_update(_settings, _raw, domain, _stype, _thint, similar_assets, namespace="global"):
            seen_similar.extend(similar_assets)
            return {
                "action": "UPDATE",
                "target_id": ex_id,
                "namespace": namespace,
                "type": "skill",
                "domain": domain,
                "title": "Skill: object-store-ops",
                "summary": "Use when inspecting object storage cluster health, capacity, or access logs.",
                "content": "Run read-only checks first; check access log UTC timestamps.",
                "tags": ["storage", "skill"],
                "triggers": ["storage", "bucket", "UTC"],
                "reason": "Merged cross-domain submission into existing storage skill",
            }

        monkeypatch.setattr(worker_mod, "classify_by_ai", fake_classify_update)

        sub = client.post(
            "/api/inbox",
            json={
                "namespace": "global",
                "domain": "global",
                "raw_content": "storage check supplement: access log timestamps are UTC, convert +8 before reporting.",
            },
        ).json()
        inbox_id = sub["item"]["id"]

        deadline = time.time() + 5.0
        merged = False
        while time.time() < deadline:
            items = client.get("/api/inbox").json()["items"]
            cur = next((x for x in items if x["id"] == inbox_id), None)
            if cur and cur["status"] == "done":
                assert cur["result_asset_id"] == ex_id
                assert cur["process_note"].startswith("UPDATE:")
                merged = True
                break
            time.sleep(0.05)

        assert merged
        assert any(s["id"] == ex_id for s in seen_similar), "AI did not receive cross-domain candidate"
        after = client.get(f"/api/assets/{ex_id}").json()
        assert after["domain"] == "storage", "UPDATE must preserve existing specific domain"
        assert "UTC" in after["content"]
        assert client.get("/api/overview").json()["counts"]["active_assets"] == 1

        # Also test ADD domain refinement when incoming domain is generic 'global'
        def fake_classify_add(_settings, _raw, _domain, _stype, _thint, _sim, namespace="global"):
            return {
                "action": "ADD",
                "target_id": None,
                "namespace": namespace,
                "type": "pitfall",
                "domain": "devops",
                "title": "Container timezone defaults to UTC",
                "summary": "Set TZ explicitly when scheduling cron jobs inside containers.",
                "content": "Set TZ=UTC or your local timezone in container env.",
                "tags": ["devops"],
                "triggers": ["timezone", "cron"],
                "reason": "New pitfall; refined domain from global to devops",
            }

        monkeypatch.setattr(worker_mod, "classify_by_ai", fake_classify_add)
        sub2 = client.post(
            "/api/inbox",
            json={
                "namespace": "global",
                "domain": "global",
                "raw_content": "DevOps pitfall: container cron jobs default to UTC timezone.",
            },
        ).json()
        inbox2_id = sub2["item"]["id"]

        deadline = time.time() + 5.0
        refined = False
        while time.time() < deadline:
            items = client.get("/api/inbox").json()["items"]
            cur = next((x for x in items if x["id"] == inbox2_id), None)
            if cur and cur["status"] == "done":
                new_asset = client.get(f"/api/assets/{cur['result_asset_id']}").json()
                assert new_asset["domain"] == "devops"
                refined = True
                break
            time.sleep(0.05)
        assert refined
