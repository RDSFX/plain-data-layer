# 测试体系、模拟测试站与质量门禁

## 1. 本地模拟测试站（`src/plain_data_layer/testkit/`）

为保证 A01–A20 验收与全部单元测试可离线、确定性、可重复运行，仓库内置了本地 HTTP 模拟站与测试夹具：

- **`tests/fixtures/jobs/`**：招聘列表/详情样本（`L1.html`、`L2.json`、`D01.json`–`D03.json`、`target.json`、`expected.jsonl`、`assertions.json`、`dispatch_trials.json`、`variants.json`）。
- **`tests/fixtures/news/`**：快讯窗口样本（`responses.json`、`target.json`、`assertions.json`）。
- **`FixtureMockServer`（`testkit/mock_server.py`）**：线程安全的本地 HTTP 测试服务器，支持一键复位与故障变体注入（重复游标、超时重试、缺字段、第 2 页格式异常、重复首屏、窗口滑出等）。
- **`sample_packages.py`**：动态构建可独立运行的 `demo_jobs` 与 `demo_news` 样本流程包。

## 2. 验收测试矩阵（A01–A20）

验收测试用例位于 `tests/test_acceptance_a01_a20.py`，可通过 `python scripts/run_acceptance.py` 一键执行并输出 `data/acceptance_report.json`，核心覆盖维度：

| 阶段 | 用例范围 | 验证重点 |
| --- | --- | --- |
| B1（双端一致） | A01、A02 | 平台与独立 CLI `./bin/flow` 零模型/零主控运行，结果一致且批次互不覆盖 |
| B2（协作与治理） | A03、A04、A11、A12、A13、A16 | 目标等价性、配置缺项定位、沙箱权限拦截、判断与派单分离、证据分诊、模板复用与回归隔离、提示词版本固化 |
| B3（采集与调度） | A05、A06、A14、A15、A17 | 页码并发/游标串行/重复游标停止、超时重试、L0 降级与详情 L3 升级、重复首屏护栏、幂等展开与多父引用 |
| B4（清洗与体检） | A07、A08、A18、A19、A20 | 错映射与 `clean_missing`、快讯滑出不误判删除、raw vs clean 对齐、离线重放 0 站点请求恢复 |
| B5（交付边界） | A09、A10 | 告警期间 0 次自动 Agent 唤起、人工修正流程、版本切换与回退不影响在途批次 |
| 平台集成 | API/UI Smoke | Web 控制台、接入、单跑、聚合接口全链路可用 |

## 3. 结构与代码质量门禁

除业务测试外，`tests/test_maintenance_fixes.py` 与静态检查共同守护维护基线：

1. **回归修复门禁**：
   - `test_b1_trigger_schedule_advances_next_run_and_records_error`：定时任务先推进 `next_run_at` 并显式记录失败。
   - `test_b3_cron_scheduler_runs_concurrently_and_deduplicates`：Cron 并发且运行中去重。
   - `test_n4_cron_stop_does_not_block_on_running_worker`：`stop()` 非阻塞关闭。
   - `test_b4_atomic_write_json_and_jsonl_preserve_previous_content`：原子写盘保护旧内容且不留 `.tmp`。
   - `test_b5_store_logs_warning_and_exposes_pg_last_error`：PG 异常显式告警与暴露 `last_error`。
   - `test_b2_b9_and_dead_get_routes`：默认 `127.0.0.1`、纯头部鉴权（拒绝 `?token=`）、静态资源防穿越、前端 `fetch` SSE/下载校验。
2. **模块导出与烟囱测试（`test_m3_split_modules_import_and_exports_clean`）**：
   - 自动导入所有 `agents/`、`runner/`、`platform/` 拆分模块，验证无循环依赖且 5 个门面（`runtime`、`cdp_runtime`、`pg_store`、`service`、`routes`）的 `__all__` 符号完整。
3. **入口函数 AST 行数预算门禁（`test_decomposed_functions_under_line_budget`）**：
   - 锁定 9 个关键入口函数均 `<= 220` 行（当前均在 17–95 行之间）：`run_collection`、`run_inspect`、`verify_http_api_downgrade`、`probe_site_via_cdp`、`run_real_site_probe`、`_continue_from_verified_plan`、`run_repair_triage`、`run_orchestration`、`save_state_snapshot`。
4. **运行器纯标准库门禁**：`src/plain_data_layer/runner/*.py` 顶层非标准库导入必须为 `0`。
5. **Lint 与测试基线**：`ruff check` 0 错误、`pytest -q` **92/92 通过**、`python scripts/run_acceptance.py` **21/21 通过**。
