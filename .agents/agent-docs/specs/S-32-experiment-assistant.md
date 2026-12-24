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
- corsi/lab/static/agent.js
updated: '2026-12-24'
---


# RSI Lab 自然语言实验助手契约

> [!NOTE]
> **2026-12-24 架构收敛更新**：独立版 `corsi-lab` 与 WorkSwarm 插件已统一为同一套 `/api/interactive/{status,start,turn,switch,recipe,records,close}` 契约。独立版由单进程 `LabInteractiveController`（复用 `InteractiveHost`）托管内置 LiteAgent ACP 或外部 ACP 子进程，不再依赖独立 `agent_service` / `corsi-lab-agent` 或 `--no-agent`；WorkSwarm 插件通过 `plugins/rsi-lab/tools/rsi_lab_native_interactive.py` 绑定宿主原生 JiuwenSwarm 会话（零 `import corsi`，不支持切换外部 ACP 命令），`host-bridge.js` 透传 `body.http_status` 以保留 `409`/`400` 语义。已移除旧 `rsi_lab_experiment_assistant.py` 与 `agent-view.{js,css}`。

独立网页启用助手时，空路由进入 Agent 首页；`#/agent/<任务 ID>` 仅在已连接的工作区读取任务。独立版 `--no-agent` 和插件默认进入工作台。`#/`、`#/lab`、历史详情与比较链接继续生效。

首页案例通过当前模板清单核对需求，不用示例数据代替正式运行。助手与新建实验页共用规划接口及按工作区保存的最近任务 ID；对话正文只保留在当前页面内存。自然语言修改不能自动启动实验。确认按钮绑定用户看到的方案版本，进入详情使用启动回执中的运行名。状态与用量只来自 Lab 的运行视图；停止和恢复分别按可用性二次确认，暂停请求不得转换为停止。

启用助手时，新建实验页保留可拖动的 WorkSwarm 蜜蜂入口，初始位于页内右下角。后续在同一浏览器保存位置。单击打开任务需求与方案确认窗口。

插件通过已有 WorkSwarm 会话桥启动规划任务，独立版使用本地 Agent 服务。均提供注册模板清单、corsi-experiment 及其技能依赖。任务目录接收结构化方案或澄清问题。通过校验的方案展示任务模板、优化对象、方法、轮数、划分、预算和 YAML 等已有信息。

规划阶段生成预览，确认动作使用同一份方案，并检查模板和运行配置变化。运行沿用既有 Experiment 或 Recipe 入口及实验详情。重复确认返回同一运行标识。方案保存在平台自己的 RSI Lab 状态目录，重新打开窗口可读回最近一次状态。

方案生成后，用户在原窗口提交修改意见。插件复用原 WorkSwarm 项目、会话和工作区，按版本读取新方案。生成中暂停确认，成功后只能确认最新版本。尚未进行过修改的方案继续兼容仅传任务 ID 的确认请求。

## 连接与角色

独立版面向本机单用户，`#/settings/harness` 管理当前工作区的 Harness。支持目录、用户接入记录和实际角色绑定分离：探测成功不等于授权接入。只有内置 LiteAgent 预接入；外部后端需在配置页明确接入。注册表独立于模型密钥，保存于 `local_runs/.rsi_lab/harnesses.json`，按版本原子更新。已有模型连接不隐式授权外部后端。

选择器取已接入、角色依赖可用、模板支持三者交集。规划能力来自独立 Agent 进程，实验能力按执行镜像分别检查；检查不发起模型调用，不把 CLI 或 SDK 当作 Docker 环境。单工作区每种后端绑定一个环境，复用本机已有运行环境，不接受网页传入的任意安装命令。未接入时保留需求，引导用户接入后主动继续。断开不卸载依赖、不改写历史或重放请求；变更后的新提交与启动重新校验，已有运行按原记录恢复。插件继续由宿主管理会话。

`#/settings` 从 `GET /api/bootstrap` 的 `model_config` 读取连接与角色默认值。`POST /api/settings` 提交 `model_config`，包含 `profiles`、`default_id`、`roles`、`revision`。密钥仅在新建或更新时提交，返回值仅含 `has_key`。服务地址改变不可复用旧密钥。版本冲突时拒绝覆盖。未创建多连接配置的工作区继续支持原有 `model.env` 与仓库环境。

