# 多 Agent 协作与治理模块设计（`src/plain_data_layer/agents/`）

## 1. 角色体系

平台内置 **10 个角色**（权威提示词均位于根目录 `agents/{role}/system_prompt.md`），并支持通过 `custom_agents.py` 注册自定义角色：

| 角色 ID | 中文名称 | 定位 | 权限级别 |
| --- | --- | --- | --- |
| `controller` | 主控 Agent | 目标解析、任务分解、显式派单、汇总审批 | 可读写项目根内授权路径，唯一可派单角色 |
| `probe` | 站点探测 Agent | L0–L3 探测、接口发现、降级验证 | 专职沙箱 |
| `build` | 采集开发 Agent | 生成采集配置与流程蓝图 | 专职沙箱 |
| `schedule` | 分页决策 Agent | 评估分页模式、并发度与风险 | 专职沙箱 |
| `execute` | 采集实施 Agent | 打包与平台 + CLI 双端复验 | 专职沙箱 |
| `clean` | 清洗处理 Agent | 生成字段映射与清洗规则 | 专职沙箱 |
| `inspect` | 数据体检 Agent | 独立体检与异常证据整理 | 专职沙箱 |
| `js_reverse` | JS 逆向 Agent（可选） | 密文接口与前端加密参数追踪 | 专职沙箱 |
| `repair` | 质检修复 Agent（可选） | A/B/C/D 异常分类分诊 | 专职沙箱 |
| `template_curator` | 模板沉淀 Agent（可选） | 提取通用模式并经回归门禁入库 | 专职沙箱（额外可读各专职角色 `templates/` 并写入新版本） |

## 2. 模块拆分与门面架构

```text
agents/
├── runtime.py                 # CollaborativeOrchestrator 门面（__all__ 显式导出）
│   ├── runtime_probe.py       # 真实站点探测与 CDP 故障转移
│   ├── runtime_intake.py      # 新源接入流水线与候选包双端复验
│   ├── runtime_repair.py      # 质检修复与 A/B/C/D 分诊
│   └── runtime_orchestration.py # 通用编排执行引擎
├── tool_loop.py               # ReAct 工具调用循环与分发
├── tool_schemas.py            # 各角色工具 Schema 定义
├── sandbox.py                 # 路径读写、提示词与派单权限沙箱
├── workbench.py               # 会话、工单、判断日志与事件持久化
├── prompts.py                 # 提示词版本管理（designer 独占）
├── templates.py               # 基础/组合模板库与回归门禁
├── custom_agents.py           # 自定义 Agent 注册表
├── orchestrations.py          # 内置与自定义编排注册表
├── blueprint.py / target.py   # 采集蓝图与目标归一化
├── config.py / llm_client.py  # 角色独立 LLM 配置与 OpenAI 兼容客户端
└── cdp_helper.py / local_scheduler.py # CDP 探测与本地无痕浏览器辅助
```

设计要点：

- **门面动态查找**：`runtime_*.py` 拆分模块通过 `_rt()` 引用 `runtime.py` 门面上的函数，保证测试中 `mock.patch("plain_data_layer.agents.runtime.<fn>")` 无缝生效。
- **配置隔离**：每个角色可在 `config/agents/llm.yaml` 中独立配置 `base_url`、`api_key`（或环境变量引用）、`model`、`reasoning_effort` 与超时参数，缺失必填项时明确指明角色与字段。

## 3. 内置编排（`BUILTIN_ORCHESTRATIONS`）

| 编排 ID | 分类 | 名称 | 步骤链路 |
| --- | --- | --- | --- |
| `orch_intake_full` | `intake` | 新源接入标准编排 | `probe` → `js_reverse` → `build` → `schedule` → `clean` → `execute` |
| `orch_probe_only` | `probe` | 站点独立探测编排 | `probe` → `js_reverse` |
| `orch_repair_abcd` | `maintenance` | 数据体检与质检修复编排 | `inspect` → `repair` → `approval_gate` → `execute` |
| `orch_fields_offline` | `maintenance` | 离线新增字段编排 | `clean` → `inspect` → `approval_gate` → `execute` |
| `orch_pagination_decide` | `scheduling` | 分页决策评估编排 | `schedule` |
| `orch_custom_agent` | `analysis` | 个性化 Agent 独立派发编排 | `custom` |
| `orch_template_curate` | `maintenance` | 模板沉淀入库编排 | `template_curator` |

编排控制原语：

- **步骤条件（`STEP_CONDITIONS`）**：`always`、`on_prev_ok`、`on_prev_blocked`、`on_encrypted_api`、`on_encrypted_or_no_api`。
- **失败策略（`FAILURE_POLICIES`）**：`block`（阻断中止）、`continue`（记录告警并继续）、`await_approval`（暂停待人工审批）。
- **人工审批门禁（`approval_gate`）**：在涉及上线、修复应用或字段变更的关键节点显式暂停等待人工确认。

## 4. 沙箱治理与核心不变量

### 4.1 权限边界矩阵（`sandbox.py`）

| 动作 / 路径 | `controller` | 专职角色 | `designer` |
| --- | --- | --- | --- |
| 派单给专职角色 | 允许 | **拒绝** | 不适用 |
| 修改 `system_prompt.md` / `prompt_versions/` | **拒绝** | **拒绝** | 允许 |
| 读取自身 `templates/`、`knowledge/`、当前 `work/{ticket_id}/` 及授权输入 | 允许 | 允许 | 允许 |
| 写入自身 `work/{ticket_id}/` | 允许 | 允许 | 允许 |
| 写入已发布 `packages/` 或其他角色目录 | 仅经平台流程 | **拒绝** | 不适用 |
| 覆写已有模板版本目录 `v<N>` | **拒绝** | **拒绝** | 不适用 |

### 4.2 提示词版本固化（`prompts.py`）

- 执行期间所有角色的 `system_prompt.md` 均为只读。
- 仅 `designer` 可保存并启用新版本；工单派发时固化当前版本号，**在途工单沿用旧版，新工单采用新版**。

### 4.3 判断与派单分离（`workbench.py`）

- 判断日志仅接受 `{"decision", "basis"}` 正文，由平台自动附加会话、工单、角色、时间、提示词版本与证据文件引用。
- 保存包含“建议返工”“通过”等自然语言文本的判断**不会自动触发派单或发布**。

### 4.4 ReAct 工具循环与交接校验（`tool_loop.py`）

- 工具调用通过显式分发映射执行，每次读写均先经 `Sandbox.check_read` / `check_write` 校验。
- 外部网页与样本正文统一包裹在 `<UNTRUSTED_DATA>` 标签内传入模型，防止提示词注入篡改工单目标或权限。
- 角色调用结束工具时由 `handoff_checker` 核验必交产物是否已写入工单目录，缺失则拒绝结束并要求补齐。
