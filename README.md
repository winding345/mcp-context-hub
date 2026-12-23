# mcp-context-hub

> A lightweight MCP server & Dashboard for sharing **Rules**, **Skills (SOPs & script contracts)**, **Executable Scripts**, and **Knowledge (Facts / Decisions / Pitfalls)** across AI coding agents — with **Namespace Token ACL**, **Manual Review Gate**, and SQLite / MySQL / PostgreSQL support.

让 Claude Code、Codex、Cursor、Windsurf 等多个 AI 客户端共享同一套**规则红线（Rule）**、**技能手册（Skill）**、**可直链下载的托管脚本（Scripts）**和**长期工程知识（Fact / Decision / Pitfall）**——单进程开箱即用，零重型依赖。

---

## 环境要求

* **Python >= 3.10**（推荐 Python 3.11+）
* 数据库：默认内置 SQLite（零配置）；可选 MySQL / PostgreSQL（老版本 `v1.1.x` 数据库启动时自动补齐 `namespace` 列）

---

## v1.2.0 核心特性

* **轻量强隔离 `namespace` + `Token → NS` ACL**：无需账号密码体系，管理员可在 Dashboard 签发带 `allowed_read_ns` / `allowed_write_ns` 的 `mch_...` 令牌（仅存 SHA-256 哈希），不同项目或成员严格隔离；未配置任何令牌时保持本地免鉴权，`.env` 的 `API_TOKEN` 始终保留为超级管理员。
* **独立 `scripts` 脚本仓库与 HTTP 直链下载**：脚本源码集中存 Hub，**彻底隔离出 BM25 索引与 LLM 上下文**（零 Token 浪费）。支持 `/api/scripts/{id}/download` 与 `/scripts/{namespace}/{name}`，返回 `ETag`（支持 `304 Not Modified`）与 `X-Content-SHA256`。关联到 `skill` 资产后，`ctx_read` 与 `ctx_match_skills` 仅附带轻量下载链接与 SHA-256。
* **可选 `INBOX_AUTO_INGEST=false` 人工审核闸门**：默认 `true` 自动入库；设为 `false` 时，AI 投递的内容先停留在 `inbox (status=pending)`，在 Dashboard 点「✅ 批准入库」或调用 `POST /api/inbox/{id}/approve` 后才正式分类入库。
* **双表滚动快照 + JSON v2 迁移**：`assets` 与 `scripts` 均配备 `latest` / `prev` 同构滚动备份表（带空表防误覆盖保护）；JSON 导出升级为 `v2`（同时含 `assets` 与 `scripts`），导入完全兼容 `v1`。
* **零前端构建依赖的现代 Dashboard**：深浅色切换、上下文资产库、脚本仓库、收件箱审核、快照 Diff 回滚、在线 MCP 调试台及令牌 ACL 管理。

---

## 30 秒快速启动

```bash
git clone <your-repo-url> mcp-context-hub
cd mcp-context-hub
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
pip install jieba           # 可选，推荐中文用户安装以提升检索效果

cp .env.example .env
python run.py --seed
```

启动后访问：
* **Web Dashboard**：`http://127.0.0.1:8080`
* **MCP Streamable HTTP 端点**：`http://127.0.0.1:8080/mcp`（支持 `?ns=<namespace>` 或 `X-Context-Namespace` 收敛视角）
* **脚本直链下载**：`http://127.0.0.1:8080/scripts/<namespace>/<name>`
* **健康检查**：`http://127.0.0.1:8080/health`

---

## 接入 AI 客户端与 Namespace ACL

### 免鉴权（本地单人默认）
```json
{
  "mcpServers": {
    "mcp-context-hub": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp"
    }
  }
}
```

### 多项目 / 小团队隔离（使用 Token ACL + 视角收敛）
在 Dashboard「系统与令牌」页创建受限令牌（例如 `read=["crew-flink","global"]`, `write=["crew-flink"]`），客户端配置如下：

```json
{
  "mcpServers": {
    "mcp-context-hub": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp?ns=crew-flink",
      "headers": {
        "Authorization": "Bearer mch_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
      }
    }
  }
}
```

### 直接下载托管脚本（零 LLM Token 消耗）

```bash
curl -fsSL -H "Authorization: Bearer <YOUR_TOKEN>" \
  "http://127.0.0.1:8080/scripts/global/merge_csv.py" \
  -o /tmp/merge_csv.py && python3 /tmp/merge_csv.py --dry-run
```

---

## 人工审核闸门（防 AI 灌噪音）

在 `.env` 中关闭自动入库：

```env
INBOX_AUTO_INGEST=false
```

此时 `ctx_submit`、`POST /api/inbox` 与 `session-scanner` 写入的记录会保持 `pending` 状态等待人工审核，在 Dashboard「异步收件箱」点击 **✅ 批准入库**（或调用 `POST /api/inbox/{id}/approve`，支持覆盖 `namespace` / `domain` / `suggested_type` / `title_hint`）后才触发后台分类落库。

---

## 切换数据库与单进程部署边界

编辑 `.env` 中的 `DATABASE_URL` 并安装对应驱动即可：

```env
# SQLite（默认）
DATABASE_URL=sqlite:///./data/mcp_context_hub.db

# MySQL（pip install pymysql cryptography）
DATABASE_URL=mysql+pymysql://user:password@127.0.0.1:3306/mcp_context_hub?charset=utf8mb4

# PostgreSQL（pip install psycopg2-binary）
DATABASE_URL=postgresql+psycopg2://user:password@127.0.0.1:5432/mcp_context_hub
```

> **⚠️ 单进程部署说明（重要）**：
> 本服务在进程内存中维护检索索引和异步入库线程，**严禁以多进程模式（`uvicorn --workers > 1`）或多副本实例连接同一个 MySQL/PostgreSQL 数据库**。
> 团队共享请运行单个服务进程，设置 `HOST=0.0.0.0` 与 `API_TOKEN`，再通过「系统与令牌」为各成员/项目签发受限 Token。

---

## Docker 部署

```bash
cp .env.example .env
docker compose up -d --build
```

---

## 运行测试

```bash
pip install pytest
pytest -v
```
