# plain-data-layer

基于设计稿 `Agent协作采集_B阶段设计_v0.5.md` 实现的 **多 Agent 协作采集流程生成平台与自包含运行器**。

## 核心特性

- **双端统一运行器（B1）**：平台调度与独立命令行 `./bin/flow` 共享同一入口 `run(package, config, output)` 与离线重放入口 `replay(package, input_dir, output)`。导出后的流程包自带纯 Python 标准库运行时，关闭模型与主控后可零依赖独立运行。
- **7 角色协作内核与权限沙箱（B2）**：覆盖 `controller` 与 `probe` / `build` / `schedule` / `execute` / `clean` / `inspect` 六个专职角色，落实路径读写沙箱、设计者独占提示词编辑与在途版本固化、判断（`decision`/`basis`）与显式派单解耦、以及带回归门禁的基础/组合模板库。
- **采集、调度、清洗与独立体检（B3–B4）**：支持游标串行链（含重复游标有界停止）、独立页码并发、幂等展开与多处发现关系、超时重试恢复、四类字段缺失分类（`source_empty`/`detail_missing`/`path_unmatched`/`transform_failed`）、快照/窗口覆盖率核对、历史基线对比与单条记录原始溯源。
- **B 阶段交付边界（B5）**：版本切换/回退不影响在途批次；日常运行告警仅阻断放行并保留证据，绝不自动唤起 Agent；仅由人工发起修正关联历史批次生成候选修订版。

## 快速开始

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 运行 A01–A20 全量本地验收测试（含模拟 HTTP 测试站与独立 CLI 实测）
python scripts/run_acceptance.py

# 3. 启动平台控制台与内置模拟站（默认仅监听本机 http://127.0.0.1:8765/）
python scripts/start_server.py --host 127.0.0.1 --port 8765 --with-mock

# 如需对外网/局域网暴露，建议同时设置 API Token 鉴权
# python scripts/start_server.py --host 0.0.0.0 --port 8765 --auth-token "<your-token>"
# 或通过环境变量 PDL_API_TOKEN 注入
```

## 测试与开发检查

```bash
# 仅使用标准库运行全量单元测试（无需额外安装 pytest）
# PowerShell:
$env:PYTHONPATH="src"; python -m unittest discover -s tests -p "test_*.py" -v
# Bash:
PYTHONPATH=src python -m unittest discover -s tests -p "test_*.py" -v

# 安装开发依赖与可编辑包（包含 pytest / ruff）
pip install -r requirements-dev.txt
pip install -e .
pytest -q
ruff check src tests
```

## 环境与目录说明

- **Windows 终端编码**：仓库源码、JSON 与 Markdown 文档统一使用 UTF-8（LF）。如在默认 GBK 终端查看中文输出出现乱码，请先执行 `chcp 65001` 并设置 `$env:PYTHONUTF8=1`。
- **提示词权威位置**：根目录 `agents/{role}/system_prompt.md` 为运行时唯一权威来源；`docs/design/` 下的交接包仅作为只读归档参考。

## 模型渠道配置

进行真实 LLM Agent 协作测试时，请配置 `config/agents/llm.yaml`（参考 `config/agents/llm.example.yaml`），或启动控制台后在 **Agent 配置与模板库** 页面填写 7 个角色的 `base_url`、`api_key`、`model`（以及可选 `reasoning_effort`）。

## 文档索引

- [架构与模块说明](docs/development/01-architecture.md)
- [模型渠道配置与云端部署说明](docs/development/02-llm-and-deployment.md)
- [运行产物目录与排障指南](docs/development/03-runtime-artifacts-and-troubleshooting.md)
