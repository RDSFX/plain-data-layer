# http_post_json (v1)

发送普通 HTTP POST JSON 请求（L0），返回状态码、响应头与解析后的 JSON（适用于北森/飞书/通用 JSON 接口）。

- 输入：`url`, `payload`, `headers`, `timeout_sec`
- 输出：`{'status': int, 'text': str, 'json': Any | None}`
