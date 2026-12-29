---
id: S-32-experiment-assistant
title: RSI Lab 自然语言实验助手契约
type: S
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules:
- rsi-lab
files:
- corsi/lab/harnesses.py
- plugins/rsi-lab/extension.py
- plugins/rsi-lab/tools/rsi_lab_native.py
- plugins/rsi-lab/tools/rsi_lab_native.cjs
- corsi/lab/acp_planner.py
- corsi/lab/planner_mcp.py
- corsi/lab/tools/rsi_lab_experiment_assistant.py
- corsi/lab/static/assistant-store.js
- corsi/lab/static/agent-view.js
- corsi/lab/static/agent.js
- corsi/lab/static/experiment-assistant.js
updated: '2026-12-26'
---


# RSI Lab 自然语言实验助手契约

> [!NOTE]
> **2026-12-25 架构收敛更新**：独立版 `corsi-lab` 与 WorkSwarm 插件已统一以原独立版 Agent 首页（`agent-view.{js,css}` + `agent.js` + `assistant-store.js`）为唯一前端基线，并通过共享 `/api/experiment-assistant`（独立版附带 SSE `/api/experiment-assistant/stream`）驱动。新建页悬浮小蜜蜂入口在启用助手的独立版和 WorkSwarm 插件 `#/new` 显示，并与 `#/agent` 共享 `assistant-store.js`。独立版由单进程 `AcpPlannerDriver`（复用 `InteractiveHost` + 只读 `planner_mcp.py`，零 `openjiuwen`，支持 `--no-agent` / `--agent-command`）托管；WorkSwarm 插件在 Gateway 侧复用 `NativeSessions` 与 `rsi_lab_native.cjs`（零 `import corsi`）绑定宿主持久会话。已移除平行 `/api/interactive/*` 壳与 `rsi_lab_native_interactive.py`。

独立网页启用助手时，空路由进入 Agent 首页；`#/agent/<任务 ID>` 仅在已连接的工作区读取任务。独立版 `--no-agent` 和插件默认进入工作台。`#/`、`#/lab`、历史详情与比较链接继续生效。

首页案例通过当前模板清单核对需求，不用示例数据代替正式运行。助手与新建实验页共用规划接口及按工作区保存的最近任务 ID；独立版把规划请求与回复保存在工作区的任务记录中，本地帮助和进度回复仅保留在页面内存。自然语言修改不能自动启动实验。确认按钮绑定用户看到的方案版本，进入详情使用启动回执中的运行名。状态与用量只来自 Lab 的运行视图；停止和恢复分别按可用性二次确认，暂停请求不得转换为停止。

独立版和 WorkSwarm 插件在 `#/new` 启用助手时保留可拖动的蜜蜂入口，初始位于页内右下角，后续在同一浏览器保存位置。独立版用同一个输入框提交需求和修改意见。单击打开任务需求与方案确认窗口，并与 `#/agent` 共享 `assistant-store.js`。

插件通过已有 WorkSwarm 会话桥启动规划任务，独立版使用本地 Agent 服务。均提供注册模板清单、corsi-experiment 及其技能依赖。任务目录接收结构化方案或澄清问题。通过校验的方案展示任务模板、优化对象、方法、轮数、划分、预算和 YAML 等已有信息。

规划阶段生成预览，确认动作使用同一份方案，并检查模板和运行配置变化。运行沿用既有 Experiment 或 Recipe 入口及实验详情。重复确认返回同一运行标识。方案保存在平台自己的 RSI Lab 状态目录，重新打开窗口可读回最近一次状态。

方案生成后，用户在原窗口提交修改意见。插件复用原 WorkSwarm 项目、会话和工作区，按版本读取新方案。生成中暂停确认，成功后只能确认最新版本。尚未进行过修改的方案继续兼容仅传任务 ID 的确认请求。

## 连接与角色

独立版面向本机单用户，`#/settings/harness` 管理当前工作区的 Harness。支持目录、用户接入记录和实际角色绑定分离：探测成功不等于授权接入。只有内置 LiteAgent 预接入；外部后端需在配置页明确接入。注册表独立于模型密钥，保存于 `local_runs/.rsi_lab/harnesses.json`，按版本原子更新。已有模型连接不隐式授权外部后端。

选择器取已接入、角色依赖可用、模板支持三者交集。独立版由 Lab 管理 ACP 规划会话，实验能力按执行镜像分别检查；检查不发起模型调用，不把 CLI 或 SDK 当作 Docker 环境。单工作区每种后端绑定一个环境，复用本机已有运行环境，不接受网页传入的任意安装命令。未接入时保留需求，引导用户接入后主动继续。断开不卸载依赖、不改写历史或重放请求；变更后的新提交与启动重新校验，已有运行按原记录恢复。插件继续由宿主管理会话。

