# plain-data-layer

基于设计稿 `Agent协作采集_B阶段设计_v0.5.md` 实现的 **多 Agent 协作采集流程生成平台与自包含运行器**（当前版本 `0.5.0`，要求 **Python >= 3.11**）。

将目标站点的探测、流程构建、分页调度、执行、清洗与独立体检封装为可导出、可离线重放、零外部运行时依赖的流程包，并通过平台服务与 Web 控制台统一管理多版本发布、PostgreSQL 持久化、定时调度、节点代理与人工修正闭环。

## 核心特性

- **自包含双端运行器（`runner/`）**：平台调度与独立 CLI `./bin/flow` 共享 `run()` / `replay()` 入口；导出包顶层保持 **100% 纯 Python 标准库**（CDP 按需惰性加载），支持 L0–L3 探测与降级、游标/页码分页、四类清洗异常与独立体检。
- **多 Agent 协作与沙箱治理（`agents/`）**：内置 10 个角色（`controller` + 6 核心专职 + 3 可选角色）及自定义 Agent/编排，落实路径读写沙箱、提示词版本固化、判断与派单解耦及模板回归门禁。
- **平台服务与运维能力（`platform/`）**：支持数据源多版本无感切换与回退（在途批次隔离）、PostgreSQL 主存储 + 本地 JSON 自动降级、并发防重入 Cron 调度器、Sing-Box 代理与链式出口管理、SSE 实时会话流及全站纯头部鉴权（禁用 `?token=`）。
- **B 阶段交付边界**：日常运行退出码 `2` / `3` 仅阻断放行并保留证据，绝不自动唤起 Agent；仅由人工发起修正并关联历史批次。

> 详细业务流程、退出码矩阵、鉴权方式与 API 列表请分别查阅 [系统设计文档](docs/design/README.md)、[使用说明](docs/使用说明.md) 与 [事件树](docs/事件树.md)。

## 项目目录结构

```text
plain-data-layer/
├── src/plain_data_layer/
│   ├── runner/                    # 自包含运行器（顶层 100% 纯标准库）
│   │   ├── engine.py / cli.py     # run / replay 统一入口与 CLI
│   │   ├── collect.py             # 采集编排与分页执行（+ collect_http.py）
│   │   ├── clean.py / inspect.py  # 清洗转换、四类异常与独立体检
│   │   ├── packager.py            # 流程包导出与 manifest SHA-256 校验
│   │   ├── pagination_scheduler.py# 分页调度与决策预览
│   │   ├── cdp_runtime.py         # CDP 探测门面（+ cdp_downgrade / cdp_mapping / cdp_js_trace）
│   │   ├── crypto_decrypt.py      # 常见响应体解密辅助
│   │   └── diagnostics.py / utils.py # 响应诊断与原子读写等工具
│   ├── agents/                    # 多 Agent 协作内核与沙箱
│   │   ├── runtime.py             # 编排门面（+ runtime_probe / runtime_intake / runtime_repair / runtime_orchestration）
│   │   ├── tool_loop.py           # 工具调用循环（+ tool_schemas.py）
│   │   ├── sandbox.py / workbench.py # 权限沙箱与会话工单工作台
│   │   ├── prompts.py / templates.py # 提示词治理与模板库回归门禁
│   │   ├── custom_agents.py / orchestrations.py # 自定义角色与编排注册表
│   │   └── blueprint.py / target.py / config.py / llm_client.py / cdp_helper.py / local_scheduler.py
│   ├── platform/                  # 平台服务、持久化与 Web 控制台
│   │   ├── server.py              # ThreadingHTTPServer、纯头部鉴权与静态资源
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
├── tests/                         # 单元、集成、回归、验收套件与 fixtures/
└── docs/                          # 设计、配置、使用、事件树与数据库结构文档
```

## 快速开始

```bash
# 1. 安装运行依赖（开发环境推荐：pip install -r requirements-dev.txt && pip install -e .）
pip install -r requirements.txt

# 2. 运行 A01–A20 全量本地验收测试（含模拟 HTTP 测试站与独立 CLI 实测）
python scripts/run_acceptance.py

# 3. 启动平台控制台与内置模拟站（默认仅监听本机 http://127.0.0.1:8765/）
python scripts/start_server.py --host 127.0.0.1 --port 8765 --with-mock
```

- 启动参数、独立 CLI（`./bin/flow`）、鉴权（`--auth-token` / `PDL_API_TOKEN`）与 REST API 速查见 [docs/使用说明.md](docs/使用说明.md)。
- PostgreSQL 部署（`docker compose up -d`）、环境变量、LLM 渠道（`config/agents/llm.yaml`）与业务域/节点配置见 [docs/配置说明.md](docs/配置说明.md)。
- PostgreSQL 11 张表结构、索引与 ER 图见 [docs/数据库结构.md](docs/数据库结构.md)。

## 测试与开发检查

```bash
# 标准库 unittest（Windows PowerShell: $env:PYTHONPATH="src"; ...）
PYTHONPATH=src python -m unittest discover -s tests -p "test_*.py" -v

# pytest 与 ruff（当前基线：92 passed / ruff 0 errors / 验收 21/21）
pytest -q
ruff check
python scripts/run_acceptance.py
```

## 文档导航

| 文档 | 说明 |
| --- | --- |
| [使用说明](docs/使用说明.md) | 安装、启动参数、纯头部鉴权、独立 CLI、控制台操作、运维脚本与 REST API 速查 |
| [配置说明](docs/配置说明.md) | 全部配置文件、环境变量、DSN 优先级、LLM 渠道、域定义与节点配置 |
| [事件树](docs/事件树.md) | 协作会话事件树、状态机、SSE 实时流契约与运行器批次证据谱系 |
| [数据库结构](docs/数据库结构.md) | PostgreSQL 双存储架构、ER 图、全部 11 张表字段/索引字典与读写路径 |
| [系统设计文档](docs/design/README.md) | 分模块设计（`runner` / `agents` / `platform` / 测试门禁）与 5 条核心业务流程 |
| [架构与模块说明](docs/development/01-architecture.md) | B 阶段架构边界与退出码约定 |
| [模型渠道配置与云端部署说明](docs/development/02-llm-and-deployment.md) | LLM 渠道与云端部署参考 |
| [验收矩阵说明](docs/development/03-acceptance-matrix.md) | A01–A20 验收用例与联调实测记录 |
| [运行产物目录与排障指南](docs/development/03-runtime-artifacts-and-troubleshooting.md) | 运行产物清理与常见排障 |
