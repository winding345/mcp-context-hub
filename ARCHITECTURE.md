# MCP Context Hub 架构设计文档

**MCP Context Hub** 是一个面向个人与小团队的**轻量、跨端、多 Agent 共享持久化上下文中枢**。它通过标准 MCP 协议与统一数据库，收口所有 AI 客户端共享的五类长期上下文资产：

* **规则（`rule`）**：工程红线、安全约束、团队铁律
* **技能（`skill`）**：可复用 SOP 流程、本地自研脚本的路径与调用契约
* **知识（`fact` / `decision` / `pitfall`）**：系统客观事实、架构决策（ADR）、已证伪的避坑经验

---

## 1. 设计原则

1. **轻量优先、拒绝冗余容错**：面向个人和小型研发团队，不引入 Elasticsearch、Redis、消息队列或图数据库；单进程服务同时提供 **MCP 接口**、**异步后台线程** 和 **Web Dashboard**。
2. **多关系数据库零成本切换**：业务数据通过 SQLAlchemy 统一存储，只需修改 `.env` 中的 `DATABASE_URL` 即可在 SQLite（默认零配置）、MySQL、PostgreSQL 间无缝切换。
3. **跨库一致的高速检索**：规避不同数据库全文检索语法与中文分词差异，服务在内存中维护轻量的活跃元数据索引（BM25 + 触发器路由），实现亚毫秒级检索与统一排序效果。
4. **读写分离、边缘极简投稿**：干活的 AI 无需理解数据库结构和冲突合并，只需调极简的 `ctx_submit` 投递原始文本；繁重的分类、去重与落盘全部交给后台独立线程异步完成。
5. **简单可控的容灾备份**：内置两张与主表同构的滚动备份表（`assets_bak_latest` / `assets_bak_prev`），每日闲时自动滚动，并保留标准 JSON 导入/导出用于跨库迁移与外部留底。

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
|  │  · ctx_get_rules -> 精确直出  │        │  · ctx_submit -> 密钥安检 & Hash去重 │  |
|  │  · ctx_match_skills -> 路由表 │        │  · 写入 inbox 表 (status=pending)   │  |
|  │  · ctx_search -> 内存BM25卡片 │        │  · 推入 queue.Queue，毫秒级返回 OK  │  |
|  │  · ctx_read -> 主键回DB读正文 │        └──────────────────┬──────────────────┘  |
|  └──────────────────────────────┘                           │                     |
|                                                             ▼                     |
|  ┌─────────────────────────────────────────────────────────────────────────────┐  |
|  │ 3. 后台常驻守护线程 (BackgroundWorker)                                       │  |
|  │  ① 异步入库消费：拉取队列 -> 纯规则分类 / 可选 AI 四态裁决 -> 落库 & 刷新索引  │  |
|  │  ② 每日闲时快照：检测变动 -> 原子滚动 assets -> bak_latest -> bak_prev       │  |
|  │  ③ 可选会话扫描器（默认关闭）：定时扫描配置目录中的标记片段，投递进 inbox      │  |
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
| `content` | `TEXT` | 完整 Markdown 正文（Skill 可记录本地脚本路径、参数与注意事项） |
| `tags` | `TEXT` | JSON 数组字符串，如 `["sqlite","wal"]` |
| `triggers` | `TEXT` | JSON 数组字符串，专供 `skill` 路由（如 `["*.csv","合并csv"]`） |
| `status` | `VARCHAR(16)` | `active`（生效）/ `archived`（归档屏蔽） |
| `source` | `VARCHAR(64)` | 来源标识（`manual` / `mcp` / `session-scanner` 等） |
| `created_at` / `updated_at` | `DATETIME` | 创建与最后修改时间（UTC） |

* 联合索引：`idx_assets_status_domain_type (status, domain, type)`。
* 冲突与过期治理：旧结论过时后直接置为 `archived`，内存检索层仅加载 `status = 'active'` 条目，彻底杜绝旧知识幽灵复活。

### 3.2 `inbox`（异步投稿暂存表）

