# http_get (v1)

发送普通 HTTP GET 请求并返回状态码、Content-Type 与 UTF-8 正文（L0 最小依赖）。

- 输入：`url: str`, `headers: dict | None`, `timeout_sec: float`
- 输出：`{'status': int, 'content_type': str, 'text': str}`
- 限制：不执行前端 JS；需会话或有头交互时需改用更高级模板。
