# 站点探测 Agent 实战知识库（SPA 交互翻页、详情捕获、CSRF 自动降级与出口路由）

> 本文档沉淀自 15 家真实招聘渠道（大疆、虾皮、腾讯、迈瑞、拓竹、岩趣、希音、小米、喜茶、美团、阿里、平安、汇丰、B站、网易、中信）的端到端实战探测经验，供 `probe` Agent 在分析未知 SPA / 混合接口站点时直接复用。

---

## 一、核心原则：高配探测 -> 证据驱动降级 -> 最小依赖运行

1. **高配探索不等于高配运行**：探测阶段默认使用**真实有头 Google Chrome CDP + 只读 `JSON.parse` 观察器**完整观察页面真实网络流量，随后**必须**依次实测降级：
   - **L0 纯 HTTP（GET / POST JSON）**：不带 Cookie、不启动浏览器，独立复放列表第 1 页、第 2 页与详情接口；
   - **L1 纯 HTTP 会话（CookieJar + CSRF 握手）**：先拉取入口页或 CSRF Token 接口，再把 Token 注入 Header 或 Query 参数复放列表与详情；
   - **L1 离线解密（需用户勾选 `js_reverse`）**：若响应密文由前端对称加密（如 MokaHR AES-128-CBC + `#init-data` IV），由 `js_reverse` 实证离线解密后降级到 L1；
   - **L2 无头 Google Chrome（`--headless=new`）**：实测无头模式下是否被 WAF 拦截（如返回 HTTP 405）；
   - **L3 有头 Google Chrome CDP**：仅当 L0/L1/L2 均经实测失败时才保留。

2. **绝不被元数据噪声接口误导（候选接口打分原则）**：
   - SPA 首屏通常会同时发出城市字典（`getCityList`、`location`）、部门树（`department`、`category`）、筛选项（`filter`、`dict`）、Banner/推荐配置等 JSON 接口，其数组长度往往超过职位列表（例如 300 个城市 vs 10 条职位）。
   - **排序必须按业务相关性打分，严禁按 `item_count` 直接排序**：
     - 对 URL 命中元数据词（`city`/`location`/`dict`/`config`/`filter`/`banner`/`category`/`menu`/`tag`）的接口施加负分；
     - 对样本字段命中职位核心结构（`id/postId` + `title/name` + `city/location` + `requirement/description/duty`）及声明总数 `total/count` 较大的接口施加正分。

---

## 二、交互式页面主动探索 + 第 2 页点击差分

1. **官网首页主动 DOM 识别与多步导航探索**（如中信银行 `job.citicbank.com/`、`hr.163.com/index.html`）：
   - 当入口着陆页未捕获到任何非元数据职位接口时，主动扫描可见可交互 DOM（含 `a`、`button`、`[role=button]` 及 `cursor: pointer` 的 `div`/`li`/`span`），按「社会招聘 / 在招职位 / 全部职位 / Positions / 校园招聘」优先级点击进入职位列表（最多 2 步），并将每步导航留痕于 `explored_nav_steps`。
   - 对企业 Java DataTable 响应（如 `tableData: {columns: [...], rows: [{itemMap: {...}}]}`），自动跳过 `columns`/`headers` 表头定义数组，并自动识别 `itemMap.*` / `attributes.*` 等单层包装字典前缀。

2. **交互式第 2 页点击差分（发现任意翻页参数）**：
   许多 SPA 的第 1 页请求**不会显式携带分页参数**，或使用非标准字段名（如 `current`、`PageIndex`、`page.pageNo`）。标准做法是：

1. 首屏稳定后记录已捕获的最高分列表请求 `req1`（URL、Method、Query、JSON Body、首条样本 ID）。
2. 在页面滚动到底部，按优先级点击可见的翻页控件（`下一页`、`ant-pagination-next`、`el-pagination .btn-next`、`[aria-label*='next']`、页码 `2`）。
3. 监听同 Path 下新发出的 XHR `req2`，执行 **`diff_page_requests(req1, req2)`**：
   - 比较 Query 参数键值对变化：
     - 值从 `1 -> 2` 或 `0 -> 1`（或新增 `=2`）⇒ `query_page`（并准确记录 `page_base = 0` 或 `1`）；
     - 数值增量 `step = v2 - v1 > 1`（如 `0 -> 20`、`10 -> 20`）⇒ `query_offset`（`offset_param` + `offset_step`）。
   - 比较 POST JSON Body 顶层键值变化：
     - 值 `+1` ⇒ `body_page`（记录 `page_base`）；
     - 值 `+step`（`step > 1`）⇒ `body_offset`（记录 `offset_step`）。
4. 在**独立无浏览器 HTTP 环境**按差分得到的参数复放第 1 页与第 2 页，**硬性校验 `ids2` 非空且不为 `ids1` 子集**（排除“伪第 2 页”）。

---

## 三、交互式首条详情点击（同 Tab & 新弹窗 Tab 捕获详情 XHR）

不少招聘站（如希音、小米、虾皮、美团）的列表接口只返回标题与地点，**任职要求 (`require`) 仅在点击职位进入详情页时由独立接口返回**，且点击卡片可能：
- 在当前 Tab 内切换路由（SPA Hash/History 路由）；或
- 通过 `target="_blank"` 打开新 Tab 页。

