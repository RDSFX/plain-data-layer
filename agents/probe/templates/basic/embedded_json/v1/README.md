# embedded_json (v1)

从静态 HTML 的指定 `<script id="...">` 块中提取并解析内嵌 JSON 数据。

- 输入：`html_text: str`, `selector: str`（如 `script#jobs`）
- 输出：解析后的 Python dict/list
- 失败表现：缺块或 JSON 格式错误时抛出 `ValueError`。
