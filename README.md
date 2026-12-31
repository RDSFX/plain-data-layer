# plain-data-layer

基于设计稿 `Agent协作采集_B阶段设计_v0.5.md` 实现的 **多 Agent 协作采集流程生成平台与自包含运行器**（当前版本 `0.5.0`，要求 **Python >= 3.11**）。

将目标站点的探测、流程构建、分页调度、执行、清洗与独立体检封装为可导出、可离线重放、零外部运行时依赖的流程包，并通过平台服务与 Web 控制台统一管理多版本发布、PostgreSQL 持久化、定时调度、节点代理与人工修正闭环。

## 核心特性

- **自包含双端运行器（`runner/`）**
  - 平台调度与独立命令行 `./bin/flow` 共享统一入口 `run(package, config, output)` 与离线重放入口 `replay(package, input_dir, output)`。
  - `packager.py` 将采集代码、清洗规则、体检断言、依赖声明与精简运行时打包并生成 `manifest.json`（全文件 SHA-256 校验）。
  - `src/plain_data_layer/runner/*.py` 顶层保持 **100% 纯 Python 标准库**（CDP 浏览器探测仅在对应函数内按需惰性引入 `playwright`）；导出后的流程包关闭模型与主控后可零依赖独立运行。
  - 支持 L0–L3 探测与 CDP HTTP 降级/JS 解密追踪、游标串行链（含重复游标有界停止）、独立页码并发、幂等展开与多处发现关系、超时重试恢复、四类字段缺失分类（`source_empty` / `detail_missing` / `path_unmatched` / `transform_failed`）、快照/窗口覆盖率与历史基线体检。
- **多 Agent 协作内核与沙箱治理（`agents/`）**
  - 内置 `controller` 与 `probe` / `build` / `schedule` / `execute` / `clean` / `inspect` 六个专职角色，并支持自定义 Agent 与工作流编排（`custom_agents.py`、`orchestrations.py`）。
  - 落实路径读写沙箱、设计者独占提示词编辑与在途版本固化、判断（`decision` / `basis`）与显式派单解耦，以及带回归门禁的基础/组合模板库。
- **平台服务与运维能力（`platform/`）**
  - 支持数据源多版本管理、生效版本无感切换与回退（在途批次固定启动版本，不受切换影响）以及单条记录原始溯源与大类聚合。
  - **双存储架构**：PostgreSQL 主存储 + 本地 JSON 自动降级，连接异常通过 `last_error` 与警告日志显式暴露。
  - 并发防重入的北京时间 Cron 调度器（`cron.py`）、Sing-Box 节点与链式出口管理（`singbox.py`）、SSE 实时会话流、Web 控制台与全站头部鉴权。
- **B 阶段交付边界**
  - 日常运行告警（退出码 `2` / `3`）仅阻断放行并保留完整证据，绝不自动唤起 Agent；仅由人工发起修正并关联历史批次生成候选修订版。

## 退出码与批次产物规范

| 退出码 | 语义 | 平台处置 |
| --- | --- | --- |
| `0` | 通过或阈值内通过 | 正式运行更新当前可用（active）批次并参与大类聚合；试跑/重放仅留报告 |
| `2` | 采到终点但数据不达标或必验项缺证据 | 保留完整证据与差异，不替换当前可用批次 |
| `3` | 执行失败、配置缺能力或未达终点 | 保留已完成任务与异常响应，不产生正式变更集，不替换当前可用批次 |

每次运行或重放均生成独立 `run_id` 目录，包含：`run.json`、`tasks.jsonl`、`attempts.jsonl`、`raw/`、`records.jsonl`、`clean.jsonl`、`quality.json`、`changes.jsonl`。

## 项目目录结构

