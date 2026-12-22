# mcp-context-hub

> A lightweight MCP server & Dashboard for sharing **Rules**, **Skills (SOPs & local scripts)**, and **Knowledge (Facts / Decisions / Pitfalls)** across AI coding agents — with SQLite / MySQL / PostgreSQL support.

让 Claude Code、Codex、Cursor、Windsurf 等多个 AI 客户端共享同一套**规则红线（Rule）**、**技能与本地脚本手册（Skill）**和**长期工程知识（Fact / Decision / Pitfall）**——开箱即用，零重型依赖，单进程全包。

---

## 环境要求

* **Python >= 3.10**（推荐 Python 3.11+）
* 数据库：默认内置 SQLite（零配置）；可选 MySQL / PostgreSQL

---

## 核心特性

* **开箱即用，单进程全包**：一个轻量 Python 服务同时托管 **MCP HTTP 接口 (`/mcp`)**、**异步入库守护线程** 和 **现代化 Web Dashboard (`/`)**。
* **统一五类持久化上下文资产**：通过 `type` 将 `rule`（规则）、`skill`（SOP 与本地脚本调用契约）、`fact`（事实）、`decision`（决策 ADR）、`pitfall`（避坑记录）统一治理，检索时三轨分流。
* **多数据库无缝兼容**：默认内置 SQLite（WAL 模式，零配置）；小团队共享只需改一行 `.env` 里的 `DATABASE_URL` 即可切换至 MySQL 或 PostgreSQL。
* **读写解耦的异步入库**：AI 通过极简的 `ctx_submit` 投递素材（毫秒级返回），后台线程异步完成分类、去重与索引刷新；默认采用**前缀 + 加权关键词规则引擎（零 Token 成本）**，也支持一键开启 **OpenAI 兼容 AI 四态裁决（ADD / UPDATE / SUPERSEDE / NOOP）**。
* **双表滚动快照 + JSON 迁移**：内置 `assets_bak_latest` 与 `assets_bak_prev` 两张同构备份表，每日闲时自动滚动（无改动跳过 + 空表误覆盖防呆），支持 Dashboard 差异对比与单条/整表秒级回滚；同时支持标准 JSON 合并/覆盖导入导出。
* **可选定时会话扫描器**：默认关闭，按需开启后可定期扫描本地会话导出目录（兼容 `.md` / `.txt` 及主流 Agent 的 `.jsonl` 嵌套消息格式）中带 `CTX:` / `@ctx` 标记的片段自动入库。
* **零前端构建依赖的精致 Dashboard**：支持深浅色切换、Markdown 实时预览、队列监控、快照 Diff 回滚以及在线 **MCP 调试台**。

---

## 30 秒快速启动

### 1. 安装依赖

```bash
git clone <your-repo-url> mcp-context-hub
cd mcp-context-hub
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 中文检索体验进阶（可选，推荐中文用户安装）
pip install jieba
```

### 2. 初始化配置

```bash
cp .env.example .env
```

默认配置使用本地 SQLite（`./data/mcp_context_hub.db`），无需额外安装任何数据库。

### 3. 启动服务（首次启动推荐加 `--seed` 写入示例资产）

```bash
python run.py --seed
```

启动后访问：
* **Web Dashboard**：`http://127.0.0.1:8080`
* **MCP Streamable HTTP 端点**：`http://127.0.0.1:8080/mcp`
* **健康检查**：`http://127.0.0.1:8080/health`

---

## 切换数据库与团队共享边界

编辑 `.env` 中的 `DATABASE_URL` 并安装对应驱动即可，表结构会在首次启动时自动创建：

```env
# SQLite（默认，个人本地使用）
DATABASE_URL=sqlite:///./data/mcp_context_hub.db

# MySQL（团队共享，需 pip install pymysql cryptography）
DATABASE_URL=mysql+pymysql://user:password@127.0.0.1:3306/mcp_context_hub?charset=utf8mb4

# PostgreSQL（需 pip install psycopg2-binary）
DATABASE_URL=postgresql+psycopg2://user:password@127.0.0.1:5432/mcp_context_hub
```

> **⚠️ 单进程部署说明（重要）**：
> 本服务在进程内存中维护检索索引和异步入库线程，**严禁以多进程模式（`uvicorn --workers > 1`）或多副本实例连接同一个 MySQL/PostgreSQL 数据库**。
> 个人或小团队共享的正确方式是：**在局域网/服务器上运行单个服务进程**，在 `.env` 中配置 `HOST=0.0.0.0` 和 `API_TOKEN=<强随机令牌>`，团队成员与所有 AI 客户端共同连接同一个 HTTP 地址即可。

