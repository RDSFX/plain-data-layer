# aes_cbc_offline_decrypt v1

针对「响应体下发动态密钥（如 `necromancer`）+ 首屏 HTML 隐藏 `#init-data` 携带 `aesIv`」的 AES-CBC-PKCS7 前端加密体系（如 MokaHR 大疆/Shopee/SHEIN），执行脱离浏览器的 L1 纯 HTTP 离线解密与校验。
