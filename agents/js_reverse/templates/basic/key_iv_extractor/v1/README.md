# key_iv_extractor v1

从 JS 源码片段中静态提取疑似硬编码密钥、IV、Salt 与 RSA PEM 公钥（如 `enc.Utf8.parse("...")`、`enc.Hex.parse("...")`、`key/iv` 字面量），并标注 AES-128/192/256 或 SM4 长度分类。