```text
plain-data-layer/
├── src/plain_data_layer/
│   ├── runner/                    # 自包含运行器（顶层 100% 纯标准库）
│   │   ├── engine.py / cli.py     # run / replay 统一入口与 CLI
│   │   ├── collect.py             # 采集编排与分页执行（+ collect_http.py）
│   │   ├── clean.py / inspect.py  # 清洗转换、四类异常与独立体检
│   │   ├── packager.py            # 流程包导出与 manifest SHA-256 校验
│   │   ├── pagination_scheduler.py# 游标/页码/窗口分页调度与决策预览
│   │   ├── cdp_runtime.py         # CDP 探测门面（+ cdp_downgrade / cdp_mapping / cdp_js_trace）
│   │   ├── crypto_decrypt.py      # 常见响应体解密辅助
│   │   └── diagnostics.py / utils.py # 响应诊断与原子读写等工具
│   ├── agents/                    # 多 Agent 协作内核与沙箱
│   │   ├── runtime.py             # 编排门面（+ runtime_probe / runtime_intake / runtime_repair / runtime_orchestration）
│   │   ├── tool_loop.py           # 工具调用循环（+ tool_schemas.py）
│   │   ├── sandbox.py / workbench.py # 路径/动作沙箱与会话工单工作台
│   │   ├── prompts.py / templates.py # 提示词版本治理与模板库回归门禁
│   │   ├── custom_agents.py / orchestrations.py # 自定义角色与编排注册表
│   │   ├── blueprint.py / target.py / config.py / llm_client.py
│   │   └── cdp_helper.py / local_scheduler.py
│   ├── platform/                  # 平台服务、持久化与 Web 控制台
│   │   ├── server.py              # ThreadingHTTPServer 与鉴权/静态资源
│   │   ├── routes.py              # 声明式路由表（+ routes_common / routes_platform / routes_agents / routes_sessions）
│   │   ├── service.py             # 服务门面（+ service_execution / service_queries / service_ops）
│   │   ├── store.py               # JSON 存储与 PG 同步/降级协调
│   │   ├── pg_store.py            # PG 连接门面（+ pg_schema / pg_sync / pg_queries）
│   │   ├── cron.py / singbox.py   # Cron 调度器与 Sing-Box 代理节点管理
│   │   └── web/                   # 控制台前端资源（index.html / app.js / ui.js / style.css / tokens.css）
│   └── testkit/                   # mock_server.py / sample_packages.py 本地模拟站与样本包
├── scripts/                       # 运维、验收与联调脚本
├── config/                        # 示例配置、域定义（domains/*.json）与节点配置
├── agents/                        # 运行时唯一权威系统提示词（agents/{role}/system_prompt.md）
├── tests/                         # 单元、集成、回归与 A01–A20 验收测试套件
└── docs/                          # 设计归档与开发/部署文档
```

## 快速开始

```bash
# 1. 安装运行依赖（或安装含 pytest / ruff 的开发依赖与可编辑包）
pip install -r requirements.txt
# 开发环境推荐：
# pip install -r requirements-dev.txt && pip install -e .

# 2. 运行 A01–A20 全量本地验收测试（含模拟 HTTP 测试站与独立 CLI 实测）
python scripts/run_acceptance.py

# 3. 启动平台控制台与内置模拟站（默认仅监听本机 http://127.0.0.1:8765/）
python scripts/start_server.py --host 127.0.0.1 --port 8765 --with-mock
```

### 常用启动参数

`scripts/start_server.py` 支持：

- `--host`（默认 `127.0.0.1`）、`--port`（默认 `8765`）
- `--auth-token`（默认读取环境变量 `PDL_API_TOKEN`）
- `--with-mock`：同时启动内置模拟站并在无数据源时初始化示例包
- `--pg-dsn`：显式覆盖 PostgreSQL DSN
- `--no-pg`：禁用 PostgreSQL，仅使用本地 JSON 降级存储

### 独立运行器 CLI

```bash
# 在仓库中直接调用
python -m plain_data_layer.runner.cli run --package <pkg_dir> --config <cfg.json> --output <out_dir>
python -m plain_data_layer.runner.cli replay --package <pkg_dir> --input <raw_batch_dir> --output <out_dir>

# 或使用导出流程包内自带的入口脚本（零平台/模型依赖）
./bin/flow run --package . --config <cfg.json> --output <out_dir>
./bin/flow replay --package . --input <raw_batch_dir> --output <out_dir>
```

## 安全与鉴权

- 服务默认仅绑定回环地址 `127.0.0.1`。绑定到非回环地址且未设置 `--auth-token` / `PDL_API_TOKEN` 时，启动日志会输出 `[SECURITY WARNING]`。
- 开启鉴权后，除 `/`、`/index.html`、`/api/health` 与 `/assets/*` 外，所有受保护接口（**包括 SSE 事件流与流程包导出**）均**仅接受请求头鉴权**：
  - `Authorization: Bearer <token>`
  - `X-API-Token: <token>`
- 系统已彻底禁用 `?token=` 查询参数鉴权，避免令牌进入 URL、浏览器历史或访问日志。
- Web 控制台前端通过带请求头的 `fetch` 处理下载（`df.download`）与 SSE 流（`df.openEventStream`），遇到 `401` 会弹出令牌输入对话框并自动重试。

## 存储与配置

### PostgreSQL 与 JSON 降级

