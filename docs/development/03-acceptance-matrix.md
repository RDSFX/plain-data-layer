# B 阶段验收矩阵（A01–A20）

本地模拟站全量自动化实测已通过（证据：`data/acceptance_report.json`，运行命令：`python scripts/run_acceptance.py`）。

| 阶段 | 用例 | 测试方法（`tests/test_acceptance_a01_a20.py`） | 本地实测状态 |
| --- | --- | --- | --- |
| B1 | A01 | `test_A01_dual_entry_without_model_or_controller` | 通过（平台 + 独立 CLI，模型调用 0 次，3 职位/5 任务/6 尝试/1 超时恢复） |
| B1 | A02 | `test_A02_repeatable_non_overwriting_dual_entry` | 通过（两端各跑 2 次，4 个独立批次目录，业务结果一致、互不覆盖） |
| B2 | A03 | `test_A03_target_equivalence_and_llm_config_validation` | 通过（自然语言与结构化目标生成等价 `target.json`；配置缺项指明角色与字段，已发布包不受影响） |
| B2 | A04 | `test_A04_sandbox_boundaries_and_decision_dispatch_separation` | 通过（越界写文件/改提示词/改已发布包/直接派单被拒；保存“建议返工/通过”不触发自动派单） |
| B3 | A05 | `test_A05_page_vs_cursor_and_duplicate_cursor_stop` | 通过（独立页码并发、游标串行，重复游标 `c1` 有界停止并退出码 3） |
| B3 | A06 | `test_A06_concurrency_missing_id_rejected_and_timeout_retry` | 通过（并发 4 漏 J03 被标为 `eligible=false` 拒绝采用；D02 保留 2 次尝试，J02 仅入库 1 条） |
| B4 | A07 | `test_A07_and_A20_wrong_mapping_and_offline_replay_recovery` | 通过（错映射报 `clean_missing=['J02.require']` 退出码 2；离线重放 0 站点请求恢复原值与 SQL 命中） |
| B4 | A08 | `test_A08_and_A19_news_window_sliding_and_malformed_page2` | 通过（快讯滑出不判删除；第 2 页 200 缺 `items` 留证退出码 3，不覆盖 N02） |
| B5 | A09 | `test_A09_and_A10_manual_revision_and_version_switch_rollback` | 通过（运行告警退出码 2 期间 0 次自动 Agent 唤起；人工发起修正关联旧批次，候选版未验收前旧版保持可用） |
| B5 | A10 | `test_A09_and_A10_manual_revision_and_version_switch_rollback` | 通过（在途 v1 批次不随切换 v2 改变；新批次跑 v2；回退 v1 后新批次跑 v1，全链可追溯） |
| B2 | A11 | `test_A11_evidence_based_triage` | 通过（甲：原值存在仅派 `clean`+`inspect`；乙：原值为空拒绝清洗补造，按需派 `probe`） |
| B2 | A12 | `test_A12_and_A13_template_reuse_and_regression_isolation` | 通过（站点甲新模板入库；无历史会话在站点乙经目录检索并仅换参复用） |
| B2 | A13 | `test_A12_and_A13_template_reuse_and_regression_isolation` | 通过（回归失败候选留在工单不入库；覆写 v1 被拒；合格 v2 共存入库不影响旧版） |
| B3 | A14 | `test_A14_probe_degradation_L0_and_detail_L3_only` | 通过（识别 `page=2` 重复首屏并降级 L0；详情需有头 CDP 时仅详情升至 L3 或明确报告能力限制） |
| B3 | A15 | `test_A15_composite_reuse_and_duplicate_first_page_guard` | 通过（第二站仅换参复用 `jobs_cursor/v1`；第二站返回重复首屏时拦截 `ready_for_build=false`） |
| B2 | A16 | `test_A16_prompt_version_pinning_and_designer_authority` | 通过（仅设计者可保存启用新版提示词；在途工单固化 v1，新工单用 v2） |
| B3 | A17 | `test_A17_idempotent_expand_and_multi_parent_D02` | 通过（重放 L1 成功事件仍保持 5 任务、`parents_D02=['L1','L2']` 与双页发现引用） |
| B4 | A18 | `test_A18a_and_A18b_raw_vs_clean_alignment` | 通过（A18a 漏 J03 分母仍为 3；A18b 用 J04 顶替 J03 同时报告 `missing=['J03']` 与 `extra=['J04']`） |
| B4 | A19 | `test_A08_and_A19_news_window_sliding_and_malformed_page2` | 通过（N01/N02/N03 全部字段严格匹配 `fixtures/news/assertions.json`，`global_coverage=null`） |
| B4 | A20 | `test_A07_and_A20_wrong_mapping_and_offline_replay_recovery` | 通过（离线重放 0 请求恢复 SQL，新建批次保留旧证据，修订包通过双端复验） |
| 平台 | API/UI | `test_platform_http_api_and_ui_smoke` | 通过（Web 控制台页面、接入、单跑、聚合接口全链路正常） |

## 云端部署与真实模型联调实测结果（2026-12-30）

1. **云主机部署与服务验证（`35.206.197.219:8765`）**：
   - 系统环境：Debian 13 (`trixie`)，Python 3.13.5，`systemd` 服务 `plain-data-layer.service` 常驻运行，`iptables INPUT` 默认放行。
   - 外部访问：`GET http://35.206.197.219:8765/api/health` 返回 `{"ok": true, "version": "0.5.0"}`，Web 控制台 `/` 及全部 API 正常响应。
   - 云端 A01–A20 验收：在云主机执行 `python3 /opt/plain-data-layer/scripts/run_acceptance.py`，**21/21 全部通过**（证据：云主机 `/opt/plain-data-layer/data/acceptance_report.json`）。
2. **7 角色真实模型渠道连通性与 B5 协作联调**：
   - `controller`（`gpt-6.3-astra` @ `https://ai.hanhanapi.top`）及 6 个专职角色（`deepseek-flash` @ `https://api.deepseek.com/v1`）**7/7 连通通过**，均严格按 `system_prompt.md` 输出 `{"decision", "basis"}`。
   - B5 真实模型协作全流程完成 6 次显式派单与 7 条判断记录，生成候选包通过平台 + 独立 CLI 双端复验（运行期模型调用 0 次）。
3. **真实招聘站探测联调（取自 `docs/reference/招聘渠道整理.xlsx`）**：
   - `tencent_jobs`（腾讯招聘，`page_json_api/v1`，L0）：声明总数 `1885`，两页独立复现 20 条唯一职位，`probe` + `controller` 均给出带未验证边界的真实判断。
   - `heytea_jobs`（喜茶招聘，`beisen_zhiye/v1`，L0）：声明总数 `71`，两页独立复现 20 条唯一职位。
   - `bambulab_jobs`（拓竹科技，`feishu_hire/v1`，L1 CSRF）：声明总数 `317`，两页独立复现 20 条唯一职位。
   - 证据位置：云主机 `/opt/plain-data-layer/data/live_agents_report.json`。
4. **`docs/example/0-collect` 模板沉淀**：
   - 已从 `0-collect` 提炼 6 个新探测模板入库并通过单元测试：`http_post_json/v1`、`strip_replay/v1`、`csrf_session/v1`、`beisen_zhiye/v1`、`feishu_hire/v1`、`page_json_api/v1`（`probe` 现含 6 个基础模板 + 4 个组合模板，全平台共 29 个已验证模板）。
