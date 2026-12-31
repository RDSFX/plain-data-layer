# 平台服务、持久化与运维模块设计（`src/plain_data_layer/platform/`）

## 1. 模块拆分地图

平台层按“传输层 / 路由层 / 业务服务层 / 存储与基础设施层”清晰解耦，全部大文件均已拆分为高内聚子模块：

| 层次 | 门面文件 | 拆分子模块与职责 |
| --- | --- | --- |
| HTTP 传输层 | `server.py` | `ThreadingHTTPServer`、错误处理、纯头部鉴权、静态资源服务（防路径穿越） |
| 声明式路由层 | `routes.py` | `routes_common.py`（`RequestContext` 与辅助）、`routes_platform.py`（健康/DB/源/批次/节点/调度）、`routes_agents.py`（配置/提示词/编排/自定义角色/模板/工作流）、`routes_sessions.py`（会话/消息路由/SSE） |
| 业务服务层 | `service.py` | `service_execution.py`（版本注册/切换/导出/执行/重放/双端复验，通过 `_svc_mod()` 保持 `mock.patch` 兼容）、`service_queries.py`（批次/记录/溯源/聚合/分页预览/总览）、`service_ops.py`（PG 运维/人工修正/节点/调度/LLM 配置） |
| 持久化层 | `store.py` / `pg_store.py` | `pg_schema.py`（DDL、常量、可选 `psycopg` 导入与配置脱敏）、`pg_sync.py`（6 个按表快照写入函数、`save_state_snapshot` 17 行、会话与磁盘同步）、`pg_queries.py`（分页查询） |
| 运维与调度 | `cron.py` / `singbox.py` | 并发防重入北京时间 Cron 调度器；Sing-Box 节点、URI 导入与链式出口管理 |
| Web 控制台 | `web/` | `index.html`、`app.js`、`ui.js`、`style.css`、`tokens.css` |

## 2. HTTP 服务与安全模型

- **默认监听地址**：`scripts/start_server.py` 默认 `--host 127.0.0.1`。当绑定至非回环地址且未设置 `--auth-token` / `PDL_API_TOKEN` 时，启动日志输出 `[SECURITY WARNING]`。
- **纯头部鉴权**：开启鉴权后，除 `/`、`/index.html`、`/api/health` 与 `/assets/*` 外，所有受保护接口（包括 **SSE 事件流**与**流程包导出**）均仅接受：
  - `Authorization: Bearer <token>`
  - `X-API-Token: <token>`
- **禁用 URL Token**：彻底移除 `?token=` 查询参数鉴权，避免令牌进入浏览器历史或访问日志。
- **前端适配（`ui.js` / `app.js`）**：下载使用 `df.download`（`fetch` + `Blob`），SSE 使用 `df.openEventStream`（`fetch` + `ReadableStream`）；遇到 `401` 自动弹出令牌输入框并重试。
- **静态资源防护**：`/assets/` 路径经 `resolve()` + `is_relative_to(WEB_DIR)` 校验，阻断目录穿越。

## 3. 双存储架构与 PostgreSQL 表设计

```mermaid
flowchart TB
    Svc["PlatformService"] --> Store["PlatformStore (线程锁保护)"]
    Store -->|"enabled & connected"| PG["PostgresStore (pg_store / pg_sync / pg_queries)"]
    Store -->|"本地镜像 / 不可用时降级"| JSON["data/state.json (临时文件 + os.replace 原子写)"]
    PG -.->|"异常时 record_error + WARNING 日志"| Err["/api/db/status (backend=json_fallback, last_error)"]
```

DSN 解析优先级：`--pg-dsn` > 环境变量 `PDL_PG_DSN` > `config/database.yaml`。

表结构（`pg_schema.py`，初始化使用 `pg_advisory_xact_lock` 防并发建表竞争）：

| 表名 | 核心职责 |
| --- | --- |
| `pdl_schema_meta` | Schema 版本元信息 |
| `pdl_sources` | 数据源元信息、`active_version`、`active_batch_id` 与版本历史 |
| `pdl_source_versions` | 各数据源每个版本的包路径、`manifest_sha256`、能力声明与双端复验报告 |
| `pdl_batches` | 批次索引、退出码、门禁结论、覆盖率、耗时与完整 `run_payload` |
| `pdl_clean_records` | 正式放行批次的清洗记录明细（支撑分页查询与大类聚合） |
| `pdl_in_flight` | 在途批次表，锁定启动时的 `pinned_version` |
| `pdl_nodes` | 采集与代理节点配置（严禁存储明文私密凭据） |
| `pdl_schedules` | Cron 定时任务配置与最近执行状态/错误 |
| `pdl_agent_invocations` | 人工发起修正/协作的审计调用记录 |
| `pdl_agent_sessions` | 协作会话元数据 |
| `pdl_agent_events` | 会话事件与 SSE 增量流存储 |

可靠性设计：

- **事务化快照写入**：`pg_sync.save_state_snapshot` 拆分调用 `_save_sources_and_versions`、`_save_batches`、`_save_in_flight`、`_save_nodes`、`_save_schedules`、`_save_agent_invocations`。
- **配置脱敏**：`/api/db/status` 仅返回 `password_set: bool`，绝不回传明文密码；更新配置时留空密码会保留原有密码。
- **错误显式可见**：PostgreSQL 读写或初始化失败时统一经 `record_error()` 记录并通过 `WARNING` 日志与 `/api/db/status` 的 `last_error` 字段暴露。

## 4. 数据源版本切换与并发调度

- **版本切换/回退**：切换 `active_version` 仅影响后续新启动批次；已登记在 `in_flight` 的在途批次继续按 `pinned_version` 完成。
- **并发防重入 Cron 调度器（`cron.py`）**：
  - 使用线程池并发执行到期任务，慢任务不会阻塞其他任务。
  - `_trigger_schedule` 在实际启动前先推进 `next_run_at`，并对仍在运行中的 `schedule_id` 去重，避免重复触发。
  - `stop()` 调用 `shutdown(wait=False)`，确保服务退出不被长任务卡死。
- **Sing-Box 节点管理（`singbox.py`）**：支持代理 URI 解析导入、直连/代理/链式（relay → exit）节点编排以及探测故障转移排序（优先非同机房与亚太地区出口）。