独立版首次规划可指定 `planner_profile`，原生会话固定连接版本；外部 CLI 使用自身认证。实验助手的 `role` 操作需携带 `id`、`revision`、`role`、`backend`、`profile`。连接按本次选择、角色默认、Harness 默认、共享默认的顺序解析。变更成功重新生成预览并递增版本，失败保留原方案。启动前校验方案版本、连接与接入修订、模板与预览一致性。冻结评估没有 Worker，产物模板不提供 Target Agent 切换。

## 原生会话与方案确认

原生项目与 `persist_session` 会话由 ApplicationPluginServices 注入的 Agent 客户端创建，使用当前连接的原生用户身份。SDK 返回的 project_id/session_id 是插件回执，任务可从桌面原生项目/会话列表查阅。创建失败不发送聊天；重复操作和修订复用原生 ID。聊天、审批、取消和续接保留公开 Gateway 通道，插件不复制宿主任务服务、不直接写会话数据库。缺少 SDK 服务时明确失败。

插件在创建项目后保存 `project_id`，用稳定的 `create_token` 请求持久会话，再保存 `session_id`。会话创建失败时保留已有项目回执。同一用户重新准备时沿用原项目，其他用户不得复用该回执。用户确认的方案版本通过既有生成与启动入口交给 [作业控制](S-33-run-control.md)，会话 ID 可定位规划对话，运行名可定位作业和归档。宿主 SDK、回执及卸载边界见 [原生会话设计](../designs/D-20261123-rsi-lab/design.md)。


在助手可用的工作区，#/agent/run/<运行名> 直接连接当前运行，支持实验详情与助手双向切换。查询、停止和恢复均绑定该工作区和运行名。分支可以没有规划任务 ID，打开分支不会创建规划任务，也不覆盖原助手任务的记忆。原有 #/agent/<任务 ID> 继续重连规划会话。

## 独立 Agent 服务


独立版通过 `corsi/lab/agent_client.py` 注入同一规划与数据集流程，调用本地持久化服务，不回退到宿主 Gateway。服务只监听回环地址，内部请求使用状态目录的 bearer token；浏览器只访问 Lab Web 服务。

`/api/meta` 的 `capabilities.planners` 公布默认后端及可用性，不代表已通过模型认证。新规划通过 `planner_runtime`、`planner_model` 指定后端与可选模型名，修订不得换后端或覆盖值。默认 `liteagent` 使用 openJiuwen 模型工具循环，只注册 `read_skill`、`list_templates`、`inspect_template`、`check_plan`；可选 `jiuwenswarm` 与其共用 Lab 模型配置。二者可在回答末尾附带结构化 JSON 方案或直接输出 JSON，由宿主解析并写入版本文件，不授予启动或任意命令工具。独立版通过 `/task/stream` 与 `/api/experiment-assistant/stream`（SSE）实时推送脱敏后的步骤轨迹（`steps`）、思考摘要（`reasoning`）与自然语言正文（`text`），并在浏览器消息流内联折叠展示；浏览器不接收模型密钥或原始工具入参，非独立宿主自动回退轮询。

`codex` 使用 CLI 自身认证与模型，旧 CLI 会话、显式命令覆盖和数据集代码接入保留 CLI 语义。后端不可用时明确失败，不切换提供方。规划会调用模型；实验启动仍需显式确认。规划选择与实验 Worker、Target 无关。

`agent-service/tasks.sqlite3` 保存请求、状态、后端绑定与会话，任务目录的 `agent-session.json` 保存对应回执；不覆盖 `native-session.json`。插件与独立版的旧会话只能回原入口续接。相同任务目录、动作与内容复用任务。内置规划器修订时传入最近对话及上一版有效方案，Codex 续接原 CLI 会话。收到退出码前保持执行中；取消确认退出后，执行方返回 130，取消请求适配层返回 0 表示取消已确认。

Web 重启后实验助手 GET 可重连原任务并消费同一版本产物。Agent 服务重启时未完成请求标记 interrupted，后续读取返回明确错误，不自动再次执行；同目录的新修订也被拒绝，核对原进程后新建任务。旧 WorkSwarm 原生会话不迁移。数据集接入的 Web 线程不提供整条流水线冷恢复，需核对暂存结果后新建接入任务。

最近一次修订：2026-12-17。
