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
- corsi/lab/planner_context.py
- corsi/lab/skills/corsi-lab/SKILL.md
- corsi/lab/tools/rsi_lab_experiment_assistant.py
- corsi/lab/static/assistant-store.js
- corsi/lab/frontend/src/wiring.js
- corsi/lab/static/agent-view.js
- corsi/lab/static/agent.js
- corsi/lab/static/experiment-assistant.js
updated: '2026-12-29'
---


# RSI Lab 自然语言实验助手契约

> [!NOTE]
> **2026-12-25 架构收敛更新**：独立版 `corsi-lab` 与 WorkSwarm 插件已统一以原独立版 Agent 首页（`agent-view.{js,css}` + `agent.js` + `assistant-store.js`）为唯一前端基线，并通过共享 `/api/experiment-assistant`（独立版附带 SSE `/api/experiment-assistant/stream`）驱动。新建页悬浮小蜜蜂入口在启用助手的独立版和 WorkSwarm 插件 `#/new` 显示，并与 `#/agent` 共享 `assistant-store.js`。独立版由单进程 `AcpPlannerDriver`（复用 `InteractiveHost` + 受限 `planner_mcp.py`，零 `openjiuwen`，支持 `--no-agent` / `--agent-command`）托管；WorkSwarm 插件在 Gateway 侧复用 `NativeSessions` 与 `rsi_lab_native.cjs`（零 `import corsi`）绑定宿主持久会话。已移除平行 `/api/interactive/*` 壳与 `rsi_lab_native_interactive.py`。

独立网页启用助手时，空路由进入 Agent 首页；`#/agent/<任务 ID>` 仅在已连接的工作区读取任务。独立版 `--no-agent` 和插件默认进入工作台。`#/`、`#/lab`、历史详情与比较链接继续生效。

启用助手时，点击左上角的 Co-RSI 图标返回 Agent 首页，保留已保存的对话和运行中的实验。未启用助手时，图标返回实验记录。Agent 对话和新建实验浮窗都将带表头和分隔行的 Markdown 表格按列显示，宽表可在对话内横向滚动。

历史抽屉顶部只有一个「新建对话」。上半区以实验分组，同一实验可以关联多条对话。下半区按最近更新时间展示所有对话，包括自由提问和未运行的方案。独立版无需选择源码项目，案例只是起始模板。用户确认并成功启动实验后记录 `bound_experiment_id` 和 `latest_run_dir`。草稿中的候选名称不参与历史分组。

用户可以在实验下点击「另开对话」。首条提问使用 `POST /api/experiment-assistant` 的 `action=plan` 和 `run_name`，不带旧会话 ID 或模板。服务校验当前宿主可访问的实验记录，创建独立的会话、历史和助手上下文。既有会话不能改绑。同一实验下的其他对话不能复用原确认卡。实验详情默认打开最近更新的可用关联会话。删除任意对话不停止实验，不清理归档，也不影响其他对话。规划目录被清理后仍可只读打开历史。

独立版和桌面端的新归档统一放在 `~/.corsi/runs/`，支持 `CORSI_HOME` 覆盖。独立版默认使用全局归档，显式 `--root` 或桌面宿主使用 `runs/.hosts/<目录标识>/` 防止同名实验冲突。旧的 `local_runs/` 仍从原目录读取。工作区和 Gateway 身份用于限定可访问的数据，桌面插件只列出当前身份可见的历史，无身份时仅查询当前工作区。

首页案例通过当前模板清单核对需求，不用示例数据代替正式运行。助手与新建实验页共用规划接口及按工作区保存的最近任务 ID；独立版把规划请求与回复保存在工作区的任务记录中，本地帮助和按钮刷新结果仅保留在页面内存。支持继续对话的实验通过规划模型处理自然语言追问。自然语言修改不能自动启动实验。确认按钮绑定用户看到的方案版本，进入详情使用启动回执中的运行名。状态与用量只来自 Lab 的运行视图；停止和恢复分别按可用性二次确认，暂停请求不得转换为停止。

独立版和 WorkSwarm 插件在 `#/new` 启用助手时保留可拖动的蜜蜂入口，初始位于页内右下角，后续在同一浏览器保存位置。独立版用同一个输入框提交需求和修改意见。单击打开任务需求与方案确认窗口，并与 `#/agent` 共享 `assistant-store.js`。