```bash
# 使用 Docker Compose 启动本地 PostgreSQL（默认仅绑定 127.0.0.1:5432）
# 可通过环境变量 PDL_PG_PORT / PDL_PG_PASSWORD 覆盖端口与密码
docker compose up -d

# 初始化表结构并将本地 data/（state.json、runs、sessions）迁移至 PostgreSQL
python scripts/migrate_to_pg.py
```

DSN 解析优先级：`--pg-dsn` > 环境变量 `PDL_PG_DSN` > `config/database.yaml`（参考 `config/database.example.yaml`）。连接不可用时自动降级至本地 JSON，并在 `/api/db/status` 中返回 `backend: "json_fallback"` 与 `last_error`。

### LLM、域定义与提示词配置

- **模型渠道**：复制 `config/agents/llm.example.yaml` 为 `config/agents/llm.yaml`，或在控制台 **Agent 配置与模板库** 页面配置 7 个角色的 `base_url`、`api_key`、`model`（及可选 `reasoning_effort`）。
- **域定义**：`config/domains/` 下提供 `general.json`、`market.json`、`news.json`、`recruitment.json`。
- **提示词权威位置**：根目录 `agents/{role}/system_prompt.md` 为运行时唯一权威来源；详细设计见 `docs/design/`。

> 提示：`config/agents/llm.yaml`、`config/database.yaml`、`docs/env.json` 与 `data/` 均为本地私有配置/运行态文件，切勿提交到版本库。

## 脚本与核心 API 概览

### 常用脚本（`scripts/`）

| 脚本 | 用途 |
| --- | --- |
| `scripts/start_server.py` | 启动平台 HTTP API、Web 控制台、Cron 调度器与 Sing-Box 管理 |
| `scripts/run_acceptance.py` | 运行 A01–A20 验收套件并输出 `data/acceptance_report.json` |
| `scripts/migrate_to_pg.py` | 初始化 PostgreSQL Schema 并迁移本地 `data/` 状态与历史批次 |
| `scripts/live_agents_check.py` | 真实 LLM 渠道与外部站点联调检查脚本 |

### REST API 分组（定义于 `src/plain_data_layer/platform/routes.py`）

- **健康与数据库**：`GET /api/health`、`GET /api/db/status`、`POST /api/db/test`、`POST /api/db/config`、`POST /api/db/sync`
- **数据源、批次与聚合**：`GET /api/state`、`GET /api/batches`、`GET /api/batches/{run_id}`、`GET /api/batches/{run_id}/records`、`GET /api/batches/{run_id}/provenance`、`GET /api/aggregate/{domain}`、`GET /api/sources/{source_id}/pagination-preview`、`GET /api/sources/{source_id}/export`、`POST /api/sources/{source_id}/{run|switch|replay|pagination-config}`
- **节点与定时调度**：`GET /api/nodes`、`POST /api/nodes/{|import|chain|delete|reload}`、`GET /api/schedules`、`POST /api/schedules`、`POST /api/schedules/{sch_id}/toggle`、`DELETE /api/schedules/{sch_id}`
- **Agent、编排与会话**：`GET|POST /api/agent/{config|prompts}`、`GET|POST|DELETE /api/agent/orchestrations`、`GET|POST|DELETE /api/agent/custom`、`GET /api/agent/templates`、`POST /api/agent/{target/normalize|intake|revisions|repair|curate-template|decisions|dispatch}`、`GET|POST|DELETE /api/agent/sessions`、`GET /api/agent/sessions/{sid}/stream`（SSE）

## 测试与开发检查

```bash
# 仅使用标准库运行全量单元测试
# PowerShell:
$env:PYTHONPATH="src"; python -m unittest discover -s tests -p "test_*.py" -v
# Bash:
PYTHONPATH=src python -m unittest discover -s tests -p "test_*.py" -v

# 使用 pytest 与 ruff（当前基线：92 tests passed / ruff 0 errors）
pytest -q
ruff check

# 运行 A01–A20 验收套件（当前基线：21/21 passed）
python scripts/run_acceptance.py
```

- **Windows 终端编码**：仓库源码、JSON 与 Markdown 文档统一使用 UTF-8（LF）。如在默认 GBK 终端查看中文输出出现乱码，请先执行 `chcp 65001` 并设置 `$env:PYTHONUTF8=1`。

## 文档索引

- [系统设计文档（分模块与业务流程）](docs/design/README.md)
- [架构与模块说明](docs/development/01-architecture.md)
- [模型渠道配置与云端部署说明](docs/development/02-llm-and-deployment.md)
- [验收矩阵说明](docs/development/03-acceptance-matrix.md)
- [运行产物目录与排障指南](docs/development/03-runtime-artifacts-and-troubleshooting.md)
