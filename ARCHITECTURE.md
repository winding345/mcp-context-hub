# MCP Context Hub 架构设计文档

**MCP Context Hub** 是一个面向个人与小团队的**轻量、跨端、多 Agent 共享持久化上下文中枢**。它通过标准 MCP 协议与统一数据库，收口所有 AI 客户端共享的五类长期上下文资产：

* **规则（`rule`）**：工程红线、安全约束、团队铁律
* **技能（`skill`）**：可复用 SOP 流程、本地自研脚本的路径与调用契约（只存触发器与调用方式，不复制源码本体）
* **知识（`fact` / `decision` / `pitfall`）**：系统客观事实、架构决策（ADR）、已证伪的避坑经验

---

## 1. 设计原则与部署边界

1. **轻量优先、单进程部署**：面向个人和小型研发团队，不引入 Elasticsearch、Redis、消息队列或图数据库；单进程服务同时提供 **MCP 接口**、**异步后台线程** 和 **Web Dashboard**。
   > **重要部署边界**：由于进程内维护了内存检索索引与单消费后台线程，**请始终以单进程模式运行**（不要设置 `uvicorn --workers > 1`，也不要让多个独立服务实例同时连同一个 MySQL/PostgreSQL 实例）。团队多人共享时，直接部署一台共享单进程实例并通过 `HOST=0.0.0.0` + `API_TOKEN` 共同访问即可。
2. **多关系数据库零成本切换**：业务数据通过 SQLAlchemy 统一存储，只需修改 `.env` 中的 `DATABASE_URL` 即可在 SQLite（默认零配置）、MySQL、PostgreSQL 间无缝切换。
3. **跨库一致的高速检索**：规避不同数据库全文检索语法与中文分词差异，服务在内存中维护活跃资产索引（BM25 + 触发器路由），正文支持检索（默认前 8000 字），实现亚毫秒级检索与统一排序效果。
4. **读写分离、边缘极简投稿**：干活的 AI 无需理解数据库结构和冲突合并，只需调极简的 `ctx_submit` 投递原始文本；繁重的分类、去重与落盘全部交给后台独立线程异步完成。
5. **简单可控的容灾备份**：内置两张与主表同构的滚动备份表（`assets_bak_latest` / `assets_bak_prev`），每日闲时自动滚动（带空表防误覆盖保护），并保留标准 JSON 导入/导出用于跨库迁移与外部留底。

---

## 2. 总体架构与工作流

```text
  [ Claude Code / Codex / Cursor / 任意 MCP 客户端 ]         [ 浏览器 Dashboard ]
                      │  MCP Streamable HTTP (/mcp)                  │  REST (/api/*)
                      ▼                                              ▼
+===================================================================================+
|                   MCP Context Hub 单进程本地/团队服务 (FastAPI)                    |
|                                                                                   |
|  ┌──────────────────────────────┐        ┌─────────────────────────────────────┐  |
|  │ 1. 读路径（多线程并发读）      │        │ 2. 写路径（快进快出，绝不阻塞 AI）   │  |
|  │  · ctx_get_rules -> 精确直出  │        │  · ctx_submit -> 密钥安检 & 活跃去重 │  |
|  │  · ctx_match_skills -> 路由表 │        │  · 写入 inbox 表 (status=pending)   │  |
|  │  · ctx_search -> 内存BM25卡片 │        │  · 推入 queue.Queue，毫秒级返回 OK  │  |
|  │  · ctx_read -> 校验active回库 │        └──────────────────┬──────────────────┘  |
|  └──────────────────────────────┘                           │                     |
|                                                             ▼                     |
|  ┌─────────────────────────────────────────────────────────────────────────────┐  |
|  │ 3. 后台常驻守护线程 (BackgroundWorker)                                       │  |
|  │  ① 启动恢复：自动将中断遗留的 processing 重置回 pending 并重入队列            │  |
|  │  ② 异步入库消费：前缀+加权规则分类 / 可选 AI 四态裁决(严格同域+活跃校验) -> 落库 │  |
|  │  ③ 每日闲时快照：>= SNAPSHOT_HOUR 触发、空表防呆、单事务滚动两张备份表        │  |
|  │  ④ 可选会话扫描器（默认关闭）：兼容 JSONL content/message 块结构提取标记片段  │  |
|  └─────────────────────────────────────────────────────────────────────────────┘  |
+===================================================================================+
                                          │ SQLAlchemy (SQLite / MySQL / PostgreSQL)
                                          ▼
         [ assets ]   [ inbox ]   [ assets_bak_latest ]   [ assets_bak_prev ]
```

---

## 3. 核心数据模型（2 核心表 + 2 备份表）

所有表均采用标准关系型字段，不依赖特定数据库方言。

