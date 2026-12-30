# sign_recipe_verifier v1

纯 Python 标准库离线签名复现校验器：针对捕获到的请求参数、时间戳、Nonce 与目标签名值，逐一验证常见 MD5 / SHA256 / HMAC-SHA256 配方是否与线上签名完全一致。
