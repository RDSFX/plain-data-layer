# item_cursor_stream (v1)

基于记录字段的游标时间流分页模板（如 max_time 取当前页最小 time 翻更早一页，强串行 + 随机抖动 + 重复页保护）。

- 泛化自 docs/example/0-collect/jin10_news 及高频动态资讯流
- 配方详情见 `recipe.json`（可通过 `inspect_template` 工具直接读取）。
