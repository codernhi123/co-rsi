# RSI Lab 网页端

RSI Lab 是 CO-RSI 的独立网页界面，用于通过 Agent 首页规划实验、选择模板、配置和启动实验、查看归档、比较结果及恢复运行。默认在本机回环地址使用，并与 WorkSwarm 插件共用同一套前端基线与 `/api/experiment-assistant` 业务契约。

## 交互助手（统一 `/api/experiment-assistant` + ACP 规划驱动）

- 独立版与 WorkSwarm 插件共用 `corsi/lab/static/` 前端（`agent-view.{js,css}` + `agent.js` + `assistant-store.js`）与 `corsi/lab/tools/rsi_lab_experiment_assistant.py` 领域编排层（零 `import corsi`）。
- 独立版通过单进程 `AcpPlannerDriver`（复用 `InteractiveHost` + 受限 `planner_mcp.py`，零 `openjiuwen` 依赖，无需端口 8081 守护进程）提供 `/api/experiment-assistant` 与 SSE `/api/experiment-assistant/stream`。
- WorkSwarm 插件在 Gateway 侧复用宿主原生 `NativeSessions` 与 `rsi_lab_native.cjs` 对接同一 `/api/experiment-assistant` 契约，不嵌套启动 LiteAgent ACP。
- 独立版 SSE 和桌面 RPC 轮询均按 `after_seq` 读取事件。`stream.incremental` 为真时，前端按 `field`、`offset` 和 `delta` 合并正文及思考摘要，偏移按 Unicode 码点计算。工具切换可以将偏移重置为零。省略游标的客户端继续接收完整快照。
- 桌面端按 Gateway 连接身份保存已成功连接的项目。打开「对话历史」可跨项目查找该用户的对话，未提供身份时只列出当前工作区。桌面工具步骤仅显示本轮调用次数。
- 独立版和 WorkSwarm 插件启用助手后，均可从新建页（`#/new`）的浮窗进入 `#/agent`。两端通过 `assistant-store.js` 共享当前任务和方案。独立版的 JiuwenSwarm 和 LiteAgent 会话可以在实验启动后继续问答。自然语言追问调用规划模型，点击「刷新进度」只读取实验记录。助手收到数据集划分及最近评测批次，可按需查询状态、指标与脱敏日志片段。独立版通过 SSE 推送回复，连接中断后改用轮询。助手查询绑定实验时，从 Lab 主进程读取运行状态。点击「停止生成」只取消本轮回复。助手提出的操作须由用户确认。
- 独立版的 LiteAgent 和 JiuwenSwarm 使用用户在「环境配置 → 模型管理」中保存的模型连接。规划助手、Target 和 Worker 可以分别选择连接。网页端不会自动使用启动终端或仓库 `.env` 中的模型配置。
- 独立版在回复结束后可通过 `POST /api/assistant/switch` 切换已接入的规划助手或模型连接。会话 ID、草稿与审批保留，下一轮传入经过脱敏的配置、运行状态和最近三轮对话摘要。重启后，Lab 通过 ACP `session/load` 为 LiteAgent 恢复最近的用户与助手消息。
- 助手用 `check_case` 按当前对话轮次和已登记模板查询缺少的镜像、依赖与环境变量名。标准配方的审批摘要在独立框架进程中通过 `build_plan` 编译，保留八项计划信息。专用 CANNBench 运行器和缺少计划编译器的旧框架沿用原有预览校验。
- 实验助手的审阅版本保存在任务目录的 `draft.yaml`。新草稿保留一份 `previous.yaml`，撤回请求通过 `POST /api/assistant/drafts/undo` 传入任务 ID、版本和 `base_sha256`。运行已绑定时禁止编辑。
- 首页与浮窗共享 `action_proposal`。用户点击后通过 `POST /api/assistant/proposals/{proposal_id}/approve` 或 `/reject` 决定是否执行。旧的助手 `action=start` 请求会被拒绝。宿主机外部 CLI 计费确认要求 `host_auth_ack` 为布尔真值。
- 服务在派发期间中断时，重新打开会话会核对已保存的派发回执或匹配的启动作业。缺少证据时卡片提示先检查实验状态，不会重放已审批的操作。
- 确认卡的执行回执表示运行入口已接收操作。最终状态来自运行记录。停止和恢复在提案、审批时都检查可用性。同名作业重新启动后，原卡失效。归档已有 `evaluation_incomplete` 终态的冻结评测会复用原报告，Lab 阻止原目录恢复并提示新建实验。尚未写入终态的中断可按运行详情申请恢复。可用 `tests/system_tests/plugins/rsi_lab/test_standalone.py` 的 `test_assistant_approves_local_evaluation_and_reopens_archive` 在临时目录验证两种情况。
- Agent 对话和实验详情共用阶段、评测进度和事件说明。仅评测时显示数据准备、版本初始化和最终评测。演进时保留按轮次查看算子与执行器的入口。运行摘要展示最近事件和已回传的用量。ACP 工具活动只记录类别与执行状态，旧归档按已有记录显示。
- 独立版未指定规划助手时，优先使用已接入且就绪的 JiuwenSwarm，其他情况下使用内置 LiteAgent。规划助手与实验的 Target、Worker 独立选择。[环境配置与快捷模板](../../docs/zh/how-to/setup/run-in-browser.md)
- 首页 SearchQA 快捷方案使用一个 GEPA 周期，默认小样本最多优化两轮。`loop.max_attempts` 仍为 100。直接使用原始配方或打开已有归档时沿用各自的配置。

