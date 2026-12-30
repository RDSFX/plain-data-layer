# B 阶段开发架构设计（plain-data-layer）

本文档对应设计组交接稿 `Agent协作采集_B阶段设计_v0.5.md`，说明本仓库的模块划分、执行链路、目录边界、API 契约与 B1–B5 验收实现。

## 1. 总体架构

系统拆分为四个解耦层次：

1. **自包含运行器与流程包（`src/plain_data_layer/runner/`）**
   - 平台调度与独立命令行共享唯一执行入口 `run(package, config, output)` 与离线重放入口 `replay(package, input_dir, output)`。
   - 打包器 `packager.py` 将采集代码、清洗规则、体检断言、目标文件 `target.json`、配置样例、锁定依赖 `deps.lock`、脱敏 `fixtures/`、入口脚本 `bin/flow`（含 `bin/flow.cmd`）和精简自包含运行器一并封入目录包及 `.zip`，并写入 `manifest.json`（含全文件 SHA-256 校验值与所需能力声明）。
   - 独立运行时零依赖模型服务、主控会话、`agents/` 目录、平台私有状态或探测浏览器进程；仅依赖包本身、声明依赖、运行配置与目标站点（或本地测试站）。

2. **多 Agent 协作内核与权限沙箱（`src/plain_data_layer/agents/`）**
   - 覆盖 `controller` 与六个专职角色：`probe`、`build`、`schedule`、`execute`、`clean`、`inspect`。
   - **配置隔离**：7 个角色各自配置 `base_url`、`api_key`（或环境变量引用）、`model` 及可选 `reasoning_effort`，集中保存在 `config/agents/llm.yaml`（仓库内仅提交脱敏模板 `config/agents/llm.example.yaml`）。
   - **提示词治理**：各角色 `agents/{role}/system_prompt.md` 在执行期间只读；仅设计者接口可编辑、保存并启用新版本。工单派发时固化提示词版本号，在途工单沿用旧版，新工单采用新版。
   - **路径与动作沙箱**：专职角色仅可读取自身提示词、自身模板库、当前工单目录及主控显式授权的只读输入；仅可写入自身 `work/{ticket_id}/` 与自身模板库的新版本目录；严禁覆写旧版模板、严禁编辑提示词、严禁直接派单或修改已发布包。
   - **判断与调度分离**：判断日志仅记录 `{"decision", "basis"}` 正文（由平台自动附加会话、工单、角色、时间、提示词版本与文件引用）。保存包含“建议返工”“通过”等自然语言的判断不会自动派单或发布。
   - **模板库生命周期**：每个角色维护 `templates/basic/`、`templates/composite/` 与 `templates/index.json`。候选模板须通过样本测试及旧样本回归后方可以新版本号入库，已交付包使用封包副本不受影响。

3. **平台服务与 Web 控制台（`src/plain_data_layer/platform/`）**
   - 管理数据源、多版本流程包、当前生效版本切换与回退（在途批次固定启动版本，不随切换改变）、批次目录、放行基线、节点池、定时任务与大类聚合（聚合仅消费已放行批次）。
   - 严格守住 B 阶段边界：日常运行告警（退出码 2/3）只保留证据并阻断放行，绝不自动唤起 Agent；仅由人工通过“发起修正”关联历史批次创建新工单。
   - 提供 Web 控制台（流水线、Agent 协作台、Agent 配置与模板库、节点管理、体检与原始溯源）。

4. **本地模拟测试站与验收套件（`src/plain_data_layer/testkit/`、`tests/`）**
   - 基于交接包 `fixtures/jobs/` 与 `fixtures/news/` 提供可复位的本地 HTTP 测试站，并支持 A05、A06、A07、A08、A11、A14、A15、A17、A18a/b、A19、A20 等全部故障变体。

## 2. 退出码与批次目录规范

| 退出码 | 语义 | 平台处置 |
| --- | --- | --- |
| `0` | 通过或阈值内通过 | 正式运行更新当前可用（active）批次并参与大类聚合；试跑/重放仅留报告 |
| `2` | 采到终点但数据不达标或必验项缺证据 | 保留完整证据与差异，不替换当前可用批次 |
| `3` | 执行失败、配置缺能力或未达终点 | 保留已完成任务与异常响应，不产生正式变更集，不替换当前可用批次 |

每次运行/重放均生成独立 `run_id` 目录，包含：`run.json`、`tasks.jsonl`、`attempts.jsonl`、`raw/`、`records.jsonl`、`clean.jsonl`、`quality.json`、`changes.jsonl`。