插件通过已有 WorkSwarm 会话桥启动规划任务，独立版使用本地 Agent 服务。均提供注册模板清单、corsi-experiment 及其技能依赖。任务目录接收结构化方案或澄清问题。通过校验的方案展示任务模板、优化对象、方法、轮数、划分、预算和 YAML 等已有信息。

规划阶段生成预览，确认动作使用同一份方案，并检查模板和运行配置变化。运行沿用既有 Experiment 或 Recipe 入口及实验详情。重复确认返回同一运行标识。方案保存在平台自己的 RSI Lab 状态目录，重新打开窗口可读回最近一次状态。

方案生成后，用户在原窗口提交修改意见。插件复用原 WorkSwarm 项目、会话和工作区，按版本读取新方案。生成中暂停确认，成功后只能确认最新版本。新版本按原草稿的 SHA-256 校验后保存。任务目录保留一份 `previous.yaml` 和对应的表单、角色与预算。用户可通过 `POST /api/assistant/drafts/undo` 携带 `id`、`revision` 和 `base_sha256` 撤回最近一次修改。备份摘要不一致或已有运行时拒绝撤回。撤回生成新版本及新提案。

支持标准计划编译的实验通过框架子进程生成八项摘要，启动前重读并核对。专用的 CANNBench 配置和缺少编译器的旧框架继续按模板预览校验。助手的启动、停止和恢复操作必须经过 `action_proposal`。对话内的操作请求只生成待确认卡片。用户点击后提交 `POST /api/assistant/proposals/{proposal_id}/approve` 或 `/reject`，携带工作区和对话 ID。旧版 `action=start` 及模型自填的 `confirm` 不再授权执行。宿主机外部 CLI 操作需要独立的布尔字段 `host_auth_ack`。服务核对用户、工作区、会话、配置文件摘要与绑定内容后才允许派发。拒绝、失败或被替代的提案不可重用。找不到可核对的实验文件时不能生成停止或恢复提案。派发成功只表示作业控制已接收请求，最终结果以实验记录为准。

新建实验在作业登记时取得独立身份，重试与恢复沿用该身份。实验删除后，原对话保留在最近记录中。同名新实验不继承原对话或审批。恢复提案按冻结配置与实际宿主执行方式核对外部授权，另开的对话也须确认。

## 连接与角色

独立版面向本机单用户，`#/settings/harness` 管理当前用户的 Harness。支持目录、用户接入记录和实际角色绑定分离：探测成功不等于授权接入。只有内置 LiteAgent 预接入；外部后端需在配置页明确接入。注册表独立于模型密钥，保存于 `~/.corsi/config/harnesses.json`（支持 `CORSI_HOME` 覆盖），按版本原子更新。已有模型连接不隐式授权外部后端。

选择器取已接入、角色依赖可用、模板支持三者交集。独立版由 Lab 管理 ACP 规划会话，实验能力按执行镜像分别检查；检查不发起模型调用，不把 CLI 或 SDK 当作 Docker 环境。同一用户目录内每种后端绑定一个环境，复用本机已有运行环境，不接受网页传入的任意安装命令。未接入时保留需求，引导用户接入后主动继续。断开不卸载依赖、不改写历史或重放请求；变更后的新提交与启动重新校验，已有运行按原记录恢复。插件继续由宿主管理会话。

`#/settings` 从 `GET /api/bootstrap` 的 `model_config` 读取连接与角色默认值。`POST /api/settings` 提交 `model_config`，包含 `profiles`、`default_id`、`roles`、`revision`。密钥仅在新建或更新时提交，返回值仅含 `has_key`。服务地址改变不可复用旧密钥。版本冲突时拒绝覆盖。独立版的 LiteAgent 与 JiuwenSwarm 使用用户保存的连接，不自动读取仓库 `.env` 或继承启动终端的模型配置。旧版单连接保存入口也创建有版本的连接。新实验不自动使用旧版 `model.env`，恢复时仍可读取作业固定的原文件。首次使用新版需重新保存连接，旧项目的连接文件和密钥留在原处。

