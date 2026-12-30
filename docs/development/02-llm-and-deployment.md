# 模型渠道配置与云端部署说明

## 1. Agent 模型渠道配置文件

进行真实 Agent 协作测试前，请编辑项目根目录下的配置文件：

- **实际生效文件**：`config/agents/llm.yaml`（已加入 `.gitignore`，不会提交密钥）
- **结构模板文件**：`config/agents/llm.example.yaml`

也可以在平台启动后，打开 Web 控制台的 **Agent 配置** 页面在线填写并校验（页面会对 `api_key` 脱敏展示，密钥不会写入提示词或流程包）。

每个 Agent 角色（共 7 个：`controller`、`probe`、`build`、`schedule`、`execute`、`clean`、`inspect`）都需要配置：

```yaml
agents:
  controller:
    base_url: "https://your-openai-compatible-endpoint/v1"
    api_key: "sk-..."            # 或使用 api_key_env: "CONTROLLER_API_KEY"
    model: "gpt-4.1"             # 主控建议使用前沿推理模型
    reasoning_effort: "high"     # 可选，不填则请求时省略
  probe:
    base_url: "https://your-openai-compatible-endpoint/v1"
    api_key: "sk-..."
    model: "deepseek-chat"
  # 其余 build / schedule / execute / clean / inspect 结构相同
```

> 说明：删除任一角色的必填项（`base_url`、`api_key`、`model`）时，配置校验会明确指出缺失的角色与字段；已发布的流程包继续独立运行，不受影响。

## 2. 本地启动与验证

```bash
# 安装轻量依赖（仅 PyYAML、requests；浏览器探测按需安装 playwright）
pip install -r requirements.txt

# 运行完整 A01–A20 自动化验收套件（纯本地模拟站，无需线上模型密钥）
python scripts/run_acceptance.py

# 启动平台 Web 控制台与 API 服务（默认 0.0.0.0:8765）
python scripts/start_server.py --host 0.0.0.0 --port 8765
```

## 3. 独立命令行运行单个流程包

```bash
# 从任意干净目录运行导出后的流程包（关闭模型与主控）
./bin/flow run --config config/local.example.json --output ./runs

# 离线重放（零站点请求）
./bin/flow replay --input ./runs/<run_id> --output ./checks
```

## 4. 云端部署步骤（Linux 云主机）

```bash
git clone https://github.com/RDSFX/plain-data-layer.git
cd plain-data-layer
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config/agents/llm.example.yaml config/agents/llm.yaml
# 填入各 Agent 的 base_url / api_key / model
python scripts/run_acceptance.py
nohup python scripts/start_server.py --host 0.0.0.0 --port 8765 > data/server.log 2>&1 &
```