## 外部 IDE 的 MCP 提案

`corsi mcp serve` 与独立版 Lab 共用当前用户的项目登记和审批库。请将两端指向同一个项目和 `CORSI_HOME`。桌面插件的会话仍由 Gateway 身份隔离。外部 MCP 连接没有审批工具。

| 工具 | 行为 |
| --- | --- |
| `run_prepare(path, destination)` | 只读预检，返回八项计划与 `recipe_sha256`。`--smoke-max-attempts` 仅用于提醒。 |
| `run_start(path, destination)` | 为同一项目的源 YAML 创建 `pending` 卡，返回 `run_id`、`proposal_id` 和 `review_route`。两项工具可传 `expected_sha256` 校验原文件。 |
| `run_stop(run_id)`、`run_resume(run_id)` | 在原对话申请停止或恢复，由 Lab 审批时复核作业和运行状态。 |
| `run_status(run_id)` | 查询最近的提案状态、已登记的作业状态和脱敏日志。提供旧版运行目录时仅查旧回执，无法核实的旧进程显示为未知。 |

启动时使用实验名或 `local_runs/<实验名>`，Lab 接收的作业使用前端归档目录，`run_status` 返回实际位置。审批前不创建运行目录。Agent 配方准备到 `<实验名>/experiment/`，Workspace 配方准备到 `<实验名>/run/`。Workspace 快照使用 `prepare --recipe-base-dir` 保留源文件所在目录作为相对路径基准。MCP 断开不会回收实验进程。旧版直接执行参数已停用，审批与计费确认只能在网页上提交。

## 快速启动

在仓库根目录运行以下命令，浏览器打开 `http://127.0.0.1:8080/`。

```sh
uv run corsi-lab
```

| 参数 | 默认值 | 用途 |
| --- | --- | --- |
| `--root` | 从当前目录进入 | 显式指定时只展示该工作区，省略时允许在已登记项目间切换 |
| `--port` | `8080` | 浏览器访问端口 |
| `--no-agent` | 否 | 显式禁用实验助手（空路由默认进 `#/runs`） |
| `--agent-command` | 空 | 为 `codex` 规划后端指定外部 ACP 命令覆盖 |

独立版默认在 `~/.corsi/` 保存 `config/`、项目清单 `workspaces.json` 和对话库 `assistant.sqlite`。可将 `CORSI_HOME` 设置为其他绝对路径。首次使用请重新保存连接，旧项目配置保留在原位置。点击「对话历史」按实验或时间查找会话。删除对话保留实验归档。原规划文件被清理后，仍可阅读已保存的历史。

「新建对话」从空白会话开始。提问和生成草稿均不创建实验。成功启动后，对话通过实验名关联运行。展开某个实验，点击「另开对话」可独立查询同一份运行记录和报告。各条对话的消息和确认卡相互独立。

Lab 的新实验统一写入 `~/.corsi/runs/`，支持 `CORSI_HOME` 覆盖。显式 `--root` 和桌面宿主在归档目录的 `.hosts/<目录标识>/` 下隔离同名实验。旧实验保留在各自的 `local_runs/`，仍可从原目录读取。

## 源码职责

| 路径 | 职责 |
| --- | --- |
| `static/` | 唯一页面、样式、共享 `assistant-store.js`、`agent-view.{js,css}` 与插件小蜜蜂入口 |
| `tools/` | 独立版与 WorkSwarm 插件共用的 API、实验助手编排、实验管理与归档读取 |
| `acp_planner.py` | 复用 `InteractiveHost` 的单进程 ACP 规划驱动与 SSE 事件映射 |
| `planner_mcp.py` | 规划和查询工具由同一 FastMCP stdio 服务提供。`submit_plan` 提交本轮草案，`inspect_run` 查询绑定实验，`propose_control` 记录待确认操作 |
| `planner_context.py` | 筛选运行指标、近期事件和脱敏日志片段 |
| `skills/corsi-lab/SKILL.md` | JiuwenSwarm 和 LiteAgent 共用的实验助手说明 |
| `server.py`、`http.py` | 本地 HTTP、SSE 与静态资源入口 |
| `harnesses.py` | Harness 注册与本地 ACP 命令检测 |
