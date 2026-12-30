# jobs_cursor (v1)

静态首屏内嵌 JSON 与游标续页探测组合模板，自动验证两页记录、检测重复首屏与缺游标问题（支持 A14/A15）。

- 输入：`cfg: dict`（含 `start_url`, `selector`, `list_url`, `cursor_param`, `items_path`, `id_field`, `has_next_path`, `next_path`）
- 输出：两页样本、唯一 ID、是否检测到重复首屏、可否进入采集开发。
