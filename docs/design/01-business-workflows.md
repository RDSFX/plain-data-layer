# 核心业务流程设计

本文档描述 `plain-data-layer` 的 5 条核心端到端业务流程，覆盖从新站点接入、日常运行、告警人工修正、离线扩字段/模板沉淀到交互式浏览器接管的完整生命周期。

---

## 流程 1：新数据源接入与交付（`orch_intake_full`）

用户通过 Web 控制台或 API 提交目标站点 URL（可附自然语言目标、结构化样例 JSON 与出口代理节点），系统编排多个专职角色完成探测、开发、分页决策、清洗与双端复验，最终交付零依赖流程包。

```mermaid
flowchart LR
    U["用户输入 (URL / 目标 / 样例 JSON)"] --> N["target.py 目标归一化"]
    N --> P["probe: L0-L3 分级探测"]
    P --> C{"检测到密文或\n未找到目标接口?"}
    C -- "是" --> J["js_reverse: JS 解密与签名追踪"]
    C -- "否" --> B["build: 生成采集配置与蓝图"]
    J --> B
    B --> S["schedule: 评估分页与并发策略"]
    S --> CL["clean: 生成字段映射与清洗规则"]
    CL --> E["execute: 打包并执行平台+CLI双端复验"]
    E --> H["人工审批与上线 (注册为 active 版本)"]
```

关键设计点：

- **目标等价性**：自然语言描述与结构化样例 JSON 经 `agents/target.py` 归一化为统一 `target.json`（含 `source_id`、`domain`、`scope.mode`、`fields` 等）。
- **条件触发 `js_reverse`**：仅在响应体疑似加密或常规探测未能定位目标数据接口时触发（`condition: "on_encrypted_or_no_api"`），避免无谓消耗模型步骤。
- **质量反馈与交付解耦**：接入阶段执行双端复验（`dual_entry_verify`，运行期 `0` LLM 调用），确保平台与独立 CLI 产物一致、互不覆盖；字段空缺等质量反馈仅作提示，独立体检编排负责严格质检拦截。
- **人工发布门禁**：候选包生成后不会自动替换线上已生效数据源，须由人工确认审批上线。

---

## 流程 2：日常采集执行与离线重放（`run` / `replay`）

日常运行支持三种触发入口：平台控制台手动触发、后台 Cron 定时触发（`platform/cron.py`）、以及导出包内的独立命令行 `./bin/flow`。

```mermaid
sequenceDiagram
    participant Caller as 触发源 (控制台 / Cron / CLI)
    participant Svc as PlatformService
    participant Engine as runner.engine
    participant Store as PlatformStore (PG / JSON)

    Caller->>Svc: 请求运行 source_id
    Svc->>Store: 登记 in_flight (固化 pinned_version)
    Svc->>Engine: run(package_dir, run_cfg, output_dir)
    Note over Engine: 0 次 LLM 调用 / 0 次主控回调
    Engine->>Engine: collect -> clean -> inspect
    Engine-->>Svc: 返回 run_record (exit_code = 0 / 2 / 3)
    alt exit_code == 0 (正式运行)
        Svc->>Store: 更新 active_batch_id 并入库 clean_records
        Note over Store: 大类聚合仅消费 active 批次
    else exit_code == 2 或 3
        Svc->>Store: 仅保留批次证据与告警，不替换 active 批次
        Note over Svc: B 阶段红线: 绝不自动唤起 Agent
    end
    Svc->>Store: 移除 in_flight 记录
```

补充说明：

- **在途版本固化**：批次启动时即在 `in_flight` 中锁定 `pinned_version`；运行期间即便人工切换或回退数据源 `active_version`，在途批次仍按原版本完成。
- **离线重放（`replay`）**：从历史批次目录复制 `tasks.jsonl`、`attempts.jsonl`、`records.jsonl` 与 `raw/` 到新 `run_id` 目录，在**零站点请求、零模型调用**的前提下重跑 `clean` → `inspect`，用于验证映射修复或新增字段。

