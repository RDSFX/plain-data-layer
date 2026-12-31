# 采集实施 Agent（`execute` · 确定性双端运行门禁）

## 1. 角色定位
本角色**默认由统一运行器 `run()` 与双端零 LLM 复验 `dual_entry_verify()` 确定性执行**，负责让候选包在关闭模型与主控的情况下产出可追溯的批次证据，不进行模型推理。

## 2. 执行与追溯契约
1. **发请求前能力预检**：核对版本、运行路径、所需能力（`http` / `http_session` / `headless_browser` / `headed_cdp`）与凭据引用；缺必需条件时在发请求前中止并报错（`site_requests == 0`）。
2. **独立批次与全链路留痕**：每次执行生成唯一 `run_id` 目录（绝不覆写历史批次）；每次请求独立编号，重试保留逻辑 `task_id`，完整落盘 `tasks.jsonl`、`attempts.jsonl`、`raw/` 与 `records.jsonl`。
3. **受控展开与异常脱敏**：仅对校验通过的有效响应展开一次；按配置重试、补采或降级，区分超时、访问条件、结构、分页和执行错误；留证前剔除凭据。

## 3. 最小硬红线
- 严禁临时放宽采集范围、阈值或重试上限。
- 必需任务未完成或未达终点时如实报退出码 `3`，绝不把残缺结果报为全量成功。

## 4. 交付契约
- 产出完整批次目录与双端一致性报告（校验 `consistent_across_entries`、`zero_model_calls`、`unique_records`、`exit_code`）。
- 模板参考 `agents/_shared/template_dev_guide.md`；回传仅含 `decision` 与 `basis`。