标准捕获流程：
1. 在 `browser_context` 上注册 `ctx.on("page", ...)`，对所有新建弹窗页同步挂载只读 `response` 监听器，确保不漏抓新 Tab 内的详情 XHR。
2. 当列表首条样本缺失 `require` 正文时，优先按首条职位标题点击列表卡片，回退到常见职位链接选择器（`a[href*='jobDetail']`、`a[href*='position']`、`a[href*='detail']`、`[class*='job-title']`）。
3. 收集所有返回 JSON 中包含长文本任职要求/岗位职责字段（如 `requirement`、`jobDescription`、`qualification`、`workContent`、`duty`）的非元数据接口。
4. 尝试用列表前 10 条 `job_id` 与详情请求 URL 路径、Query 参数、POST JSON Body 做匹配（应对置顶职位导致首卡片非 `items[0]` 的情况），自动参数化为 `{id}` 模板，并在 L0/L1 纯 HTTP 中独立复放验证 `HTTP 200` + 非空 `require` 后才写入 `site.json` 与 `mapping.json`。

---

## 四、通用 L1 CSRF / XSRF 自动降级矩阵

当 L0 裸 HTTP 复放列表接口失败（如 `401/403/412` 或返回空列表/错误码）时，不必立即退回浏览器，优先实测三类高频 L1 CSRF 会话模式：

| 模式 | 典型代表 | 握手方式 | Token 提取 | 注入位置 |
| :--- | :--- | :--- | :--- | :--- |
| **Token 接口 → Header** | 飞书招聘 (`*.jobs.feishu.cn`)、B 站 | `POST /api/v1/csrf/token` 或 `GET /api/auth/v1/csrf/token` | JSON `data.token` / `data` 或 Cookie `atsx-csrf-token` | `x-csrf-token` / `X-CSRF` |
| **入口页 Cookie → Query** | 阿里招聘 (`talent.alibaba.com`) | `GET <entry_url>` 种下 `XSRF-TOKEN` Cookie | `CookieJar["XSRF-TOKEN"]` | URL Query `?_csrf=<token>` |
| **入口页 Cookie → Header** | Spring/Axios 类站点 | `GET <entry_url>` 种下 `XSRF-TOKEN` / `csrftoken` | `CookieJar[cookie_name]` | `X-XSRF-TOKEN` / `X-CSRF-Token` |
| **入口页纯会话 Cookie（`session_only`）** | 北森 (`*.zhiye.com`)、阿里云 WAF (`acw_tc`) | `GET <entry_url>` 预热 CookieJar | 无需显式 Token，直接携带 Cookie + `X-Requested-With: XMLHttpRequest` | CookieJar 自动附带 |

- 只要在独立 `CookieJar` 下完成握手并复现两页不重复列表（及详情），即可签发 `runtime_levels = L1`、`required_capabilities = ["http", "http_session"]`，**运行期彻底脱离浏览器**。
- **字段映射推断硬规则**：候选字段同名存在但实样值为 `None` / `""` / `[]` 时（如平安 `positionName` 为空而 `positionShowName` 非空），**必须优先选择实样非空的候选键**；且点击翻页/详情前先关闭常见 Cookie 同意横幅（如 `#onetrust-accept-btn-handler`），并对同首屏内已返回的详情对象（如 Eightfold `/api/apply/v2/jobs/<id>`）独立提取正文路径并做数字 ID 槽位参数化验证。

---

## 五、地域 / 云主机 IP 受限与验证触发时的自动切节点策略

遇到云主机直连 IP 触发人机验证、风控或被目标站点拒绝时（如 B 站、网易、美团、中信银行）：
1. **严禁伪造数据或尝试绕过/破解验证码**；
2. **自动多节点容错切换（Failover）**：若控制台「节点与代理」已导入并启用可用的 `sing-box` / 链式代理节点，探测受阻时**自动按非同云厂商 ASN（避开 GCP/Google 节点）+ 亚太优先（HK/TW/JP → US）顺序切换最多 4 个节点重试探测**，并完整留存 `node_failover_attempts` 证据；
3. 一旦某个代理节点探测与降级成功，自动将 `preferred_proxy_node_id` 写入候选包 `site.json` 并在双端验收与后续单跑/定时调度中自动沿用该出口节点；
4. 若用户指定节点及自动切换的多个节点仍全部触发人机验证或受阻，诚实暂停在 `waiting_local_browser`，引导用户在本地以 `--incognito` 无痕模式启动真实 Google Chrome 接入继续探测；**本地无痕 Chrome 抓包成功后，同样必须执行完整的 `run_full_downgrade_probe`（L0/L1 纯 HTTP 独立复放与翻页校验）**，若底层接口可脱离浏览器独立复现（如网易 `POST /api/hr163/position/queryPage`），直接降级为 L0/L1 纯 HTTP 自动进入建包与双端验收交付。

---

## 六、已验证可复用探测模板速查

- `probe/basic/cdp_observe/v1`：有头/无头 Chrome CDP XHR 与只读观察基础模板
- `probe/basic/interactive_page_detail_diff/v1`：交互翻页请求差分（`diff_page_requests`）与详情接口 ID 参数化（`build_detail_config_from_capture`）
- `probe/composite/csrf_auto_downgrade/v1`：L1 CSRF 会话配置自动拼装（支持 Token 接口→Header、Cookie→Header、Cookie→Query）
- `probe/composite/feishu_hire/v1` / `probe/composite/mokahr_spa/v1` / `probe/composite/page_json_api/v1` / `probe/composite/beisen_zhiye/v1`
