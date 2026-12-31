# 运行产物目录与排障指南

## 1. 运行产物目录说明

以下目录存放运行时状态、工作产物或本地密钥，均已加入 `.gitignore`（或不应提交到 Git）：

| 路径 | 用途 | 清理建议 |
| --- | --- | --- |
| `data/state.json` | 平台状态本地镜像（PG 不可用时作为主存储；采用原子写） | 勿随意删除，删除会重置本地数据源/批次/调度记录 |
| `data/runs/<run_id>/` | 每次采集/重放的独立批次产物（`run.json`、`raw/`、`clean.jsonl`、`quality.json` 等） | 可按时间清理旧批次 |
| `data/packages/` | 已注册流程包版本副本 | 仅清理确认不再引用的历史版本 |
| `data/exports/` | 导出的流程包 `.zip` | 可随时清理 |
| `data/postgres/` | `docker-compose.yml` 挂载的 PostgreSQL 数据卷 | 勿在容器运行时手动删除 |
| `agents/<role>/work/tkt_*` | 各 Agent 角色工单执行期间生成的临时工作目录与证据 | 可定期清理已完成历史工单 |
| `config/agents/llm.yaml` | 本地 LLM 渠道密钥配置 | 参考 `llm.example.yaml` 维护，切勿提交 |
| `config/database.yaml` | 本地 PostgreSQL 连接配置 | 参考 `database.example.yaml` 维护，切勿提交 |

## 2. 常见故障排查

### 2.1 PostgreSQL 连接失败或静默降级
- 调用 `GET /api/db/status` 查看 `backend`（`postgresql` 或 `json_fallback`）与 `last_error` 字段。
- 平台在 PG 连接或写入失败时会记录 `WARNING` 日志并更新 `last_error`，同时自动回退到 `data/state.json` 保持可用。
- 使用 `docker compose up -d` 启动本地 PG 时，端口默认仅绑定 `127.0.0.1:${PDL_PG_PORT:-5432}`，密码可通过环境变量 `PDL_PG_PASSWORD` 覆盖。

### 2.2 定时任务失败或未按预期触发
- 调度器在独立线程池中执行任务，并对同一 `schedule_id` 进行并发去重，慢任务不会阻塞其他到期任务。
- 触发前会先推进 `next_run_at`，即使 `run_source` 抛异常也不会每 20 秒重复触发。
- 查看 `GET /api/schedules` 返回条目的 `last_exit_code`（异常为 `3`）、`last_run_at` 和 `last_error` 定位失败原因。

### 2.3 API 鉴权（401 Unauthorized）
- `scripts/start_server.py` 默认仅监听 `127.0.0.1:8765`。
- 启用 `--auth-token` 或环境变量 `PDL_API_TOKEN` 后，除 `/`, `/index.html`, `/assets/*`, `/api/health` 外，其余接口**仅接受请求头鉴权**（严禁在 URL 查询参数中传递 token，防止泄露至日志或浏览器历史）：
  - 请求头 `Authorization: Bearer <token>`
  - 请求头 `X-API-Token: <token>`
- 控制台前端对常规 API、SSE 实时流（`fetch` + `ReadableStream`）和导出下载（`fetch` + `Blob`）均统一通过 `Authorization: Bearer` 传参；遇到 `401` 会自动弹出令牌输入框。

### 2.4 Windows 终端中文乱码
- PowerShell 执行中文输出命令前建议运行：
  ```powershell
  chcp 65001
  $env:PYTHONUTF8 = "1"
  ```

### 2.5 历史一次性脚本
- 早期用于生成初始模板的一次性脚本（`add_probe_templates_from_examples.py`、`add_sync_templates_a1_a4.py`、`init_agents_and_templates.py`）已删除；模板已落盘在 `agents/*/templates/` 中，日常维护无需再次运行这些脚本。