记录来自 MCP `ctx_submit`、Dashboard 手动投稿及可选会话扫描器的原始文本，包含 `content_hash`（SHA-256 精确去重）、`status`（`pending` / `processing` / `done` / `ignored` / `failed`）、`result_asset_id` 和 `process_note`。服务重启时会自动重新加载未处理的 `pending` 记录，确保零丢失。

### 3.3 `assets_bak_latest` & `assets_bak_prev`（双表滚动快照）

通过共享字段 Mixin 生成，与 `assets` 100% 同构：
1. 每日在配置的闲时整点（默认 `03:00`）对比 `assets` 与 `assets_bak_latest` 的 `(count, max(updated_at))`。
2. **无变动则跳过**，防止连续多天无改动冲掉有效的历史备份。
3. 有变动时在单个数据库事务内完成：`assets_bak_latest -> assets_bak_prev`，`assets -> assets_bak_latest`。
4. 支持在 Dashboard 里按表或按单条资产进行可视化 Diff 对比与一键回滚。

---

## 4. 三轨多层检索引擎（`app/search.py`）

针对不同资产形态采用差异化召回策略：

1. **规则直出轨道（`ctx_get_rules`）**：按 `(domain, 'global')` 精确拉取全部生效 `rule`，不做模糊排序，确保红线零遗漏。
2. **技能路由轨道（`ctx_match_skills`）**：优先匹配 `file_paths` 文件后缀/Glob 规则（如 `*.csv`、`Dockerfile`）与意图短语 `triggers`，再结合关键词兜底，在 AI 动手造轮子前精准命中已有 SOP 或本地脚本。
3. **两段式渐进检索（`ctx_search` -> `ctx_read`）**：
   * 第 1 层：硬元数据剪枝（`status='active'` + `domain` + `type`）；
   * 第 2 层：加权 BM25（标题 3x / 标签与触发器 2.5x / 摘要 1.5x）+ 精确子串加分；
   * 第 3 层：仅返回轻量摘要卡片，由 AI 自行挑出目标 ID 再调 `ctx_read(id)` 回表读完整正文。

---

## 5. 后台异步入库与可选定时会话扫描（`app/worker.py`）

* **默认纯规则分类（零成本）**：按关键词启发式判定资产类型、提取标题与摘要、解析 `#tag` 和文件 Glob，并合并同域同名记录。
* **可选 AI 智能分类（`AI_ENABLED=true`）**：对接任意 OpenAI 兼容接口（OpenAI / DeepSeek / Ollama / OneAPI 等），结合同域 Top-5 相似资产执行四态裁决（`ADD` / `UPDATE` / `SUPERSEDE` / `NOOP`）；触发 `SUPERSEDE` 时自动将旧条归档；若外部 API 异常则平滑降级为规则模式，永不丢数据。
* **可选定时会话扫描器（`SESSION_SCANNER_ENABLED=false` 默认关闭）**：作为旁路兜底通道，按配置周期增量扫描指定目录中的 `.md` / `.txt` / `.jsonl` 会话记录，提取显式标记（`CTX:` / `@ctx` / `[CTX]`）的高价值片段并复用同一条 `inbox` 异步入库链路，避免全量抓聊天噪音污染上下文库。

---

## 6. MCP 工具契约（`/mcp`）

服务实现了标准 MCP JSON-RPC 2.0 over Streamable HTTP 协议，仅暴露 5 个高内聚工具以最小化上下文占用：

| 工具名 | 用途 | 关键参数 |
| :--- | :--- | :--- |
| `ctx_get_rules` | 拉取当前域 + 全局生效红线 | `domain` |
| `ctx_match_skills` | 按任务意图或当前文件匹配 Skill/脚本 | `query`, `file_paths`, `domain`, `limit` |
| `ctx_search` | 多层检索并返回摘要卡片 | `query`, `domain`, `type`, `limit` |
| `ctx_read` | 按 ID 读取完整 Markdown 正文 | `id` |
| `ctx_submit` | 投递新素材至异步入库队列 | `raw_content`, `domain`, `suggested_type`, `title_hint`, `source` |
