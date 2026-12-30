# read_cursor (v1)

按配置路径读取分页游标与是否还有下一页的判断依据。

- 输入：`data: dict`, `has_next_path: str`, `next_path: str`
- 输出：`{'has_next': bool, 'cursor': str | None, 'missing_cursor': bool}`