`#/settings` 从 `GET /api/bootstrap` 的 `model_config` 读取连接与角色默认值。`POST /api/settings` 提交 `model_config`，包含 `profiles`、`default_id`、`roles`、`revision`。密钥仅在新建或更新时提交，返回值仅含 `has_key`。服务地址改变不可复用旧密钥。版本冲突时拒绝覆盖。未创建多连接配置的工作区继续支持原有 `model.env` 与仓库环境。

独立版首次规划可指定 `planner_profile`，原生会话固定连接版本；外部 CLI 使用自身认证。实验助手的 `role` 操作需携带 `id`、`revision`、`role`、`backend`、`profile`。连接按本次选择、角色默认、Harness 默认、共享默认的顺序解析。变更成功重新生成预览并递增版本，失败保留原方案。启动前校验方案版本、连接与接入修订、模板与预览一致性。冻结评估没有 Worker，产物模板不提供 Target Agent 切换。

## 原生会话与方案确认

原生项目与 `persist_session` 会话由 ApplicationPluginServices 注入的 Agent 客户端创建，使用当前连接的原生用户身份。SDK 返回的 project_id/session_id 是插件回执，任务可从桌面原生项目/会话列表查阅。创建失败不发送聊天；重复操作和修订复用原生 ID。聊天、审批、取消和续接保留公开 Gateway 通道，插件不复制宿主任务服务、不直接写会话数据库。缺少 SDK 服务时明确失败。

插件在创建项目后保存 `project_id`，用稳定的 `create_token` 请求持久会话，再保存 `session_id`。会话创建失败时保留已有项目回执。同一用户重新准备时沿用原项目，其他用户不得复用该回执。用户确认的方案版本通过既有生成与启动入口交给 [作业控制](S-33-run-control.md)，会话 ID 可定位规划对话，运行名可定位作业和归档。宿主 SDK、回执及卸载边界见 [原生会话设计](../designs/D-20261123-rsi-lab/design.md)。


在助手可用的工作区，#/agent/run/<运行名> 直接连接当前运行，支持实验详情与助手双向切换。查询、停止和恢复均绑定该工作区和运行名。分支可以没有规划任务 ID，打开分支不会创建规划任务，也不覆盖原助手任务的记忆。原有 #/agent/<任务 ID> 继续重连规划会话。

## 独立单进程 ACP 规划器

独立版不再启动独立 Agent 守护进程，也无需 `agent_client.py`、`tasks.sqlite3`、bearer token 或 `openjiuwen`。服务端在单进程内通过 `corsi/lab/acp_planner.py` 的 `AcpPlannerDriver` 复用 `InteractiveHost` 与只读 `corsi/lab/planner_mcp.py` 注入同一实验规划契约，浏览器仅访问同源 Lab Web 服务。

`/api/meta` 的 `capabilities.planners` 公布默认后端及可用性，不代表已通过模型认证。主页与浮窗的首条规划请求共用 `planner_runtime`、`planner_profile` 和 `planner_model`。本次手动选择优先于角色配置。两者都未指定时，自动选择已接入且就绪的 JiuwenSwarm，否则使用 LiteAgent。接入状态变化时只重新计算未绑定会话的自动选择。修订沿用任务的后端、连接和模型覆盖值。独立版仅挂载 `corsi-lab-planner` 只读 MCP，注册 `read_skill`、`list_templates`、`inspect_template`、`check_plan` 四个只读工具；权限处理器采用 fail-closed 策略拒绝所有权限请求，不授予启动或任意写入/命令工具。模型输出的结构化 JSON 方案由宿主解析并写入版本文件。普通问答通过当次会话回执返回，保留已确认的方案，不写入新的方案文件。

独立版通过 `GET /api/experiment-assistant/stream`（SSE）实时推送脱敏后的步骤轨迹（`steps`）、思考摘要（`reasoning`）与自然语言正文（`text`），并在浏览器消息流内联折叠展示；浏览器不接收模型密钥或原始工具入参，非独立宿主自动回退轮询。

`codex` 使用 CLI 自身认证与模型，显式 `--agent-command` 保留覆盖语义；数据集代码接入仅在无 `AcpPlannerDriver` 且存在 `codex` 运行时时开放。已指定或已绑定的后端不可用时明确失败，不切换提供方。首页快捷卡片根据已注册模板直接生成预览，首次自然语言修订才启动规划会话。SearchQA 快捷卡片按 Lab 的 `config/shortcuts.yaml` 设置一个训练周期，原始配方和已有运行保持不变。实验启动仍需显式确认。规划选择与实验 Worker、Target 无关。

任务目录的 `agent-session.json` 保存规划回执、步骤与流式摘要，不覆盖 `native-session.json`。插件与独立版的旧会话只能回原入口续接。内存会话池按 LRU 上限管理并在取消时丢弃会话。

进程重启后，遗留的 `planning` 状态任务会在读取（`GET` / SSE）时被标记为 `failed`，不自动重新调用 LLM；用户核对后可显式发起新任务。旧 WorkSwarm 原生会话不迁移。

最近一次修订：2026-12-26。