### 3.1 `assets`（正式资产主表）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `VARCHAR(36)` PK | 12 位短 UUID |
| `type` | `VARCHAR(16)` | `rule` / `skill` / `fact` / `decision` / `pitfall` |
| `domain` | `VARCHAR(64)` | 项目或领域标识（默认 `global`） |
| `title` | `VARCHAR(255)` | 资产标题 |
| `summary` | `VARCHAR(500)` | 简明摘要（搜索列表优先返回，大幅节省上下文 Token） |
| `content` | `TEXT` | 完整 Markdown 正文（Skill 仅记录触发器、脚本路径与调用契约） |
| `tags` | `TEXT` | JSON 数组字符串，如 `["sqlite","wal"]` |
| `triggers` | `TEXT` | JSON 数组字符串，专供 `skill` 路由（如 `["*.csv","合并csv"]`） |
| `status` | `VARCHAR(16)` | `active`（生效）/ `archived`（归档屏蔽） |
| `source` | `VARCHAR(64)` | 来源标识（`manual` / `mcp` / `session-scanner` 等） |
| `created_at` / `updated_at` | `DATETIME` | 创建与最后修改时间（UTC） |

* 联合索引：`idx_assets_status_domain_type (status, domain, type)`。
* 冲突与过期治理：旧结论过时后直接置为 `archived`；内存索引仅加载 `active`，且 `ctx_read(id)` 默认拦截 `archived` 资产（除非显式传 `include_archived=true`）。

### 3.2 `inbox`（异步投稿暂存表）

记录来自 MCP `ctx_submit`、Dashboard 手动投稿及可选会话扫描器的原始文本，包含 `content_hash`（活跃态感知去重：仅对排队中或已入库且对应资产仍为 `active` 的记录去重，支持归档/删除后重新提交或 `force=true` 强制入队）、`status`（`pending` / `processing` / `done` / `ignored` / `failed`）、`result_asset_id` 和 `process_note`。服务启动时自动把上次异常中断遗留的 `processing` 重置为 `pending` 重新入队。

### 3.3 `assets_bak_latest` & `assets_bak_prev`（双表滚动快照）

通过共享字段 Mixin 生成，与 `assets` 100% 同构：
1. 每日在本地时间 `>= SNAPSHOT_HOUR`（默认 `03:00`）时检查一次，即使本机休眠错过整点，开机后也会补拍当日快照。
2. **无变动则跳过**，防止连续多天无改动冲掉历史备份；**空表保护**：主表为 0 行而 `assets_bak_latest` 非空时自动跳过滚动，避免误清空覆盖有效备份。
3. 有变动时在单个数据库事务内原子完成：`assets_bak_latest -> assets_bak_prev`，`assets -> assets_bak_latest`。

---

## 4. 三轨多层检索引擎（`app/search.py`）

1. **规则直出轨道（`ctx_get_rules`）**：按 `(domain, 'global')` 精确拉取全部生效 `rule`，不做模糊排序，确保红线零遗漏。
2. **技能路由轨道（`ctx_match_skills`）**：优先匹配 `file_paths` 文件后缀/Glob 规则（如 `*.csv`、`Dockerfile`）与意图短语 `triggers`，再结合关键词兜底（`limit` 上限 `1-15`）。
3. **两段式渐进检索（`ctx_search` -> `ctx_read`）**：
   * 第 1 层：硬元数据剪枝（`status='active'` + `domain` + `type`）；
   * 第 2 层：加权 BM25（标题 3x / 标签与触发器 2.5x / 摘要 1.5x / 正文前 8000 字 0.5x）+ 精确子串加分；无 `jieba` 时中文默认采用精准 bigram 分词，避免单字噪音；
   * 第 3 层：仅返回轻量摘要卡片，由 AI 挑出目标 ID 再调 `ctx_read(id)` 回表读完整正文。

---

## 5. MCP Streamable HTTP 协议兼容（`/mcp`）

* 实现标准 MCP JSON-RPC 2.0 over Streamable HTTP（协议版本 `2025-03-26`）：
  * `POST /mcp` 支持单条请求、JSON-RPC 批量数组（Batch）、通知类静默返回 `202 Accepted` 及非法入参返回 `-32600`。
  * `GET /mcp` 遇到 `Accept: text/event-stream` SSE 探测及 `DELETE /mcp` 均按规范返回 `405 Method Not Allowed`。
  * 开启 `API_TOKEN` 时采用 `hmac.compare_digest` 恒定时间比对，并自动放行 `OPTIONS` 跨域预检。

| 工具名 | 用途 | 关键参数 |
| :--- | :--- | :--- |
| `ctx_get_rules` | 拉取当前域 + 全局生效红线 | `domain` |
| `ctx_match_skills` | 按任务意图或当前文件匹配 Skill/脚本 | `query`, `file_paths`, `domain`, `limit (1-15)` |
| `ctx_search` | 多层检索并返回摘要卡片 | `query`, `domain`, `type`, `limit (1-30)` |
| `ctx_read` | 按 ID 读取完整正文（默认屏蔽已归档） | `id`, `include_archived` |
| `ctx_submit` | 投递新素材至异步入库队列 | `raw_content`, `domain`, `suggested_type`, `title_hint`, `source`, `force` |
