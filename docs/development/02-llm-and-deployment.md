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
# 安装轻量依赖（仅 PyYAML、psycopg；浏览器探测按需安装 playwright）
pip install -r requirements.txt

# 运行完整 A01–A20 自动化验收套件（纯本地模拟站，无需线上模型密钥）
python scripts/run_acceptance.py

# 启动平台 Web 控制台与 API 服务（默认仅本机监听 127.0.0.1:8765）
python scripts/start_server.py --host 127.0.0.1 --port 8765

# 如需绑定非回环地址对外访问，请同时配置 --auth-token 或环境变量 PDL_API_TOKEN
python scripts/start_server.py --host 0.0.0.0 --port 8765 --auth-token "<your-token>"
```

## 3. 独立命令行运行单个流程包

```bash
# 从任意干净目录运行导出后的流程包（关闭模型与主控）
./bin/flow run --config config/local.example.json --output ./runs

# 离线重放（零站点请求）
./bin/flow replay --input ./runs/<run_id> --output ./checks
```

## 4. 云端部署说明（已部署于 Debian 13 云主机）

- **控制台地址**：`http://35.206.197.219:8765/`
- **健康检查**：`http://35.206.197.219:8765/api/health`
- **部署路径**：`/opt/plain-data-layer`
- **系统服务**：`plain-data-layer.service`（systemd 常驻，自动重启）
- **防火墙状态**：主机 `iptables INPUT` 默认策略为 `ACCEPT`，云服务商安全组已放行 8765 端口

常用运维命令：

```bash
# 查看服务状态与日志
systemctl status plain-data-layer.service
journalctl -u plain-data-layer.service -n 50 --no-pager

# 更新代码并重启
cd /opt/plain-data-layer && git pull origin main && systemctl restart plain-data-layer.service

# 在云端执行 A01–A20 全量验收
cd /opt/plain-data-layer && python3 scripts/run_acceptance.py

# 在云端执行 7 角色真实模型渠道 + 真实招聘站联调
cd /opt/plain-data-layer && python3 scripts/live_agents_check.py
```