独立版首次规划可指定 `planner_profile`，原生会话固定连接版本；外部 CLI 使用自身认证。实验助手的 `role` 操作需携带 `id`、`revision`、`role`、`backend`、`profile`。连接按本次选择、角色默认、Harness 默认、共享默认的顺序解析。变更成功重新生成预览并递增版本，失败保留原方案。启动前校验方案版本、连接与接入修订、模板与预览一致性。冻结评估没有 Worker，产物模板不提供 Target Agent 切换。

## 原生会话与方案确认

原生项目与 `persist_session` 会话由 ApplicationPluginServices 注入的 Agent 客户端创建，使用当前连接的原生用户身份。SDK 返回的 project_id/session_id 是插件回执，任务可从桌面原生项目/会话列表查阅。创建失败不发送聊天；重复操作和修订复用原生 ID。聊天、审批、取消和续接保留公开 Gateway 通道，插件通过共享存储模块维护 Lab 对话与确认卡，宿主原生会话由 SDK 管理。缺少 SDK 服务时明确失败。

插件在创建项目后保存 `project_id`，用稳定的 `create_token` 请求持久会话，再保存 `session_id`。会话创建失败时保留已有项目回执。同一用户重新准备时沿用原项目，其他用户不得复用该回执。用户确认的方案版本通过既有生成与启动入口交给 [作业控制](S-33-run-control.md)，会话 ID 可定位规划对话，运行名可定位作业和归档。宿主 SDK、回执及卸载边界见 [原生会话设计](../designs/D-20261123-rsi-lab/design.md)。


在助手可用的工作区，#/agent/run/<运行名> 直接连接当前运行，支持实验详情与助手双向切换。查询、停止和恢复均绑定该工作区和运行名。分支可以没有规划任务 ID，打开分支不会创建规划任务，也不覆盖原助手任务的记忆。原有 #/agent/<任务 ID> 继续重连规划会话。

## 外部 MCP 审批

独立 `corsi-mcp` 通过 application 层登记启动项目，使用独立版的用户身份和审批存储。`run_prepare` 只读预检，`run_start`、`run_stop`、`run_resume` 仅创建提案。工具不暴露批准、拒绝、命令行、进程 ID 或计费勾选参数。旧的 `confirmed` 和 `confirmed_sha256` 不能授权执行，`expected_sha256` 只校验源文件。阈值以内的操作也须人工确认。

`run_id` 指向本项目的 MCP 会话。新实验按所属工作区的归档规则保存，无独立 MCP 进程表。启动审批绑定原配置摘要、审阅快照、模型连接和接入版本。Workspace 在准备时从原配方目录解析组件相对路径。外部提案在独立版对话历史中标注来源，修改须回到 IDE。已经退出的 MCP 客户端不影响待审批操作或运行进程。旧版回执只能按原目录与运行 ID 查询。

## 独立单进程 ACP 规划器

独立版不再启动独立 Agent 守护进程，也无需 `agent_client.py`、`tasks.sqlite3`、bearer token 或 `openjiuwen`。服务端在单进程内通过 `corsi/lab/acp_planner.py` 的 `AcpPlannerDriver` 复用 `InteractiveHost` 与受限 `corsi/lab/planner_mcp.py` 注入同一实验规划契约，浏览器仅访问同源 Lab Web 服务。

`/api/meta` 的 `capabilities.planners` 公布默认后端及可用性，不代表已通过模型认证。主页与浮窗的首条规划请求共用 `planner_runtime`、`planner_profile` 和 `planner_model`。本次手动选择优先于角色配置。两者都未指定时，自动选择已接入且就绪的 JiuwenSwarm，否则使用 LiteAgent。接入状态变化时只重新计算未绑定会话的自动选择。修订默认沿用任务的后端、连接和模型覆盖值。独立版客户端可在空闲时通过 `POST /api/assistant/switch` 携带任务 ID、当前版本、目标助手与连接，切换成功后记录 `harness_switched` 事件。变更不影响已核对的实验角色和运行名。生成中及版本过期时拒绝切换。

独立版的 `corsi-lab-planner` MCP 提供 `read_skill`、`list_templates`、`inspect_template`、`check_plan`、`check_case` 和 `inspect_run` 六个只读工具。`check_case` 按当前轮次和模板清单检查依赖，返回缺失项，不安装软件或读取环境变量值。`submit_plan` 仅能提交本轮有效草案，Lab 执行预览校验。`propose_control` 仅能记录本轮允许的启动、停止或恢复提议。Lab 不授予任意命令、文件写入或启动实验的权限。兼容旧版 JSON 方案，普通问答允许直接返回自然语言。

