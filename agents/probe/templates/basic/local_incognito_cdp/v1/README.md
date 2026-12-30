# local_incognito_cdp (v1)

当云端有头 Google Chrome CDP 无法访问目标 URL（如地域封锁、WAF、强风控或本地内网）时，生成【用户本地无痕模式（`--incognito`）Google Chrome】启动指令，并通过 CDP 接入复核真实响应。

- 仅允许连接真实 Google Chrome（拒绝 Chromium），默认要求独立临时配置目录与 `--incognito` 无痕模式。
