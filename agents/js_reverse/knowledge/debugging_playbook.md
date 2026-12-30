# JS 逆向与前端接口调试通用知识手册（`js_reverse` Playbook）

本手册沉淀自实战 Chrome DevTools / CDP 逆向调试经验，适用于所有前后端分离 SPA（React / Vue / Redux / React-Query / Webpack / Vite）的请求参数、签名与响应解密分析。

---

## 一、黄金起步原则：最小变量差分法（从翻到第 2 页开始）

不要一上来直接通读几 MB 的压缩 JS bundle。**先控制变量抓网络差分，再沿调用栈精准下钻**：

1. **翻页差分**：在 Network（Fetch/XHR）中勾选 Preserve log，清空筛选条件后记录第 1 页请求体与首条业务 ID；**仅点击第 2 页**，对比两次请求体的最小差异，立即确定分页公式（如 `offset = (page - 1) * limit` 或 `pageIndex = 1, 2, ...`）并验证两页 ID 无重复。
2. **末页闭环校验**：点击末页，核对 `last_offset + last_page_items == declared_total`，确认无隐式截断或重复首屏。
3. **单变量筛选交叉实验**：从非首页开始，每次只叠加一个筛选条件，观察两点：
   - 分页偏移是否自动归零（如搜索关键词后 `offset` 归 0）；
   - **防误判**：页面结果数未变不代表未发请求，必须同时核对最新请求体的载荷字段与页面已选条件。
4. **注意同名字段跨接口类型差异**：列表接口与详情接口的同名字段类型可能不同（例如列表请求中 `siteId` 为字符串 `"170070"`，详情请求中为数字 `170070`），复放时须严格按实测抓包类型构造。

---

## 二、从 Network Initiator 逆读调用栈定位业务入口与解密封装

Chrome 调用栈按**栈顶（#00，最晚执行）到栈底（最早触发）**排列，阅读时需**向下追溯调用者，反向还原业务时序**：

1. **跳过外层包装帧**：栈顶常见监控埋点（如 Sentry）与底层发送封装（`XHR.send` / `superagent request.end` / `axios dispatchRequest`）。
2. **锁定公共请求封装层（解密高发地）**：
   - 网络发送层紧邻的公共 HTTP 封装（如 `post()` / `MokaRequest` / `axios.interceptors.response`）往往集中注册了 `checkResponse`、`afterSuccessHook`、`decryptResponse` 等响应转换逻辑。
   - 发现 `checkResponse` / `decryptResponse` 后，直接搜索该函数定义即可直达真正的加解密实现（例如 `decryptCbc` / `AES.decrypt` / `SM4`），无需通读整个 bundle。
3. **定位业务脚本帧**：继续向下穿过框架层（React Query `executeFetch` / Redux `dispatch` / thunk），找到首个业务脚本文件帧（即便栈中显示 `(anonymous)`，点进 Sources 对照附近的请求路径与 action 常量即可确认业务含义）。

---

## 三、双断点法与异步父栈拼接

1. **请求前 + 回调后成对设断点**：
   - 先用 XHR/fetch Breakpoint 捕获首次请求并定位到业务脚本语句，随后立刻**取消临时 URL 断点**，改为在业务发送语句与 `.then(...)` 业务更新语句各设精准断点。
   - **子串误命中警示**：XHR/fetch 断点按 URL 子串匹配，短路径（如 `/website/job`）会同时误命中 `/website/jobs/v2` 与 `/jobs/departments`。命中后必须先核对完整 URL 结尾及请求体主键（如 `jobId`）。
2. **破解“成功回调只有 1 帧”的假象**：
   - `Promise.then` 回调执行时，发起请求的同步栈已退栈，因此同步调用栈往往只显示 1 帧。
   - 必须展开 DevTools 的 **Async 异步父栈（`Promise.then` / `Promise.finally`）**，必要时勾选 **Show ignore-listed frames**，将「发起栈」与「成功回调栈」拼接为完整因果链。
3. **调试收尾**：记录完发起帧、成功动作与参数证据后，务必清除全部临时断点并恢复执行。

---

## 四、密文响应与初始化数据排查清单

遇到 HTTP 200 但顶层返回密文包装（例如 `{"data": "<Base64/Hex>", "<key_field>": "..."}`）时，按以下顺序排查能否离线降级：

1. **检查同响应体是否下发动态密钥**：不要只看前 300 字节！密文字段 `data` 可能长达几十 KB，伴随的密钥/盐字段（如 `necromancer`、`key`、`salt`、`iv`）往往位于 JSON 末尾。
2. **检查页面初始 HTML 隐藏载荷（`init-data` / `window.__INITIAL_STATE__`）**：
   - 许多 SPA 的静态/会话级 IV、公钥或配置直接嵌在首屏 HTML 的 `<input id="init-data" type="hidden" value="...">` 或 `<script>` 块中（注意 HTML 实体 `&quot;` 反转义）。
   - 用普通带 CookieJar 的 **L1 HTTP GET** 实测是否可直接取回该初始化数据（避免无 Cookie 时被 302 循环重定向误导）。
3. **验证完整离线往返**：
   - 提取算法（如 AES-128-CBC + PKCS7）、Key 与 IV 后，必须在脱离浏览器的独立 HTTP 环境中连续复放至少 **2 页**，验证：
     - 解密后为合法业务 JSON；
     - 第 1 页与第 2 页记录均非空且 ID 无重叠；
     - 条数与声明总数口径一致。
   - 只有离线往返实测 100% 通过，才允许标记 `reproducible_offline: true` 并降级至 L0/L1 纯 HTTP。

---

## 五、标准化验收与复测记录表

HTTP 200 仅说明网络传输成功，验收时必须把「操作、请求参数、HTTP、发起帧与动作、解密/页面结果」同行比对：

| 页面操作 | 请求路径与参数变化 | HTTP | 发起帧与成功动作 | 明文/页面结果 | 判断 |
| --- | --- | ---: | --- | --- | --- |
| 翻到第 2 页 | `POST <path>`，`offset` 推进 `limit` | 200 | 业务发送帧 → 列表更新动作 | 新页 ID 与首页无重复 | 通过/阻断 |
| 打开详情 | `POST <detail_path>`，`id` 与链接一致 | 200 | 详情发送帧 → 详情更新动作 | 标题与描述完整 | 通过/阻断 |
