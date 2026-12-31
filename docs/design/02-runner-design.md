# 自包含运行器模块设计（`src/plain_data_layer/runner/`）

## 1. 核心约束：顶层 100% 纯标准库

`runner/` 是随导出流程包一起下发的执行引擎，必须满足：

- **顶层零第三方依赖**：所有 `src/plain_data_layer/runner/*.py` 文件顶层只能导入 Python 标准库。
- **CDP 惰性加载**：`playwright` 等重依赖仅在 `cdp_runtime.py` / `cdp_js_trace.py` 的具体函数内部按需导入，未声明浏览器能力的 HTTP 流程包在纯标准库环境下即可直接运行。
- **零平台耦合**：严禁反向导入 `plain_data_layer.platform` 或 `plain_data_layer.agents`。

## 2. 模块清单与职责

| 模块 | 职责说明 |
| --- | --- |
| `engine.py` | 统一执行入口 `run()` 与离线重放入口 `replay()`，负责批次目录创建、阶段串联与 `run.json` 汇总落盘 |
| `cli.py` | 独立 CLI 入口（`flow run` / `flow replay`），返回与质量报告一致的进程退出码（`0/2/3`） |
| `collect.py` + `collect_http.py` | 任务账本（`TaskLedger`）、调度与并发控制、单任务请求、重试退避与分页主循环；`collect_http.py` 封装纯标准库 HTTP/代理/JSONP/CSRF 请求工具 |
| `pagination_scheduler.py` | 游标、页码、偏移、窗口等分页模式决策与预览（`preview_source_pagination`） |
| `clean.py` | 原始响应解析、字段映射转换、去重合并、原始引用（`raw_refs` / `field_sources`）记录与四类异常分类 |
| `inspect.py` | 独立体检：任务完整性、raw vs clean 对齐、覆盖率与预期集核对、历史基线对比与 `0/2/3` 门禁判定 |
| `packager.py` | 打包流程包与 `.zip`，复制全部 `runner/*.py` 运行时模块（除 `packager.py` 自身）、生成 `bin/flow`（含 `bin/flow.cmd`）与 `manifest.json`（全文件 SHA-256） |
| `cdp_runtime.py` | CDP 浏览器探测门面（`__all__` 导出），协调页码/详情探测与站点结构发现 |
| `cdp_downgrade.py` | 将浏览器抓包接口降级验证为纯 HTTP/L0–L1 请求（校验第 2 页与详情接口，避免假分页） |
| `cdp_mapping.py` | 响应字段启发式识别与列表/详情路径映射推导 |
| `cdp_js_trace.py` | CDP JS 解密与加密参数追踪 |
| `crypto_decrypt.py` | 常见响应体解密辅助（如 AES-CBC 等） |
| `diagnostics.py` | 响应异常与反爬特征诊断 |
| `utils.py` | 原子写盘（临时文件 + `os.replace`）、`read_json` / `write_json` / `read_jsonl` / `write_jsonl`、`sha256_file`、`new_run_id` |

## 3. 执行流水线与批次产物

```mermaid
flowchart LR
    Cfg["加载 manifest / target / site.json / dispatch.json"] --> Dir["创建独立 run_id 目录 (不覆盖)"]
    Dir --> Mode{"模式"}
    Mode -- "run" --> Col["run_collection()\n写 tasks / attempts / raw / records"]
    Mode -- "replay" --> Copy["复制历史 raw / tasks / attempts / records\n(0 站点请求)"]
    Col --> Cln["run_clean()\n写 clean.jsonl"]
    Copy --> Cln
    Cln --> Ins["run_inspect()\n写 quality.json / changes.jsonl"]
    Ins --> Out["write_json(run.json)\n返回 exit_code (0 / 2 / 3)"]
```

标准批次目录结构（每次运行独立 `run_id`）：

- `run.json`：批次元数据、版本校验和、调度参数、耗时、请求数、`model_calls: 0`、退出码与门禁结论。
- `tasks.jsonl`：任务账本（状态、父任务 `parents`、类型、尝试次数）。
- `attempts.jsonl`：每次网络尝试的时间、状态码、耗时、错误分类与响应引用。
- `raw/`：原始响应体快照（支撑离线重放与人工溯源）。
- `records.jsonl`：采集阶段提取的原始记录列表。
- `clean.jsonl`：清洗后的标准记录（附 `raw_refs` 与 `field_sources`）。
- `quality.json`：覆盖率、字段完整度、缺失分类、基线对比与 `gate_decision`。
- `changes.jsonl`：与基线批次相比的新增、变更、缺失记录集。

## 4. 关键运行机制

### 4.1 采集阶段拆分（`collect.py`）

入口 `run_collection` 已拆分为阶段化辅助函数（入口 < 100 行）：

1. `_resolve_dispatch_and_nodes`：解析并发度、超时重试与本地节点回退配置。
2. `_run_mokahr_cdp_collection`：特定 CDP 站点采集通道（如需要）。
3. `_prepare_session_security`：初始化会话 Cookie / CSRF Token。
4. `_build_request_for_task` / `_execute_single_task`：构建请求、执行重试与留证。
5. 分页循环：`_run_offset_auto_pagination`、`_run_known_total_pages`、`_run_unknown_total_pages`、`_run_page_or_cursor_pagination`。
6. `_run_detail_tasks`：按幂等任务账本并发/串行执行详情任务。

护栏机制：

- **幂等展开与多父发现**：同一详情 ID 在多页列表中重复出现时，仅创建 1 条详情任务，同时合并 `parents` 引用列表（例如 `["L1", "L2"]`）。
- **重复游标与重复首屏拦截**：游标分页遇到重复 `next` 游标立即有界停止并返回退出码 `3`；探测与降级验证阶段检测 `page=2` 返回与首页相同数据时拒绝标为 `ready_for_build=true`。

### 4.2 清洗四类异常与独立体检（`clean.py` / `inspect.py`）

`clean.py` 将空缺或失败字段严格归入四类原因，避免将“原站为空”误判为“清洗 Bug”：

- `source_empty`：原始响应中该路径存在但值为空。
- `detail_missing`：详情任务未成功拉取或未执行。
- `path_unmatched`：配置的 JSON/HTML 提取路径在原始数据中未命中。
- `transform_failed`：原始值存在但格式转换/清洗函数报错。

`inspect.py` 退出码判定：

| 退出码 | 判定语义 | 典型场景 |
| --- | --- | --- |
| `0` | `pass`（通过或阈值内通过） | 所有必验项满足、覆盖率达标、无执行异常 |
| `2` | `quality_failed`（采到终点但不达标） | 映射错误导致 `clean_missing`、字段完整率低于阈值、缺失/顶替记录 |
| `3` | `execution_failed`（执行失败或未达终点） | 第 2 页格式异常、重复游标、超时耗尽、缺运行能力 |

### 4.3 L0–L3 探测与 CDP 降级（`cdp_runtime.py` / `cdp_downgrade.py`）

- **L0（纯 HTTP）**：直接请求静态 HTML/嵌入 JSON 或公开 REST API（优先目标）。
- **L1（会话/CSRF/轻量解密）**：维护 Cookie/CSRF 头或纯标准库解密响应体。
- **L2（无头 CDP）**：仅在需要执行 JS 渲染或动态拦截 XHR 时启动。
- **L3（有头浏览器/人工接管）**：仅对强风控或强校验节点启用，或明确报告能力限制；支持仅将详情页升至 L3 而列表保持 L0/L1。
