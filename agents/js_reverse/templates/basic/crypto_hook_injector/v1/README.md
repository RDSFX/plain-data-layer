# crypto_hook_injector v1

生成只读运行时加密库 Hook 脚本，覆盖 `CryptoJS.AES`、`crypto.subtle.{encrypt,decrypt,sign}`、`window.atob` 与 `TextDecoder.prototype.decode`，用于捕获算法名、IV 长度、明/密文片段与调用栈。
