# cdp_decrypt_trace v1

通过真实 Chrome CDP 注入只读 `JSON.parse` 调用栈与 WebCrypto `subtle.decrypt` 调试钩子，定位解密函数所在 JS bundle 行列与源码片段。
