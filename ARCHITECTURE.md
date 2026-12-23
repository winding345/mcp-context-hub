# MCP Context Hub 架构设计文档（v1.2.0）

**MCP Context Hub** 是一个面向个人与小团队的**轻量、跨端、多 Agent 共享持久化上下文与脚本中枢**。它保持**单进程极简架构**，不引入 Redis / ES / 复杂账号登录系统，同时提供：

1. **五类持久化上下文资产**：规则（`rule`）、技能与调用契约（`skill`）、事实（`fact`）、架构决策（`decision`）、避坑录（`pitfall`）。
2. **轻量强隔离 `namespace` + `Token → NS` ACL**：无密码账号体系，通过数据库托管的 SHA-256 令牌控制每个客户端/成员的读写 Namespace 权限边界，100% 兼容原有 `.env` 超级管理员 `API_TOKEN` 与本地免鉴权模式。
3. **独立 `scripts` 脚本仓库与直链下载**：脚本源码彻底隔离出 BM25 索引与 LLM 上下文，支持 HTTP 直链下载、`ETag/304` 与 `X-Content-SHA256` 校验。
4. **可选 `INBOX_AUTO_INGEST=false` 人工审核闸门**：防止 AI 自由往正式库灌噪音，需在 Dashboard 或通过 `/api/inbox/{id}/approve` 批准后入库。

---

## 1. 设计原则与部署边界

* **单进程部署**：内存 BM25 索引与后台异步消费线程位于同一进程内，**请勿使用 `--workers > 1` 或多副本实例连接同一个 MySQL / PostgreSQL**。小团队共享直接部署一台单进程服务，开启 `HOST=0.0.0.0` + `API_TOKEN`（及按需分发受限 `mch_...` Token）即可。
* **多关系数据库零成本切换**：通过 SQLAlchemy 兼容 SQLite（默认 WAL 模式）、MySQL、PostgreSQL；`init_db()` 内置幂等列检查，老版本 `v1.1.x` 数据库升级到 `v1.2.0` 时自动补齐 `namespace` 列（默认 `'global'`）。
* **脚本真身与知识解耦**：`assets` 存文字规则/技能契约/知识并进入内存 BM25；`scripts` 存可执行脚本源码，**永不进 BM25、永不塞进 MCP 文本上下文**，关联 `skill` 时仅返回轻量下载元数据。

---

## 2. 总体数据流

```text
  [ Claude Code / Codex / Cursor / curl ]                      [ 浏览器 Dashboard ]
       │  /mcp (?ns=...) & /scripts/{ns}/{name}                      │  /api/*
       ▼                                                             ▼
+======================================================================================+
|                   MCP Context Hub 单进程服务 (FastAPI, v1.2.0)                        |
|  ┌────────────────────────────────────────────────────────────────────────────────┐  |
|  │ 鉴权与 ACL 层 (app/auth.py)：免鉴权(无Token) / API_TOKEN(超管) / access_tokens  │  |
|  │ 统一 UTF-8 bytes hmac.compare_digest，严格校验 read_ns / write_ns / is_admin   │  |
|  └────────────────────────────────────────────────────────────────────────────────┘  |
|                                                                                      |
|  ┌──────────────────────────────┐        ┌────────────────────────────────────────┐  |
|  │ 读路径（按 effective_read_ns）│        │ 写路径（按 resolve_write_ns 强校验）     │  |
|  │  · ctx_get_rules / ctx_search │        │  · ctx_submit -> 密钥安检 & 活跃去重   │  |
|  │  · ctx_match_skills (+scripts)│        │  · 落盘 inbox(namespace, pending)     │  |
|  │  · ctx_read (越权统一not found)│       │  · AUTO=true 入队 / false 等人工批准  │  |
|  │  · /scripts/{ns}/{name} ETag  │        └──────────────────┬─────────────────────┘  |
|  └──────────────────────────────┘                           ▼                        |
|  ┌────────────────────────────────────────────────────────────────────────────────┐  |
|  │ 后台守护线程 (BackgroundWorker)                                                 │  |
|  │  ① 启动将 processing 恢复为 pending（仅 AUTO=true 自动入队）                    │  |
|  │  ② 规则计分 / AI 四态裁决（严格同 namespace + 同 domain + active 护栏）         │  |
|  │  ③ 每日闲时双表滚动快照（同步覆盖 assets + scripts，带空表防误覆盖保护）         │  |
|  │  ④ 可选会话扫描器（支持 SESSION_SCAN_NAMESPACE，遵循 INBOX_AUTO_INGEST）        │  |
|  └────────────────────────────────────────────────────────────────────────────────┘  |
+======================================================================================+
                                          │ SQLAlchemy (SQLite / MySQL / PostgreSQL)
                                          ▼
  [ assets / _bak_latest / _bak_prev ]  [ scripts / _bak_latest / _bak_prev ]
  [ inbox ]                             [ access_tokens ]
```