---

## 流程 3：运行告警后的人工修正与 A/B/C/D 质检分诊（`orch_repair_abcd`）

当日常运行出现退出码 `2` 或 `3` 时，平台绝不自动唤起 Agent，而是由人工从异常批次点击“发起修正”（关联 `linked_batch_id` 与 `base_flow_version`）启动质检修复编排。

```mermaid
flowchart TD
    A["日常运行退出码 2/3 (仅阻断放行并保留证据)"] --> M["人工发起修正 (关联历史批次)"]
    M --> I["inspect: 读取 raw/clean/quality 汇总异常"]
    I --> R["repair: 基于证据进行 A/B/C/D 分类分诊"]
    R --> TA["A 类: 清洗映射错误\n(原值存在但清洗缺失)"]
    R --> TB["B 类: 站点原值缺失\n(拒绝清洗补造)"]
    R --> TC["C 类: 接口或反爬变更\n(需重新派单 probe)"]
    R --> TD["D 类: 环境/代理/超时\n(检查节点与重试策略)"]
    TA --> Rep["离线 replay 验证 (0 站点请求)"]
    TC --> Reprobe["人工确认后重探"]
    Rep --> G["approval_gate: 人工审批门禁"]
    TB --> G
    TD --> G
    Reprobe --> G
    G --> Ex["execute: 生成候选修订版并双端复验"]
    Ex --> Sw["人工切换 active 版本 (支持随时回退)"]
```

分诊原则：

- **证据优先**：若 `raw/` 中原值存在仅映射路径错误（A 类），只派单 `clean` + `inspect` 并走离线重放验证；若 `raw/` 中原值本身为空（B 类），严禁通过清洗规则伪造默认值。
- **旧版可用性保护**：候选修订版未通过双端复验及人工切换前，历史可用版本始终保持服务。

---

## 流程 4：离线新增字段与模板沉淀入库

### 4.1 离线新增字段（`orch_fields_offline`）

针对已有历史批次的数据源，可在不请求目标站点的前提下扩展字段映射：

1. `clean`：读取历史 `raw/` 与最新目标字段需求，生成更新后的清洗配置。
2. `inspect`：执行离线 `replay` 复验新字段覆盖率与既有字段无回归。
3. `approval_gate`：人工审阅新旧样本差异。
4. `execute`：打包生成新版本候选包并完成双端复验。

### 4.2 模板沉淀入库（`orch_template_curate`）

由 `template_curator` 角色将验证成功的站点经验沉淀为可复用模板：

1. 从会话与工单证据中提取基础模板（`basic`）或组合模板（`composite`）候选。
2. 针对新样本与历史回归样本集运行测试门禁；**回归失败候选仅保留在工单目录，禁止入库**。
3. 严禁覆写已有模板版本 `v<N>`；通过门禁后仅允许以新版本号 `v<N+1>` 写入对应角色的 `templates/` 目录并更新 `index.json`。
4. 已发布流程包携带封包时的模板副本，不受模板库升级影响。

---

## 流程 5：交互式会话、SSE 实时流与本地无痕浏览器接管

1. **会话编排锁定**：协作会话（`Workbench`）一旦绑定某个编排即设置 `orchestration_locked = true`，防止同一会话中途切换编排导致工单与产物上下文错乱。
2. **头部鉴权 SSE 增量推送**：前端通过 `df.openEventStream()`（`fetch` + `Authorization: Bearer` + `ReadableStream`）订阅 `GET /api/agent/sessions/{sid}/stream?after=<idx>`，实时接收会话事件与进度，不将令牌放入 URL。
3. **反爬阻断浏览器接管**：当无头 CDP 探测遭遇强验证/滑块/登录态阻断时，系统暂停并提示用户；用户通过控制台触发 `POST /api/agent/sessions/{sid}/attach-local-browser` 在本地无痕浏览器完成人工校验后，系统复用会话状态继续探测与降级验证。