> **跨库迁移技巧**：前期用 SQLite 积累的资产，可在 Dashboard 的「快照与备份」页点击 **导出 JSON**，切到 MySQL 后点击 **导入 JSON**（支持合并或覆盖模式）无缝迁移。

---

## 接入 AI 客户端（MCP 配置）

在任何支持 Streamable HTTP MCP 的客户端（Claude Code、Codex、Cursor、Windsurf 等）中添加以下配置：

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

如果在 `.env` 中设置了 `API_TOKEN`，则加上请求头：

```json
{
  "mcpServers": {
    "mcp-context-hub": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp",
      "headers": {
        "Authorization": "Bearer your-secret-token"
      }
    }
  }
}
```

### 暴露的 5 个 MCP 工具

1. **`ctx_get_rules(domain)`**：拉取当前项目与全局的所有生效规则红线。
2. **`ctx_match_skills(query, file_paths, domain, limit)`**：根据任务意图或当前文件名匹配 SOP 或本地脚本调用方式（上限 15 条）。
3. **`ctx_search(query, domain, type, limit)`**：多层检索并返回轻量摘要卡片（节省上下文 Token）。
4. **`ctx_read(id, include_archived)`**：按资产 ID 读取完整 Markdown 正文（默认拦截已归档记录，避免旧知识复活）。
5. **`ctx_submit(raw_content, domain, suggested_type, title_hint, source, force)`**：将新结论或避坑记录投递到后台异步入库队列。

---

## 可选高级配置

### 开启 AI 自动分类与冲突归并

默认使用纯规则引擎（零 Token 消耗）。如需更精准的语义摘要与旧知识自动归档（`SUPERSEDE`），在 `.env` 中开启任意 OpenAI 兼容模型：

```env
AI_ENABLED=true
AI_BASE_URL=https://api.openai.com/v1
AI_API_KEY=your-api-key
AI_MODEL=gpt-4o-mini
```

### 开启定时会话扫描器（默认关闭）

如果你习惯把会话记录导出到本地目录，并在聊天中用 `CTX:` 或 `@ctx` 标记值得沉淀的结论，可开启定时扫描：

```env
SESSION_SCANNER_ENABLED=true
SESSION_SCAN_DIRS=/path/to/session_exports,/another/dir
SESSION_SCAN_INTERVAL_MINUTES=30
SESSION_SCAN_DOMAIN=global
```

> 说明：会话扫描器对已扫描过的 `content_hash` 保持跨重启幂等，在 Dashboard 删除某条由扫描器入库的资产后，重启服务不会自动“复活”同一旧片段；如需重新入库，可在收件箱点「重跑」或通过 `ctx_submit` 手动提交。

---

## Docker 部署

```bash
cp .env.example .env
# 在 .env 中按需调整 TZ（默认 Asia/Shanghai）和 API_TOKEN
docker compose up -d --build
```

---

## 目录结构

```text
mcp-context-hub/
├── README.md            # 快速上手与部署说明
├── ARCHITECTURE.md      # 架构设计与数据流说明
├── pyproject.toml       # 项目元数据与 Python >= 3.10 约束
├── .env.example         # 环境变量配置模板（无敏感信息）
├── requirements.txt     # Python 依赖清单
├── Dockerfile           # 容器构建文件（含 tzdata）
├── docker-compose.yml   # 一键容器编排
├── run.py               # 启动入口（支持 --seed 初始化示例数据）
├── app/
│   ├── config.py        # 配置加载
│   ├── database.py      # 多库模型（assets / inbox / 双滚动备份表）与快照/导入导出
│   ├── search.py        # 跨库一致的内存多层检索引擎（BM25 + Skill 触发器路由）
│   ├── worker.py        # 后台守护线程（异步入库 + 每日滚动快照 + 可选会话扫描）
│   ├── mcp_server.py    # 标准 MCP JSON-RPC 2.0 协议实现（ctx_* 工具集，含批量请求）
│   ├── api.py           # Dashboard REST API
│   └── main.py          # FastAPI 主入口
├── web/
│   └── index.html       # 现代单文件 Web Dashboard
└── tests/
    └── test_core.py     # 覆盖全链路与回归场景的自动化测试套件
```

---

## 运行测试

```bash
pip install pytest
pytest -v
```
