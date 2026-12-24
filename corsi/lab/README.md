# RSI Lab 网页端

RSI Lab 是 CO-RSI 的独立网页界面，用于选择模板、配置和启动实验、查看归档、比较结果及恢复运行。默认在本机回环地址使用。

## 交互助手（ACP `/api/interactive/*`）

独立版直接通过 `LabInteractiveController`（复用 `InteractiveHost`）暴露统一 ACP 交互接口，不再依赖独立 `agent_service` / `corsi-lab-agent` 进程：

- `GET /api/interactive/status`：查询当前会话状态、繁忙标记、已绑定配方摘要与事件游标。
- `POST /api/interactive/start`：启动内置零 `openjiuwen` 依赖的 LiteAgent ACP 会话或外部 ACP 命令。
- `POST /api/interactive/turn`：发送对话轮次（并发请求返回 HTTP 409）。
- `POST /api/interactive/switch`：热切换外部 ACP Harness。
- `GET/POST /api/interactive/recipe`：读写工作区内 `recipe.yaml`（`expected_sha256` CAS 防覆盖，冲突返回 HTTP 409）。
- `GET /api/interactive/records`：分页读取工作区内运行归档（拒绝越界路径，返回 HTTP 400）。
- `POST /api/interactive/close`：关闭当前 ACP 会话。

## 快速启动

```sh
python -m corsi.lab.server --root /absolute/path/to/co-rsi --port 8080
```

| 参数 | 默认值 | 用途 |
| --- | --- | --- |
| `--root` | 当前目录 | CO-RSI 工作区及其 `local_runs/` |
| `--port` | `8080` | 浏览器访问端口 |

## 源码职责

| 路径 | 职责 |
| --- | --- |
| `static/` | 唯一页面、样式与 `/api/interactive/*` 前端交互代码 |
| `tools/` | 独立版与 WorkSwarm 插件共用的 API、实验管理与归档读取 |
| `interactive.py` | 复用 `InteractiveHost` 的会话控制器与 CAS 同步门面 |
| `server.py`、`http.py` | 本地 HTTP 与静态资源入口 |
| `harnesses.py` | Harness 注册与镜像检测 |