`inspect_run` 仅访问当前会话绑定的实验。状态、指标、诊断与配置返回脱敏摘要。尝试、评测、批次、版本、调用和事件支持按归档顺序分页读取，每页最多 10 条，返回总数和下一页偏移。按数据集划分计算总题量，划分不完整时省略合计。单批题数不能证明数据集大小或唯一题数。

Agent 运行视图按实验模式呈现进度。仅评测时展示数据准备、版本初始化和最终评测，按测试集已评题数显示进度。演进时支持按轮次回看阶段记录。最近事件可包含 ACP 工具活动，工具参数和结果不进入活动摘要。缺失用量或评测结果时保留未知状态，旧运行无需补写记录。

JiuwenSwarm 与 LiteAgent 支持 `can_chat`。启动后的问答沿用任务 ID、版本号与运行绑定，不开放 `can_revise`。模型可以按上文的归档查询契约读取绑定运行，不能指定其他运行或任意路径。问答中断不改变实验状态。独立版在可中断的轮次返回 `can_cancel`，客户端向 `/api/experiment-assistant` 提交 `action=cancel`、任务 ID 和当前 `revision`。版本不符时拒绝请求。取消只结束本轮生成，保留已有草案或运行绑定。修改草案时，澄清、生成失败或新方案校验失败均保留上一版可供确认的方案。控制提议由 `action_proposal` 返回。独立审批接口校验通过后调用原有作业控制入口。

助手在创建停止或恢复提案及执行审批时只读核对运行详情。停止要求作业正在运行，恢复要求详情明确允许恢复。作业记录需与会话绑定的运行名、实验配置相符，启动时间变化后旧卡失效。日志查询同时提供恢复障碍的代码和处理建议。

独立版通过 `GET /api/experiment-assistant/stream`（SSE）实时推送脱敏后的步骤轨迹（`steps`）、思考摘要（`reasoning`）与自然语言正文（`text`），并在浏览器消息流内联折叠展示；浏览器不接收模型密钥或原始工具入参，非独立宿主自动回退轮询。模型凭据跨分片时暂缓发布可能属于凭据的后缀。会话回执与历史也使用脱敏后的内容。工具调用前的临时文字不作为最终回答。独立版和桌面版共用 `after_seq` 及 `last_seq`。收到 `stream.incremental` 时按 Unicode 码点偏移拼接正文与思考摘要，偏移归零表示重置本字段。重复事件去重，序号不连续时丢弃游标重新拉取。WorkSwarm 原生会话仅保留本轮工具调用次数。

`codex` 使用 CLI 自身认证与模型，显式 `--agent-command` 保留覆盖语义；数据集代码接入仅在无 `AcpPlannerDriver` 且存在 `codex` 运行时时开放。已指定或已绑定的后端不可用时明确失败，不切换提供方。首页快捷卡片根据已注册模板直接生成预览，首次自然语言修订才启动规划会话。SearchQA 快捷卡片按 Lab 的 `config/shortcuts.yaml` 设置一个训练周期，原始配方和已有运行保持不变。实验启动仍需显式确认。规划选择与实验 Worker、Target 无关。

任务目录的 `agent-session.json` 保存规划回执、步骤与流式摘要，不覆盖 `native-session.json`。插件与独立版的旧会话只能回原入口续接。内存会话池按 LRU 上限管理并在取消时丢弃会话。Lab 启动的 LiteAgent 可通过 ACP `session/load` 恢复本助手最近的对话正文，只接受用户和助手角色。实验执行场景保持原有 ACP 能力声明。切换后的首次提问携带交接摘要和本次需求，后续历史以切换点为界。摘要保留最近三次用户提问和各轮最新结论，连续的操作回执不挤占提问。运行摘要和日志查询可读取报告中的状态、模式和结束原因。

独立版重启后，读取遗留的 `planning` 任务时，已绑定运行的会话恢复为 `started` 并提示回复中断，其他任务标记为 `failed`。两者都不会自动重新调用模型。旧 WorkSwarm 原生会话不迁移。

最近一次修订：2026-12-28。