---

## 3. 核心表结构变更（v1.2.0）

### 3.1 `assets` / `assets_bak_latest` / `assets_bak_prev` & `inbox`
* 新增 `namespace VARCHAR(64) NOT NULL DEFAULT 'global'`。
* `assets` 复合索引升级为 `idx_assets_ns_status_domain_type (namespace, status, domain, type)`。
* `inbox` 去重哈希升级为 `SHA256("{namespace}::{domain}::{normalized_content}")`。

### 3.2 `access_tokens`（轻量 Token → Namespace ACL）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `VARCHAR(36)` PK | 短 UUID |
| `label` | `VARCHAR(64)` | 令牌标识（如 `crew-flink`、`personal`） |
| `token_hash` | `VARCHAR(64)` UNIQUE | 明文 Token 的 SHA-256 哈希（仅创建时返回一次明文 `mch_<32hex>`） |
| `allowed_read_ns` | `TEXT` | JSON 数组，如 `["crew-flink","global"]` 或 `["*"]` |
| `allowed_write_ns` | `TEXT` | JSON 数组，如 `["crew-flink"]` 或 `["*"]` |
| `is_admin` | `BOOLEAN` | 是否管理员 |
| `enabled` | `BOOLEAN` | 是否启用 |
| `created_at` | `DATETIME` | UTC 创建时间 |

### 3.3 `scripts` / `scripts_bak_latest` / `scripts_bak_prev`
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `VARCHAR(36)` PK | 短 UUID |
| `namespace` / `domain` | `VARCHAR(64)` | 默认 `global`，复用同一套 ACL |
| `name` | `VARCHAR(128)` | 文件名（如 `merge_csv.py`），约束 `UNIQUE(namespace, name)` |
| `asset_id` | `VARCHAR(36)` NULL | 可选关联 `skill` 资产 ID（不设硬外键） |
| `runtime` | `VARCHAR(64)` | 可选，如 `python3` / `bash` / `node` |
| `summary` | `VARCHAR(500)` | 简短用途说明 |
| `content` | `TEXT` | 完整脚本源码（**不进 BM25、不进 MCP 搜索正文**） |
| `content_hash` | `VARCHAR(64)` | `content` 的 SHA-256（用于 `ETag` 与 `X-Content-SHA256`） |
| `created_at` / `updated_at` | `DATETIME` | UTC 时间 |

---

## 4. 权限边界与防泄露矩阵

* **零配置向后兼容**：无 `.env API_TOKEN` 且无启用的 `access_tokens` 记录时，保持本地免鉴权开放模式；一旦任一生效，对 `/api/*`、`/mcp`、`/scripts/*` 强制 Bearer 校验。
* **视角收敛**：客户端可通过 `/mcp?ns=<ns>` 或 `X-Context-Namespace: <ns>` 指定当前会话默认 namespace；未授权 namespace 直接返回 `403`（MCP 工具返回 `isError: true`）。
* **全链路隔离**：
  * `InMemorySearchIndex` 的 `get_rules` / `match_skills` / `search` / `list_domains` 全部前置 `effective_read_ns` 硬过滤，`available_domains` 绝不泄露未授权 namespace 独有域名。
  * `ctx_read(id)` 遇到未授权 namespace 的 ID 统一返回 `not found`，不泄露 ID 是否存在。
  * 管理员接口（`/api/tokens*`、`POST /api/snapshots/run`、`POST /api/snapshots/restore`、`POST /api/import` 的 `replace` 模式、`POST /api/scanner/trigger`）非 admin 一律返回 `403`。
  * `GET /api/export` 输出 `mcp-context-hub-export-v2`（含 `assets` + `scripts`），按当前 Token 授权的 `read_ns` 过滤；导入向下兼容 `v1`。
