# plain-data-layer 系统设计文档（v0.5.0）

本目录基于当前仓库 `v0.5.0` 的实际代码结构与运行机制编写，按模块拆分并完整覆盖端到端业务流程。

## 1. 系统定位与架构原则

`plain-data-layer` 是一个**多 Agent 协作采集流程生成平台与自包含运行器**：将目标站点的探测、流程构建、分页调度、执行、清洗与独立体检封装为可导出、可离线重放、零外部运行时依赖的流程包，并通过平台服务与 Web 控制台统一管理多版本发布、PostgreSQL 持久化、定时调度、节点代理与人工修正闭环。

核心设计原则：

1. **双端执行一致**：平台调度与独立命令行 `./bin/flow` 共享唯一执行入口 `run()` 与离线重放入口 `replay()`，运行期模型调用恒为 `0`。
2. **运行器顶层零第三方依赖**：`src/plain_data_layer/runner/*.py` 顶层仅导入 Python 标准库；CDP 浏览器探测仅在对应函数内按需惰性引入 `playwright`。
3. **权限沙箱与职责隔离**：主控（`controller`）与专职角色严格遵守路径读写白名单；提示词仅设计者（`designer`）可修改并按工单固化版本；判断日志（`{"decision", "basis"}`）与显式派单解耦。
4. **B 阶段人工修正闭环**：日常运行退出码 `2` / `3` 仅阻断放行并保留证据，绝不自动唤起 Agent；仅由人工关联历史批次发起修正。
5. **安全默认与显式降级**：服务默认监听 `127.0.0.1`；开启鉴权后全站仅接受请求头令牌（禁用 `?token=`）；PostgreSQL 不可用时自动降级到本地 JSON 并显式暴露 `last_error`。

## 2. 全局分层架构

```mermaid
flowchart TB
    subgraph Entry["接入层"]
        UI["Web 控制台 (platform/web/)"]
        CLI["独立 CLI (bin/flow 或 runner.cli)"]
        Cron["Cron 调度器 (platform/cron.py)"]
    end

    subgraph Platform["平台服务层 (src/plain_data_layer/platform/)"]
        Server["HTTP 服务与纯头部鉴权 (server.py)"]
        Routes["声明式路由表 (routes*.py)"]
        Service["平台业务门面 (service*.py)"]
        Store["双存储协调器 (store.py / pg_*.py)"]
        Singbox["代理与链式出口 (singbox.py)"]
    end

    subgraph Agents["多 Agent 协作内核 (src/plain_data_layer/agents/)"]
        Orch["编排门面 (runtime*.py)"]
        Loop["ReAct 工具循环 (tool_loop.py / tool_schemas.py)"]
        Gov["治理层 (sandbox / workbench / prompts / templates)"]
        Custom["自定义角色与编排 (custom_agents / orchestrations)"]
    end

    subgraph Runner["自包含运行器 (src/plain_data_layer/runner/)"]
        Engine["run / replay 入口 (engine.py)"]
        Collect["采集与分页 (collect*.py / pagination_scheduler.py)"]
        CDP["CDP 探测与降级 (cdp_*.py / crypto_decrypt.py)"]
        CleanInspect["清洗与体检 (clean.py / inspect.py)"]
        Packager["打包与校验 (packager.py)"]
    end

    subgraph Infra["存储与外部设施"]
        PG["PostgreSQL 主库"]
        Disk["本地 data/ (JSON / runs / sessions)"]
        Target["目标站点 / 本地模拟站 (testkit/)"]
    end

    UI --> Server
    Server --> Routes
    Routes --> Service
    Routes --> Orch
    Cron --> Service
    Service --> Store
    Service --> Singbox
    Service --> Engine
    CLI --> Engine

    Orch --> Loop
    Orch --> Gov
    Orch --> Custom
    Orch --> CDP
    Orch --> Engine

    Engine --> Collect
    Engine --> CleanInspect
    Packager --> CLI
    Collect --> Target
    CDP --> Target
    Store --> PG
    Store --> Disk
```

## 3. 文档导航

| 文档 | 内容概要 |
| --- | --- |
| [01-business-workflows.md](01-business-workflows.md) | 5 条核心端到端业务流程：新源接入、日常采集/重放、A/B/C/D 质检修复、离线扩字段与模板沉淀、交互式会话与浏览器接管 |
| [02-runner-design.md](02-runner-design.md) | `runner/` 自包含运行器、顶层纯标准库红线、任务账本、分页护栏、四类清洗异常、体检退出码、CDP 降级与打包规范 |
| [03-agents-design.md](03-agents-design.md) | `agents/` 角色体系、7 大内置编排、沙箱边界矩阵、提示词固化、判断与派单分离、模板回归门禁与 ReAct 工具循环 |
| [04-platform-and-storage-design.md](04-platform-and-storage-design.md) | `platform/` HTTP 服务与纯头部鉴权、路由/服务/PG 模块拆分、10 张 PG 业务表、原子写盘、Cron 防重入与 Sing-Box 代理管理 |
| [05-testing-and-quality-gates.md](05-testing-and-quality-gates.md) | `testkit/` 模拟测试站、`tests/fixtures/`、A01–A20 验收矩阵映射、模块烟囱测试、AST 行数门禁与 Lint 基线 |

## 4. 代码目录与设计模块映射

| 代码路径 | 对应设计模块 | 核心入口 / 门面 |
| --- | --- | --- |
| `src/plain_data_layer/runner/` | 运行器与流程包 | `engine.py`（`run` / `replay`）、`cli.py`、`cdp_runtime.py`、`packager.py` |
| `src/plain_data_layer/agents/` | 多 Agent 协作与治理 | `runtime.py`（`CollaborativeOrchestrator`）、`workbench.py`、`sandbox.py` |
| `src/plain_data_layer/platform/` | 平台服务与持久化 | `server.py`、`routes.py`、`service.py`、`store.py`、`pg_store.py` |
| `src/plain_data_layer/testkit/` | 本地模拟站与样本包 | `mock_server.py`（`FixtureMockServer`）、`sample_packages.py` |
| `agents/{role}/system_prompt.md` | 运行时权威提示词 | 由 `PromptManager` 管理版本与 `designer` 独占编辑权限 |
| `config/` | 配置与域定义 | `domains/*.json`、`agents/llm.example.yaml`、`database.example.yaml` |
