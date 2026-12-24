---
title: Agent 正式接入组件规约
author: longyongliu
author_email: longyongliu@huawei.com
type: S
id: S-15-agent-components
modules:
- harness-integration
files:
- corsi/harness/jiuwenswarm/source/build.py
- corsi/harness/jiuwenswarm/source/task.py
- corsi/harness/jiuwenswarm/runner.py
- corsi/adapters/worker/jiuwenswarm/worker.py
- corsi/harness/codex/runner.py
- corsi/harness/codex/source/build.py
- corsi/harness/dsh/runner.py
- corsi/harness/dsh/source/build.py
- corsi/harness/pi/runner.py
- corsi/harness/claude/runner.py
- corsi/harness/pi/source/build.py
- corsi/harness/node_source.py
- corsi/harness/source_artifact.py
- corsi/substrate/sandbox/gateways/messages.py
- corsi/adapters/worker/agent.py
- corsi/substrate/sandbox/gateways/responses.py
- corsi/orchestration/operator/filter/resource_guard.py
- corsi/harness/jiuwenswarm/runtime/run_agent.py
- corsi/harness/jiuwenswarm/runtime/output.py
- corsi/harness/jiuwenswarm/runtime/profile.py
- corsi/harness/jiuwenswarm/runtime/prompt_guard.py
- corsi/harness/jiuwenswarm/runtime/skill_tools.py
- corsi/adapters/shared/broker_task.py
- corsi/adapters/shared/experiment_broker.py
- corsi/adapters/worker/streaming.py
- compose.yaml
- corsi/harness/liteagent/resources.yaml
- corsi/adapters/shared/task_entry.py
- corsi/adapters/target/harness/dispatch.py
- corsi/adapters/target/harness/codex.py
- corsi/adapters/target/harness/jiuwenswarm.py
- corsi/adapters/target/harness/dsh.py
- corsi/adapters/target/harness/pi.py
- corsi/adapters/target/harness/claude.py
- corsi/adapters/target/harness/liteagent.py
- corsi/adapters/worker/liteagent/worker.py
- corsi/harness/codex/runtime/run_agent.py
- corsi/harness/liteagent/runtime/run_agent.py
- corsi/substrate/sandbox/gateways/chat.py
- corsi/harness/liteagent/runtime/process.py
- corsi/harness/liteagent/resources/tools/files.py
- corsi/substrate/sandbox/gateways/local.py
- tests/system_tests/substrate/sandbox/test_task_container.py
- corsi/adapters/target/harness/agent.py
- corsi/harness/registry.py
- corsi/harness/components.py
- corsi/harness/jiuwenswarm/resources.yaml
- corsi/harness/liteagent/runner.py
- corsi/adapters/worker/workspace/candidate_bridge.py
- corsi/adapters/worker/client.py
- corsi/orchestration/operator/diagnose/native_agent.py
- corsi/orchestration/operator/optimize/native_agent.py
- corsi/adapters/worker/response.py
- corsi/orchestration/worker_capability.py
- corsi/orchestration/native_worker.py
- corsi/orchestration/operator/gate/agent_gate.py
- corsi/application/harness.py
- corsi/harness/assets.py
- corsi/harness/environment.py
- corsi/harness/jiuwenswarm/environment.py
- corsi/substrate/container/runtime/Dockerfile
- corsi/application/experiment.py
- corsi/adapters/worker/agentic/cli.py
- corsi/adapters/worker/agentic/workspace.py
- corsi/adapters/worker/continuous_session/manager.py
- corsi/adapters/worker/continuous_session/dispatch.py
- corsi/adapters/worker/continuous_session/driver.py
- corsi/adapters/worker/continuous_session/registry.py
- corsi/adapters/worker/jiuwenswarm/session.py
- corsi/harness/project_source.py
---

# Agent 正式接入组件规约

实施决策、验证及遗留见 [usage-budgets（当前设计）](../designs/D-20261105-metering/design.md)、[broker-sandbox（当前设计）](../designs/D-20261114-sandbox/design.md)、[Jiuwen Benchmark接入（当前设计）](../designs/D-20261125-harness-integration/design.md)；本规约不以测试记录代替契约，也不重复维护开发进度。

Harness 注册负责选择候选资源和后端。框架通过 `corsi experiment prepare` 装配 Recipe，交由公共 Target 或 Worker 执行。Benchmark 独立提供公开任务与评分。

具体 Harness 的 Task 与 Worker 从 `corsi.adapters.target.harness` 和 `corsi.adapters.worker` 加载。具体 Target 和内置连续会话 Driver 保留旧模块引用。直接引用六个具体 Worker 模块的配置和 Python 导入须改用 `corsi.adapters.worker.<后端>`。Broker 在镜像中优先选择当前入口，按顺序尝试历史入口。控制端保留迁移前冻结的 JiuwenSwarm 运行身份和源码环境收据。JiuwenSwarm Task 核对控制端发送的当前发行身份，其中包含源清单、依赖锁和任务策略摘要；执行冻结的 Task 时，镜像内容须与所记录的运行身份一致。

## 官方 Harness 的角色与候选范围

Worker 执行委派任务并按 Scope 交付修改。固定内核 Target 在同一官方运行时上加载候选外围资源；插件代码按外围资源管理，即使需要编译或与内核同仓。内核源码 Target 仅在显式选择时准备官方源码，并以指定候选运行评测。实际可编辑文件以各后端声明及本轮 Scope 为准。接入选择依据见[总体设计（当前设计）](../designs/D-20261125-harness-integration/design.md)。

### 共享 Node 产物恢复

Pi 和 DSH 的 Node 构建端先在私有环境的 `artifact-identities/` 写入候选键与归档 SHA-256，再发布 Broker 挂载的归档与回执。复用与恢复必须同时核对归档、回执与独立记录。已发布的两份挂载文件同时丢失时，须恢复原归档和回执。旧环境首次复用完整产物时补录身份。旧构建日志或指标能证明曾有发布、但产物已缺失时，也拒绝重建。

## Harness 公共注册与资源交接

agents/registry 显式登记资源声明、种子准备、任务执行器、可选 Worker、环境/资源检查、配置 normalizer 与 task_kinds；`corsi/adapters/benchmark/registry.py` 登记正式 Benchmark 名称、variant、实现、数据提供者与 task_kind。来源、参数与评分协议由具体实现维护。工厂、配置校验、CLI 和正式准备共享登记，不增加动态插件发现或第二套循环。不兼容任务类型在下载或模型执行前拒绝。当前共享桥处理文本 Prompt；非文本任务需另行实现所需 Target/环境契约，登记本身不代表组合验收。

Harness 可注册 `workspace_entry` 接收 Task 底座准备的 Git checkout，也可注册 `workspace_validate` 检查工作区任务使用的候选资源。入口按后端约束执行，返回输出、轨迹、用量、错误和布尔值 `ready_for_result`。只有入口确认工作区就绪时，Task 底座才按执行条件导出补丁。缺少就绪回执或完成状态不一致时，记录执行错误。

后端可登记 `workspace_patch_stop`、`workspace_retry` 和 `workspace_round_interrupted`，分别解释原生补丁停止、可信用量核验后的重试及非交互回合中断。需要按执行超时计分的后端登记 `scoreable_execution_timeout`，核对本次运行与执行身份以及超时和用量回执。共享 Target 与 Broker 根据注册项调用，调用方继续负责校验用量、容器清理和结果完整性。显式 Git 工作区的停止事件使用 `workspace_stop`，历史事件继续可读。 [Broker 生命周期](S-31-broker-lifecycle.md)

### 三种资源文件

| 文件 | 契约 |
| --- | --- |
| `agents/<backend>/resources.yaml` | 随包发布的资源上限，以后端名和类别组织。固定版与源码版共享上限定义，固定注册按类别过滤。 |
| 候选 `components.yaml` | 物化时写入的生效声明。报告与迁移可用它辨认类别及路径。 |
| 候选 `agent.yaml` | 由实际消费它的后端解析。LiteAgent 用它选择启用项，JiuwenSwarm 历史候选保留显式选择语义，包含 `skills: []`。 |

### 接入不变量

1. **资源上限**。后端目录提供随包发布的 `resources.yaml`、种子准备入口和 `runner.run_task`。声明列出由 runner 实际消费且允许候选控制的资源。Experiment 准备用该后端声明解析类别和路径。显式组件声明沿用后端注册的类别名，每条路径必须落在同名类别及所选 profile 的范围内。实验通过 `scope.modules` 对获准编辑的具体文件分组。
2. **候选范围**。候选实际修改必须属于 Recipe 的编辑范围，该范围必须属于后端资源声明。准备后将生效声明记录为种子 `components.yaml`，供报告和资源迁移读取。Filter 经注册的可选 `scoped_resource_check` 校验所选 Harness 的可见文件。检查实际文件差异和权限后，调用注册的可选 `candidate_check(files, config)` 校验完整候选，成功后保存快照。
3. **角色独立**。Harness 的 `task` 注册项负责执行候选，`worker` 按提供的编辑能力选填。固定后端通常使用同后端 Worker。源码版只登记 Target，配方须绑定受支持的 Worker。可通过 `agent.worker.backend` 选择另一个已注册 Worker，独立外部环境用 `agent.worker.environment` 声明。
4. **新后端接入**。在 `agents/<backend>/` 放置资源声明、准备入口与 runner，在 `agents/registry.py` 登记，沿用 `AgentTarget`。先验证不同候选的标记到达实际 Prompt 或工具消费点，再通过 Experiment 准备、评估和报告核对用量、失败与清理。

`resource_inventory` 可注册形如 `benchmark_files(profile)` 的只读入口。它返回对应生产种子初始文件的相对路径，包含 profile 准备时新增的文件。它不物化种子，不检查外部运行环境。该清单供 [Experiment 编辑范围查询](S-11-recipe-assembly.md#373-组件授权与策略装配) 展开实际文件。

## 1. 快照 Target

正式准备不经过合成 smoke，也不携带合成任务或格式技能。旧 standalone pilot 循环、专用统计/校验助手和脚本准备入口已删除；合成任务仅保留显式诊断和回归用途。C 用户说明集中在项目 README；总体规划、公共内核参考与来源许可保留。

`AgentTarget` 实现现有 TargetAdapter 的 normalize_config、from_runtime 和 execute。配置显式携带 backend，使用登记的任务执行器；共同模型选项接受凭据环境变量名、provider、max_tokens、max_turns、timeout、model_api、failure_policy 与 max_retry_tokens，凭据在 execute 内读取，不进入生效配置。

execute 按指定 snapshot_id 加载并物化完整资源，与任务工作目录分离。runner 接收候选目录、公开 prompt、任务工作目录及 ctx，其中包含运行、任务、执行标识和截止时间。派发由 `corsi/adapters/target/harness/dispatch.py` 选择宿主或 Broker。容器 Task 先经公共入口准备请求、候选和工作目录，再调用后端入口。runner 校验所选资源并装配上游 SDK、CLI 或隔离进程。旧源码快照的外围资源兼容见项目范围一节。答案、轨迹、原始聚合用量、外部账单完整性和任务/快照身份在清理临时资源前写入 Archive。

成功时返回正式输出与 token_usage 汇总。默认 failure_policy=stop 处理执行错误、取消、设施故障等失败，以 fatal AdapterError 阻断评估。缺 usage 本身不属于无条件 fatal：仅在 Target 独立声明 requires_usage=true 时，才可按其输出契约判定失败并交 failure_policy 处理；requires_usage=false 时记录 usage_unknown 并 WARN，不因缺失本身 fatal。metering=external 的缺失用量同样记 unknown/WARN，metering=none 标 unmetered/WARN，未知消耗不当零；这两个标记都不自动推断或覆盖 requires_usage。显式 score 时，已终止的单题执行错误以非 fatal facts 进入固定失败计分并继续；认证/配置、取消、设施和持久化故障仍硬失败。底座杀死执行进程后的账单仍可能未知，不冒称可完整恢复。AgentTarget 按 requires_usage 独立判定缺用量是否导致输出失败。

Target 的 token_usage.complete 传递当前执行的外部账单完整性。正常终止的 length/content_filter 与执行成功分开判断；非终态/矛盾响应、缺失计数和传输异常仍未知。原生 Agent 默认 requires_usage 和 require_all_graded；score 模式改用 S-05 的 require_all_attempted 条件，失败固定分母、不完整用量保留。Kernel 原 fatal 检查继续阻断设施失败。

max_retry_tokens 为显式增长上限，默认不增长；执行失败 facts 保存 request_max_tokens/failure_kind，execute_with_recovery 从既有失败事实重建预算。仅 output_limit 翻倍至上限，临时 429/5xx/连接/请求超时有限重试，content_filter（终态或明确 HTTP 错误码）不重试。次数/退避由 evaluation.recovery 管理；每次监督执行独立归档与计量。score 模式成功题的 tokens 包含此前全部执行尝试的已知 Token；失败题依旧使用固定失败分，累计账本另外保留全部实际消耗。AgentGate 拒绝任一失败题或任一不完整请求的晋升。

旧 `corsi.adapters.target.snapshot_harness:SnapshotHarness` 引用仍可导入。恢复按已保存 Recipe、快照与评估标识读取记录，受支持的前驱实现摘要通过固定映射校验。

## 2. 候选编辑桥

`edit_candidate(candidate, worker, instruction)` 仅消费 CandidateWorkspace 能力，不读取其私有目录句柄。输入可见文件经路径验证后暂存，拒绝文件别名造成的读回差异；NoAccess/Hidden 不可进入 Worker。

旧 edit_candidate/NativeOptimize 桥仅已有 prompts/system.md 可为 Editable，其他列出文件必须 Readonly。Worker 返回后独立读取全树，禁止新增、删除、只读改动；检查新操作记录、执行完成、写回成功和用量完整后，再验证候选未并发变化，通过 write_bytes 写回实际差异。空差异返回空元组。新资源策略不放宽此桥，使用无工具 ask 生成提议，再通过公共 CandidateWorkspace 应用，见 S-08。

异常直接传播，调用方必须丢弃该候选尝试。桥不提供事务，也不向正式账本写私有事实。`NativeOptimize` 通过该桥操作候选，模型侧的 AgentClient 只接收可见文件内容，不接收候选目录句柄。所有原生 Agent 执行经 ctx.model，不能绕过绑定能力直接持有凭据调用。

Harness 注册通过 `resource_validator` 提供目标资源的配置校验引用。组件编辑算子接收装配后的引用，已有 `resource_backend` 配置由注册表映射为同一校验器。组合 Filter 将直接参与裁决的校验器纳入冻结摘要。

`NativeDiagnose` 要求当前父本的 Train 报告，只投影 Train 分数、公开题面、答案与错误，配合可见父本资源生成短诊断。Validation/Test、私有评分产物、上下文历史不进入指令。完整 Target 轨迹留在 Archive，不为诊断重复传入。NativeDiagnose/NativeOptimize 均声明 required_capabilities=model、retry_safe=false；Worker 脱敏审计通过 ctx.record 保存，账本由底座独立持久化。

### 外部 Agent 请求与暂存交接

本节承接原 S-19 的外部 Agent 配置、工作区及回执协议。策略由 [S-08](S-08-basic-operators.md#311-报告式-diagnose-与-agentic-optimize)维护，监督与隔离由 [S-10](S-10-managed-execution.md#外部-agent-的监督与清理)维护。

agent 包含 backend、command、args、model、provider、env、stdin。backend 为 workswarm/codex/pi/command，env 仅接受变量名称，内置协议禁止直接在参数传递 --api-key/--password/--token/--authorization。可执行文件需预先安装，不自动安装或修改认证配置。额外配置由用户的 Agent profile 或 wrapper 承担。默认 `timeout=1200` 秒，`max_product_bytes=64 MiB`，每文件 `max_log_bytes=1 MiB`，最多归档 64 个会话文件。

自定义命令要求 args 引用 {prompt_file}/{prompt} 或 stdin=true，其他占位符为 {workspace}、{state_dir}、{session_id}、{model}、{provider}。直接执行参数数组，不经 shell。Pi provider 需同时给 model；其他后端由自身配置管理 provider。配置携带核心实现/CLI 桥 SHA-256，变化后拒绝静默恢复。

Worker 仅取得调用方传入的可见文件，按 [S-03](S-03-surface-permissions.md) 暂存并注入指令；在批准的模式下按所选 backend 运行并返回完成回执及实际差异。

Workswarm 的实际 process cwd、--cwd 和 project-dir 位于 sidecar state，产品 WORKSPACE 单独指定，避免 OpenJiuwen 的 logs/memory.db 相对路径输出混进源码。Codex 使用 exec --json、workspace-write、禁交互审批、产品 cwd 和 stdin；Pi 使用非交互 JSON 与显式会话目录；自定义命令 cwd 为产品目录。

Codex 完成回执需要 `turn.completed` 且无 `turn.failed/error`；Pi 需要 `agent_end` 且无 `error/aborted` 消息。回收后扫描完整交付，拒绝符号链接、特殊文件、超限产物与非 Editable 差异。 `agentic-input` 保存任务、参数与会话标识，`agentic-session` 保存有界且脱敏的 sidecar 和可定位的会话，`agentic-diff` 保存实际路径、权限与操作。用量事件与预算见 [S-06](S-06-call-metering.md)。

`agentic_cli.launch` 先生成参数和后端目录，`prepare_session` 再移交 UID 和权限，最后启动 CLI。移交后平台不得创建 Agent 必需而无权访问的运行目录。

### 显式连续会话与 Driver

`session` 必含 `directory/scope_id/backend/model/input_fingerprint/driver`，可选
`history_policy/adapter/bundle_digest`。目录为宿主 run 自有持久目录，scope 为 16–128 位唯一安全标识，
输入摘要为宿主计算的固定任务、数据和 Scope 的 SHA-256。算子将 scope、输入摘要、模型、Driver 配置、Optimize 配置与实现摘要绑定；
绑定变化必须新建会话。容器连续会话以 `session.model` 选择 Broker 已注册模型。旧配置若显式声明 `sandbox.gateway_ref`，其值必须与 `session.model` 相同。两种写法生成同一规范化绑定。每次候选父本另行记录，允许 Select 换父本或回滚。

同 scope 只允许一个 POSIX 文件锁持有者。状态为 `ready/active/blocked`；派发前持久化 active，
Worker 用 `call_key` 去重。一个 attempt 内的不同 key 可顺序执行。回执也保留 `attempt_id`，供归档和批量候选限制使用。允许普通 `attempt-N`、ACE `attempt-N-tally`、反思与整理身份；
`attempt-N-candidate-M` 并行 sibling 需要 verified fork，当前不支持。
已派发后的失败、超时、崩溃或缺少可信停止回执时阻断恢复，不自动创建替代会话。
原生已完成且停止安全、但 Scope 导入失败时，仅把该 attempt 标为 failed，会话仍可继续；候选是否接纳由平台决定。

成功交付必须带 schema/scope/binding/backend/attempt/call_key/sequence 一致的回执、同一原生会话 ID 及 `safe_to_resume=true`。
回执只由受信宿主 Driver 产生，状态文件原子替换并拒绝符号链接；这不是同 UID 对抗沙箱。
`session-continuity` 记录实际身份、恢复标志、历史证据与进程生命周期。
用量仍按通用外部 Agent 的 incomplete 回执处理，预算归 S-06，算子选择与晋升归 S-08 和 S-21。

#### JiuwenSwarm Driver

`SessionDriver` 提供 `normalize_config`、`run_turn`、`capabilities` 和可选 `implementation_files`。
Driver 源及额外运行依赖参与摘要绑定；扩展必须是宿主显式配置的可信 Python `adapter.module/name`。
旧模块引用解析到当前 Driver。恢复沿用归档中的绑定并核对实现摘要，实现身份不匹配时拒绝恢复。
连续会话派发清除继承的仓库补丁任务观测压缩设置。
仅内置 `jiuwenswarm`，其他 backend 未适配时立即拒绝，禁止退回独立会话。

Jiuwen 使用本规约的 Target 桥的固定 JiuwenSwarm/Core pin、源验证、启动入口和 ProcessRun；
首次 run 不传 session ID，后续携带同一 ID、同一持久数据目录，并用只读 `session.get` 核查持久历史。
Agent 定义稳定。Jiuwen 首次绑定的项目目录不可变，Driver 因此使用会话自有的 `native/workspace`；
每轮先核查既有 checkpoint，再完整重置该目录为 CO-RSI 当前父本的新暂存内容，并映射任务中的工作区路径。
原生模型配置提供显式 alias，`session.get.model` 按单模型配置对应的精确选择键 `session.model + "#0"` 校验；
宿主 checkpoint 继续保存实际服务模型名，不能把 alias 或其他选择键视为同一模型。
旧对话产物不会自动复制覆盖父本。完成后确认消息数增长、稳定目录绑定、模型、协议终态与所属进程停止，
扫描完整产品并复制回本轮通用暂存区，随后写 checkpoint/回执。扫描拒绝 symlink、特殊文件和超限产品；
全部交付路径参与原 Scope 检查，不只回传 Editable 路径。

Jiuwen 首轮尚无原生会话且未派发时，同步准备失败可在清理后允许下一新 attempt：
只清理本轮检查为空后认领、且设备号与 inode 未变的 `native` 目录；原本不存在或仍为空的目录也可继续初始化。
未知非空目录、目录被替换、符号链接或清理失败均保留现场并返回 `safe_to_resume=false`，管理器进入 blocked。
派发后的目录和已有会话不走该清理分支；失败 attempt 的身份仍不可重放，初始化恢复不等于增加自动重试。
故障因果与回归入口见 [相关设计](../designs/D-20261125-harness-integration/design.md)。

Driver 必填绝对 `source_dir/core_source_dir` 与 `api_key_env/base_url_env`；可选独立 Python 路径、
run/preflight 时限、max_turns、max_tokens 与环境变量名列表。模型名来自 `session.model`，密钥值不写入配置。
原生工具仅 read_file/write_file/list_files，skills/MCP 为空，关闭本桥内不相关的 RSI、经验和 recap 功能。
这不等于宿主断网或隔离文件权限；强隔离仍由运行容器/UID 负责。

`best_effort` 表示恢复 Jiuwen 原生历史并验证持久消息数，不保证模型收到完整且未经压缩的历史。
当前 Driver 不具备完整消息观测及压缩控制能力，故 `full_required` 派发前拒绝。
时限包含源码检查、原生查询、模型/API 等待、进程退出和清理；外层 Optimize/stage/total 时限仍有权提前终止。
配置示例与各层时限开销见[连续会话配置](../../../corsi/orchestration/README.md#显式连续会话-optimize)。

已派发调用的恢复须沿原原生会话与已核对身份；新逻辑尝试仍须通过 Manager 的状态和重复身份检查。后端协议支持重连时，由 Worker 核对回执并在原调用身份下重连。当前 Jiuwen Driver 通过已确认回执复用原生会话处理下一轮；已派发且终态不明的 attempt 保持 blocked。Kernel 的重派许可独立按 S-07 检查。 [会话管理器](../../../corsi/adapters/worker/continuous_session/manager.py) · [Driver 测试](../../../tests/unit_tests/adapters/worker/continuous_session/test_continuous_session_driver.py) · [进程恢复测试](../../../tests/unit_tests/orchestration/common/operators/optimize/test_agentic_worker_session.py)

连续会话恢复核对当前实现摘要、会话配置、后端和 Scope 身份。实现摘要不匹配时拒绝恢复，需要用当前绑定新开运行。

## 3. Worker 计量与进程生命周期

原生 Worker 适配器统一检查顶层和子记录失败、执行完成、用量完整与文本。受管层在校验前保存回执，失败同时保存原因。编辑后的文件字节经 CandidateWorkspace 交付。结构化算子收到普通模型的截断响应时，本次调用失败，保留响应和终止原因。

JiuwenSwarm Worker 的固定询问与编辑提示放在[适配器模板](../../../corsi/adapters/worker/jiuwenswarm/prompts.py)，与实际工作路径和创建权限一起在派发前组装。

AgentClient 声明 usage_protocol=corsi.external-agent.v1，由 worker_model.build_model 选择 BoundExternalAgent。包装器绑定 CallContext、预算和存储路径，每个逻辑 Agent 调用先持久化 receipt，再启动后端，最后以 aggregate 粒度和可观察的实际模型请求次数保存 UsageMeter 事实。未完成调用的 receipt 在执行器确认终止后由 collect_usage 转为未知事实；重复收集不重复计量。账单缺失或矛盾导致用量未知时，目标契约要求记录 usage_unknown、已知部分及 WARN，未知用量本身不耗尽全局预算。要求完整回执的阶段会拒绝本次结果，后续尝试按编排决定；metering=external/none 的未知同样不自动触发预算停止，标记与完整性语义沿用 S-06。是否晋升仍按 S-05 的 Gate policy 及 Target/场景显式契约判断，本条不修改 usage_complete 或 AgentGate 规则。预算沿用 S-06：本地 meter 在逻辑调用派发前检查已登记事实，Kernel 在阶段/评测项边界收集并持久化后检查 run 的 settled 可见用量；不要求 Worker 每请求向调度者申请许可，在途完成可能超额。

宿主使用 `AgentClient` 接收 Worker 调用，并按角色配置选择本机进程或共享 `ContainerWorker`。Recipe 规范化将退役的客户端引用转换为同一 `AgentClient` 绑定。转换后的 Worker 和直接使用该绑定的 Worker 共享执行选择与预算校验。恢复归档继续核对冻结实现摘要，旧实现身份不匹配时由原发行版恢复。`operations` 从后端支持的 `ask` 和 `edit` 中选择，默认启用支持的操作。`max_turns` 和 `timeout` 是通用预算，`edit_max_turns` 和 `edit_timeout` 只覆盖编辑。内置 AHE 装配默认每次编辑 30 轮、1200 秒。Target 每题预算独立配置。

宿主派发由 `corsi/adapters/target/harness/dispatch.py` 选择本机 runner 或 Broker。容器使用注册的适配器入口和 `corsi/adapters/shared/task_entry.py` 读取任务包、展开候选和准备工作目录。适配器消费框架请求及角色字段，将候选资源、工作目录、工具限制、模型配置、冻结发布身份、超时及可选源码产物交给 runner。DSH、Pi、Claude Worker 的候选文件作为工作区数据，只有 Target 加载候选插件、扩展或 Skill。runner 装配上游环境，直接调用 SDK/CLI 或启动 `runtime/run_agent.py`。Codex 以隔离 Python 调用其 SDK，JiuwenSwarm 的 Target 和连续会话 Driver 共用后端脚本，继续加载上游 `machine_entry.py`。固定版与源码版保留各自的资源和产物选择。

JiuwenSwarm 的 `swebench_predefined_team` 候选必须携带冻结 `team.yaml`。校验要求 `team_mode: predefined`、按计划调度、框架引导，以及固定的 Planner / Editor / Reviewer 花名册；hybrid、spawn 或 SwarmFlow 直接拒绝。Target runner 在该候选上启动 `runtime/run_team.py`，不走 `--run-json`，并把团队成员的读图多模态固定为关闭。团队运行权限默认拒绝，只放行文件工具和冻结花名册所需的团队协作工具。团队入口须把本题 git 工作区绑定为会话项目，成员改动落在该 checkout；用量优先采用累计摘要，没有累计摘要时按每次模型调用求和；超时后进程必须写出终态 JSONL 并退出。团队入口按配方 `max_turns` 统计 `chat.usage_metadata`，超过预算时以 `TURN_LIMIT_EXCEEDED` 失败。该原生步数上限与 Broker `max_calls` 分开。Worker 与 B1 `session-team` 仍使用单 Agent 入口。团队运行的 JSONL 仍须满足既有单会话、单终态结果约定。工作区执行遇到缺少 `agent.yaml` 的团队候选时，须先按候选 Skill 目录补写该文件再绑定 Skill。团队运行失败时须把异常写入运行日志；协议只保留交互拒绝、流未完成和步数超限这类可信消息，未知异常回退为通用失败提示。`run_team.py` 在进程退出前须再次核对已加载模块来源，核对失败时以非零码退出。

已冻结容器沿用原镜像及原发布身份。宿主派发可识别历史入口。JiuwenSwarm Task 和源码环境核对发行身份，重派旧运行时使用与归档身份匹配的控制端、Task 镜像和源码环境。

容器 Native Worker 使用共享 Broker 与可信模型网关。每次调用通过注册的 Harness 入口派发一个执行容器。Broker 执行身份绑定父快照与输入文件摘要，宿主按运行、执行、任务核对回执。编辑通过 Broker 的 `workspace` 文件通道返回，由宿主检查 Scope 后交给 CandidateWorkspace。Docker 报告的任务完成时间超过 deadline、回执身份不符或清理未确认时拒绝交付。网关审计提供实际模型请求数和用量。自动 Broker 的 Worker 默认物理调用上限来自角色的 `max_calls` 或有效轮数，显式 `CORSI_BROKER_MAX_CALLS` 作为服务上限。AHE 编辑使用独立的有效轮数和超时。

LiteAgent 容器 Worker 需要 Broker 提供 `liteagent_workspace_worker`。LiteAgent Task 和 Worker 需要 Broker 提供兼容能力名 `liteagent_task_gateway`。该能力约定任务的模型地址、token 与网关审计，由框架的公共 Chat Completions 网关实现。Target 和 Worker 使用各自注册的容器入口，共用任务包和回执传输。宿主继续读取旧镜像发出的事件。超过调用截止时间生成的交付不进入 CandidateWorkspace。

同时启用 `session.enabled` 和 `sandbox.profile: container` 的 Worker 由宿主会话租约串行派发。每轮将最近一个已确认的原生检查点和当前父候选交给独立容器。宿主验证 Broker 清理、回执身份、父快照和原生会话后写入检查点，并保留上一检查点与本次外层执行身份。下一次调用先确认旧执行清理，再通过受管执行器核对上一轮的 Optimize 结果。可复用结果保留对应检查点。旧执行已终止且无可复用结果时，撤销本轮检查点和回执，恢复上一会话状态。是否重派由 [S-07](S-07-kernel-runtime.md) 的重试次数、截止时间和身份规则决定。会话检查点用于恢复，保存在会话目录。该入口要求 Broker 支持 `native_session_v1`。

Worker 调用组的退出确认、父进程退出及 Windows Job 清理遵循 [S-10](S-10-managed-execution.md#外部-agent-的监督与清理)。

Jiuwen无工具ask经Worker loopback网关调用；成功、失败、取消均先停止新派发并有限回收在途账单，再从可信audit交接agent_usage，取消结果附在CancelledError.agent_result。临时审计释放后迟到线程不能再改账单，也不得在关闭后重新连接派发。已知计数保留，未结算标unknown，不回退原生summary；外层强制终止仍按既有started凭据记录未知。

## 4. 合成测试组件与 Gate

`tests/support/benchmarks/reference_answer.py` 提供合成测试 Benchmark，使用 `module/name` 引用。仓外测试单独交付模块。Train/Validation JSONL 必填，Test 默认 null。配置路径按 Recipe 基准解析，准备阶段固定任务身份，拒绝跨划分重复 task_id、group 或公开内容。

Task.public_input 只含 prompt。expected、grading 和任务身份存为声明的 private artifact，运行身份纳入任务及答案产物摘要。评分器核对私有答案和任务身份，并使用框架验证过的回答。Target 与评估框架校验执行完成、回执归属和外部用量，受信网关的恢复例外见本规约的可信网关条款。exact 判分忽略答案首尾空白，json 拒绝重复键和非有限数再比较。框架按声明汇总 correct 与已观察 tokens，失败分为零，严格执行条件使设施失败报告不能作为完整评测使用。

AgentGate 默认要求质量严格提高、原已答对任务保留率为 1、候选 Target Token 均值不超过父本的 2 倍。正式 Recipe 使用 YAML 中的显式 Gate 配置，内部合成回归使用固定夹具参数。Token 比例不是费用估算或成本节省证明；价格未知与 Token 用量未知分开表达。

本规约不提供 OS 沙箱保证，也不改变 S-06 对其他无模型 Target 的可选用量契约。


## 5. 统一包与可选环境

Compose 的 `corsi` 和 `corsi-native` 默认运行 [SearchQA 初始评测](../../../docs/zh/tutorial/01-first-evolution.md#运行基线)。Codex、DSH、Pi 和 Claude Code 服务默认运行 [Hello World 自检](../../../examples/hello_world/README.md)，JiuwenSwarm 服务继续执行其 HotpotQA 示例的 `doctor`。服务只读挂载官方配置、内置 Harness 与 `examples/` 配方，宿主 `local_runs` 映射为可写 `/work`，`.cache/datasets` 映射为数据缓存。模型环境由只读 file secret 加载。

corsi及兼容native profile的corsi-native通过独立Broker管理Docker，控制器不挂载socket；Broker持有socket，任务逐次隔离。corsi与corsi-native均由uv从只读model.env加载模型设置，Compose不硬编码MODEL_NAME或WORKER_MODEL_NAME；Task/Worker通过各自YAML的model_env引用，允许同名及共用API地址/密钥。任务子容器不继承控制器挂载。模型更改由用户在根.env显式配置，新实验记录实际身份，不能静默替换或修改旧冻结运行。

liteagent 使用 A 主环境，主依赖不因 C 变更。wheel 包含 Agent 来源/许可证、种子、Train/Validation、默认场景配置、固定上游清单及 Linux 哈希锁。包资源可为 uv 缓存硬链接，准备时只读并复制到独立候选；候选和 Worker 的硬链接拒绝规则保留。

公共 `agents.environment.check` 检查框架环境。外部后端在 Harness 登记 `environment_setup`、`environment_load` 和 `environment_check`。CLI 安装与健康检查见 S-12。规划和普通 Doctor 只调用元数据读取入口。读取结果包含 `backend`、`source_dir` 和 `python_executable`，框架核对返回的后端与 Target 或 Worker 所选后端一致。未指定独立环境的同后端 Worker 复用 Target 环境。

准备和受管执行使用完整检查。JiuwenSwarm 的实现读取原 `backend.json`，核对定义摘要、依赖版本、源码提交、模块来源以及解释器与源码路径。外部 Python 探测使用 `-I`，隔离 Runner 为阶段导入设置的 `PYTHONPATH`。主框架 PyPI SDK 与固定源码后端位于两个虚拟环境，通过既有进程协议通信。

Linux 依赖锁不覆盖旧 Windows 环境；既有非受管显式路径仍兼容，但不具有受管环境全依赖核验语义。环境漂移是设施失败，不能把它作为候选质量或完整评测通过。


## 6 Benchmark 与实验交接

<a id="8-自备问答数据"></a>

Benchmark 接入由[模块设计](../designs/D-20261105-benchmark-integration/design.md)维护。公共准备和判分交接见 [S-24](S-24-adapter-preparation.md)，用户问答来源、成员、切分和评分绑定见 [S-29](S-29-local-qa-inputs.md)。实验作者管理对照成员和迁移关系；运行资源选择见 [S-11](S-11-recipe-assembly.md#372-benchmark-与资源选择)。本节保留原章锚供已有引用跳转。


## LiteAgent 与 JiuwenSwarm 的 Target 执行约束

liteagent 额外接受显式 reasoning_effort、llm_max_retries，保持缺省配置形态不变并透传原生模型调用。LiteAgent 和 JiuwenSwarm 的 Target 与容器 Worker 分别声明自己的 `container_image`。Target 使用 `model_only_network` 和 `trusted_model_gateway`，容器 Worker 使用可信 Broker 网关。LiteAgent Target 通过 `enable_file_tools` 选择文件工具。Jiuwen原生model_api保持auto、llm_config只含api_key/base_url/model_name/max_tokens；其reasoning_effort由C网关实施，不能作为固定上游模型参数。agent.resources 从 harness.resource_profiles 选择，缺省 text；LiteAgent 的 benchmark-initial 使用当前种子、目录 Skill 和 supplied-context 入口，要求零候选、任务镜像、enable_file_tools=true与model_only_network=true。benchmark-evolution复用相同初始资源，允许 [S-11 §3.7](S-11-recipe-assembly.md#37-experiment-配置与编译) 声明的组件演进；工具、配置和代码开放必须启用可信模型网关。

选择容器执行时，Target 通过公共 Broker 执行一个任务，不拥有评测、晋升或恢复循环。桥只上传候选、公开题面与占位模型参数；任务容器不挂载父实验、数据、参考答案、凭据文件或 socket。真实模型 Key 仅在网关中，普通文件工具仍操作任务临时工作区，不扩大候选演进权限。

任务内存/PIDs 为 2 GiB/512；网关为 128 MiB/128，只读 rootfs，审计暂存于 16 MiB tmpfs，关闭 IP forwarding。任务仅连接 internal 网络；cap-drop ALL/no-new-privileges，不能直接访问模型服务或 Docker。外层阶段 deadline 向下传递，任务、网关与网络清理得到确认后才接受完整成功；未确认时保留归属记录并停止继续派发。

受管C网关固定上游、真实模型、max_tokens、reasoning_effort和单响应。LiteAgent 的 Chat Completions 下游使用 JSON。可信Jiuwen路径允许严格的stream=true/include_usage=true，向原生客户端转发校验后的真实delta，完整终态后才发finish/usage/DONE。上游传输依 [S-10 的流传输契约](S-10-managed-execution.md#可信模型流传输)选择；JSON 回退保留原传输事实。原生初始化的thinking/enable_thinking/reasoning仅精确disabled形状可在可信Jiuwen路径剔除；不接受启用或额外嵌套控制，服务reasoning不被候选覆盖。

SearchQA LiteAgent 的原生循环按 `max_turns` 限制一次题目 Task 的逻辑步数。演进 Scope 开放该循环时，逻辑步执行取决于候选实现。可信网关独立强制物理调用上限。一次模型请求和该响应交付的工具调用计为一步，最终回答亦计一步。补写最终答案须使用剩余步数。传输重试沿用该步，物理上限按网关请求尝试占用，发送状态不明时保守占用一次。评测恢复重新派发的 Task 有独立额度，归档汇总各次执行的用量。网关按 Task 强制执行物理上限，服务限额预检见 [S-12](S-12-unified-cli.md)。Codex 使用 `max_calls` 限制物理请求，JiuwenSwarm 的原生 `max_turns` 独立于 Broker 物理上限。

LiteAgent Task 正常完成并取得有效最终答案时，若可信网关的未计量请求均为已恢复的上游超时，Target 允许 Benchmark 评分。Target 保留每次物理尝试、已知 Token 和 `token_usage.complete=false`。末次网关请求仍失败、取消或 Task 执行失败沿用失败路径。费用结算和 AgentGate 继续使用账本完整性。

可选 `max_calls` 限制所有物理HTTP请求，包括实际发生的探测和重试；与原生 max_turns 分离。LiteAgent 本机缺省使用逻辑轮次作为物理额度，容器 Target 缺省使用 Broker 物理服务上限。容器显式上限须落在 Broker 配额内；C能力握手在start前验证physical_max_calls与Jiuwen SSE支持，旧服务缺能力时清理并拒绝。缺最终usage/非法终态的该C网关停止后续请求，按Target的requires_usage保留unknown与失败；不改变S_06对通用缺失用量的口径。网关审计由Broker回收，Task自报summary/model_usage仅诊断，正式UsageStats只重建一次可信账单。无调用且正常完成可计零，异常或取消保留未知范围；费用与settled预算继续遵循S_06。

LiteAgent 的可信装配层只允许 `agent.yaml` 选择 `prompts`、`tools`、`skills`、`rails` 和 `sub_agents`。选择名须唯一，路径须留在相应目录。配置检查与候选筛选解析数据，Task 运行时加载候选代码。候选只接受当前资源格式；实验配置直接声明目录 Skill、Rail 和 Markdown 子 Agent。新运行记录 `corsi-builtin-liteagent-v4`，历史运行沿用冻结身份。JiuwenSwarm 使用自己的资源校验。LiteAgent 的模型协议为 Chat Completions。旧配置中的 `auto` 在 LiteAgent 下解析为 Chat Completions。新 Experiment 使用 `liteagent`。旧 `miniagent` 运行继续使用记录该身份的 CO-RSI 版本和镜像。已生成的历史记录保留原写入身份。

- **工具装配。** `tools/*.py` 用字面量 `TOOLS` 列表声明一个或多个工具。在模块内以同名异步函数实现各工具。宿主只读解析声明，检查重名、保留名称和启用项。Task 在启动时加载候选所选工具、可信文件工具及 Rail 提供的工具。注册时独立保存每个工具的 schema，包括嵌套参数。模型实际收到的工具表决定本轮分派权限。文件工具遵守宿主开关及 Worker Scope，精确白名单只允许更新已有文件。Worker 在受信暂存区外独立核对实际写回。
- **网页工具。** `web_search(query)` 返回来源链接，`web_fetch(url)` 返回文档服务正文。返回内容最多 16000 个字符，包含可能的截断标记。文档服务错误交付为工具错误。配置项为 `web_search_url_env`、`web_fetch_url_env` 和 `web_api_key_env`。
- **模型与凭据。** 主 Agent 和子 Agent 通过同一个 Task 网关访问固定上游，共享物理请求额度。网页工具使用文档服务传输。候选接收任务网关地址和任务访问令牌。宿主管理供应商凭据和物理账单。容器进程通过 Broker 的独立网关取账单。本机运行管理进程生命周期，沿用宿主账户的操作系统权限。
- **执行和归档。** SDK 复制用户源目录和候选配置，每次任务独立执行。Target 将已展开的快照直接交给受管执行器。候选通过管道发出事件，宿主接收、脱敏并保留中断前的事件。公共 Target 归档记录快照、任务身份、事件以及可信账单。
- **候选模块加载。** 新种子携带 `runtime-layout.txt`，值为 `package-v1`。隔离进程从快照的 `runtime/__init__.py` 加载包；候选辅助模块放在 `runtime/`，通过相对导入或 `runtime.*` 引用。加载只使用快照内的 runtime 包。旧候选若有根目录辅助模块，迁移时将其移入 runtime 并更新导入；未知布局声明报错。
- **候选内核。** `resources/runtime/agent.py` 内的 `LiteAgent` 继承 agent-core `BaseAgent`。宿主同名入口以受管子进程调用该内核。SDK `configure` 返回实例，`invoke` 使用 `user_input` 执行任务，`stream` 在输出模式下交付一次终态 `OutputSchema`。候选通过 agent-core Model 发出 Chat Completions 请求，可信网关记录实际调用及用量。
- **Rail。** `rails/<name>.py` 导出 `AgentRail` 的 `Rail` 子类。内核按优先级调用 SDK 注册，`init(agent)` 可通过 `agent.register_tool` 添加工具。内置 Skill Rail 发现有规范 frontmatter 的目录 Skill，内置子 Agent Rail 读取已选的角色。SDK 负责注册模型前后、工具前后事件。内核用实际授权工具约束 Rail 调整后的工具列表和最终工具请求。工具前事件可改名和参数，工具后事件可改写 `tool_msg.content`，轨迹分别记录实际结果和模型可见结果。 每个事件返回后，内核消费 `request_force_finish`。前置停止跳过当前操作，后置停止保留已发生的用量和工具记录，随后结束任务。SDK 的文本答案映射为 LiteAgent 输出，错误或无文本答案的终态映射为任务错误。
- **子 Agent。** `sub_agents/<name>.md` 的 frontmatter 提供 `name`、`description`、`tools`、`max_turns`。父请求只含名称和简介。同步 `delegate` 用 Markdown 正文作为子 `system`，用显式任务作为子 `user`。子工具取声明和父本轮公布工具的交集，其中不包含 `delegate`。子历史从空白开始。
- **共享执行约束。** 每个子模型回合从任务的 `max_turns` 扣除一步。父内核预留一步处理工具结果，子上限同时受声明和剩余额度限制。子调用在原 Task 内执行，沿用截止时间、取消与可信网关物理请求额度。运行轨迹通过委派 ID、父回合和工具调用 ID 关联父子。任务取消或中断时，宿主为已观察到开始但缺少终态的委派补记中断事件，并标记为恢复所得。

JiuwenSwarm 登记项复用同一 AgentTarget。受管进程按配置选用 `source_dir` 和独立 `python_executable`。Broker Task 从镜像配置的 `CORSI_JIUWEN_BACKEND` 读取受管环境位置，经同一环境检查后启动原生 Process CLI。环境检查、源码预检、模型请求和 CLI 共用任务剩余时限。

固定Jiuwen Process CLI的JSONL信封计入4MiB输出硬限。C bootstrap仅在固定OneShotWriter观测边界按最多8192 UTF-8字节合并相邻chat.reasoning/chat.delta；按类型、阶段和非分片语义元数据分界，遇工具、错误、usage及其他事件先冲刷。文本内容与顺序不变，分片timestamp/output_order使用首片段；原Runtime/summary/limits仍逐原事件执行，原事件不可改写。原writer继续生成连续序号和真实终态；终态之前的corsi.output_projection显式标注C来源/策略/输入输出计数，不是原生usage或账单。启动失败不得虚构session/终态；硬杀或断管不保证尾片段和终态存在。stdout/stderr的4MiB硬限、超限失败及未知计量语义不变，非文本洪流不能用此投影绕过。适用依据及真实失败见[原生响应信封与正文语义的适配边界](../notes/N-20261119-component-diagnosis-envelope.md)，回归入口为test_jiuwenswarm_output单元与固定后端集成测试。

Jiuwen的旧text Benchmark Task固定无工具/无Skill，明确关闭未使用的图片能力探测与上游自演进/记忆。该profile的components只声明prompt:[prompts/system.md]；固定agent.yaml/config/Skills不向Worker开放。原生read_file允许绝对路径，故其文件工具/staging不被表述为OS读取沙箱；当前公开resources配置的受控读取与授权边界另见§13，不能据原生接口存在自动扩大text权限。

Jiuwen runner 从候选快照读取实际选择的系统 Prompt。存在 `agent.yaml` 时按其显式 tools 和 skills 选择运行，`skills: []` 保持零 Skill。兼容没有 `agent.yaml` 的既有候选，runner 从一级 Skill 正文发现资源，并应用可信工具选项。公开实验的 profile 与资源边界见第 13 节。

## 12. JiuwenSwarm 可信文本提示策略

1. `prompt_profile` 是 Jiuwen Target 专属字段：缺省或 `native` 保留原生策略，显式 `qa_text_v1` 使用本节无工具文本策略，`qa_skill_v1` 按§13使用实际选择的原生资源。Worker 的 normalize/构造入口均拒绝 Target 专属字段；不能根据工具为空自动选择 profile。
2. normalizer 将 profile 名和版本写入 `prompt_profile_identity`；C Experiment 验证必须在配置/composition SHA之前持久化该字段，使 load、plan、prepared Recipe 与 resolved config一致，不能只在执行时生成。执行前再次核对，Broker 透传后由 Task 镜像在运行前比对。身份不符、缺失或未知 profile 均拒绝。运行文件迁移前冻结的 profile 身份仍绑定原版本，使用原版本继续执行。旧无 profile payload 保持兼容。
3. profile 只由 C 可信代码部署到独立 run-local 目录，经原生扩展接口注册。候选仍只可编辑声明的 `prompts/system.md`，不得编辑 manifest、扩展、守卫或审计。保留 identity（含自定义 instructions 一次）、原生 Safety、output、memory_forbidden 四个 section；不携带文件/Shell/Skill/回载能力规则。开启原生 forbidden-memory 定义仅生成敏感信息禁存约束，主记忆执行仍关闭。
4. Rail 使用原生公共 builder，保持动态 user 信封；最终输入由入口独立注册的 SDK 模型输入回调核验。一次性进程内 attestation 绑定真实 agent、profile/version、调用序号、section/system 摘要；候选文字不能创建 attestation。最终公开输入须在原生信封中完整且只出现一次，工具和工具调用上下文为空。扩展被吞掉的加载错误、后置污染、身份或输入变化均通过 SDK 可传播的 `AbortError` 在 provider 请求前拒绝。
5. `effective_prompt_audit` 及 Gateway `request_audit` 记录摘要、角色白名单、字符数、工具数和状态，不记录题面、instructions、Key、URL 或完整 system。两端使用 `role-content-json-ascii-v1` 规范化消息，供最终输入交叉核验；原生较早的 `llm_call_start` 不作为最终完整提示证据。Gateway 只观察，不改请求或正式计量；负向零物理调用须由 provider/Gateway 独立证明，不能仅凭原生 attempt 日志判断。

当前两 Harness 公共 base 为 Target 10轮/11物理请求、高推理；通用16384输出/300秒/执行420秒，HotpotQA/MuSiQue及GEPA为32768/600/720。SearchQA 的 skillopt2000 对照统一使用 Hard 评分。工具、Worker实现及权限范围保留各自契约。实际实施与验证见 [文本策略实施（当前设计）](../designs/D-20261125-harness-integration/design.md)。

公共准备曾遗漏normalizer生成身份的故障及公开入口回归见[profile 冻结故障（当前设计）](../designs/D-20261125-harness-integration/design.md)（原 `B_20261117_2210_jiuwenswarm-profile-freeze`）。不得以执行前动态补值替代准备阶段冻结证明。

## 13. Jiuwen原生资源的YAML范围

公开Harness统一使用`agent.resources: resources`与Target `prompt_profile: qa_skill_v1`。Harness 资源声明包含prompts/**、skills/**与agent.yaml，可使用原组件命名、精确文件和目录/**规则；Editable/Readonly/modules按既有Scope编译，不固定Skill名称、文件数量或联合编辑组合。旧text组件声明及无工具语义保持原样。未实际接通的tools/runtime等路径明确拒绝，不声明虚假加载能力。

Target按agent.yaml的skills选择零个/多个原生Skill，tools只准入已有read_file；可选prompts.system只能选择prompts/下文件，省略时沿用system.md。agent.yaml仅允许mode/tools/skills/prompts资源选择，模型、凭据和执行设置不可写。Broker、Task及Adapter重复校验。config/config.yaml、components.yaml与可信守卫仍受保护；Task保持零宿主挂载、无socket/真Key、固定模型出口和独立账本，复用原生Runtime与工具，不新增执行内核。

qa_skill_v1保留identity/safety/output/memory_forbidden，选中Skill时另保留原生skills段。部署清单还包含 `runtime/skill_tools.py`。Task manifest冻结本次复制的Skill文件集合、每份原字节SHA及实际工具集合。库根的原生skills_state.json不是Skill资源，不进入白名单，也不可读。实际读取和模型输入前重复比较；允许合法assistant/tool对话，公开题面、原生Safety和完整系统提示仍按§12核验。

原生工具前置Rail只准入已公布的本次Skill文件绝对路径，拒绝其他文件、../、符号链接和篡改。拒绝使用逐调用skip/force-finish，标记失败审计，最终工具输入transform再次校验并AbortError阻断。ResourceGuard 绑定 JiuwenSwarm 后按可见 Scope检查资源语法、Skill名称与所在目录一致、有效description/正文以及受限agent选择，不额外固定两个文件；LF/CRLF解析不改变字节。组件/AHE补丁阶段由可信装配指定resource_backend=jiuwenswarm，使用对应agent.yaml契约，Worker或候选不能用字段切换校验器；LiteAgent缺省形态不变。AHE依原Scope支持增删并保留manifest/Diff校验。当前 GEPA、ACE 和 OPRO Harness Experiment 开放 Target 注册的单一指令文件。OPRO 的直接 Recipe 支持 Target 消费的多文件 Scope。

沿用原六Benchmark及三条transfer入口，不保留独立*-skill Harness/Benchmark配置。迁移显式选择实际组件，当前模板为prompt/skill/config，复制选中资源原字节及来源；目标只评分Test、零Worker。新条件须使用相同资源、工具、数据、模型和预算的独立基线，旧qa_text_v1成绩不替代。设计依据为[JiuwenSwarm 资源加载（当前设计）](../designs/D-20261125-harness-integration/design.md)。

## 源码 Target 的项目范围

`codex-source`、`dsh-source`、`pi-source` 和 `jiuwenswarm-source` 的 `code` 上限依次为 `codex/**`、`dsh/**`、`pi/**` 和 `jiuwenswarm/**`。各目录内的路径相对于对应上游源码根。初始快照包含被固定提交跟踪的常规文件，其中包括构建清单、工作区配置、脚本、测试和资源文件。外围提示词、插件、扩展和 Skill 继续使用快照根下各自的路径。四种可选源码版对应的固定注册项排除上游项目的 `code`。LiteAgent 自身运行时代码属于它的外围资源声明，并受 profile 与 Scope 约束。实验可声明更窄的路径或模块，隐藏文件仍随同一快照参与构建。Git 元数据、受管依赖目录、生成产物缓存和本地运行私有目录不进入候选范围。上游已跟踪的符号链接留在固定基线，暂不支持编辑链接或子模块。

项目候选以整个文件集、字节和可执行位标识，支持增加、改写及删除。新源码构建从固定提交创建私有工作目录并应用候选差异，依赖准备和构建脚本仅在既有离线 Builder 中执行。Codex 在新目标目录编译，候选改写或删除 Cargo 锁文件时使用候选的结果。未改写的锁文件继续使用 setup 已冻结的 release 锁。DSH 与 Pi 从各自的离线依赖缓存安装后构建，Pi 还使用 setup 已生成的模型数据和 Task 镜像内的固定运行依赖。JiuwenSwarm 从候选直接发布源码归档，保留固定 Core 与 Task 镜像的 Python 依赖及 Process CLI 入口。只有现有构建配方或任务进程实际消费的内容会改变运行行为。

使用共享 Broker 编辑入口的 Codex、JiuwenSwarm、DSH、Pi、Claude 和 LiteAgent Worker，需将可编辑与只读文件的并集收窄到传输限制内。请求最多携带 4096 个工作区文件，原始文件字节总量须在 16 MiB 内。含 Base64 文件、路径和题目的 Task JSON 须在 16 MiB 内。超过限制时控制端在派发前报错。返回的工作区还须满足 Broker 的归档条目限制（含目录）和 16 MiB 解码数据上限。四种上游完整项目均超过此入口的限制。Scope 外文件仍随父快照进入候选和构建；收窄可通过 AHE 的 `scope.modules` 指定子树或文件，也可通过 `target.components` 收窄类别。

旧入口文件快照按原覆盖规则读取。归档中的 `project/` 全树以相同的上游相对路径和产物键构建。从该布局转移资源到新快照时，目标目录按后端名称映射，归档来源仍保留原路径和摘要。归档的环境、Task 镜像和运行身份继续按原记录校验。发布回执与产物通过摘要绑定，已登记产物缺失或损坏时拒绝替换。

## Codex 内核源码 Target

注册名 `codex-source` 只用于 Target。显式执行 `corsi agent setup --backend codex-source` 准备外部环境。配方冻结官方 tag、完整 commit、Rust 版本、平台、构建镜像、实际构建锁文件和基线二进制摘要。源码和固定版共用 `agents/codex/resources.yaml`。源码快照按「源码 Target 的项目范围」保存上游项目及同一候选的外围资源。公共 AgentTarget 仍负责选择快照、超时和归档。

新候选使用只读上游基线的独立构建副本，增量编译使用独立的依赖及构建缓存副本，并关闭构建容器网络。每个外部环境串行发布产物。相同项目路径、文件字节、可执行位和构建身份复用既有二进制；已发布产物缺失、摘要不符或清理无法确认时终止。清理无法确认时保留工作目录并阻断后续编译，直到受信任的操作者检查。

候选复制和容器编译期间，构建器持续采样工作区可用空间，低于 30 GiB 时中止。显式准备基线期间若无法确认构建容器已回收，构建器保留环境并拒绝在同一目录重试。

Broker 从可信配置的目录验证产物回执和 SHA-256，只读挂载一份候选二进制。任务容器重验摘要，并通过绝对路径设置官方 SDK 的 `codex_bin`。任务使用独立 `CODEX_HOME`、网关权限和计量，记录 app-server、候选摘要与构建产物身份。

## 官方 Codex 固定内核 Target 与通用 Worker

`codex` 使用 `agents/codex/upstream.json` 声明的官方发布版本。可选依赖安装同版本 SDK 与预编译运行时。公共 Target 从快照选择外围资源，`resources.yaml` 约束候选路径。旧 `python_core/` 快照和声明会报错。历史运行可以用原 CO-RSI 版本和原镜像处理。

Target 与通用 Worker 通过 Broker 创建隔离容器。控制端把冻结 Recipe 的完整发行身份随 Broker 请求传入容器。容器对照镜像内的仓库、tag、完整 commit、版本和已安装包版本，匹配后才允许安装本地插件或启动 Codex app-server。缺少校验入口的旧 Task 镜像须重建。身份校验失败终止任务，Worker 不写回。归档记录 SDK 包版本、运行时包版本、二进制 SHA-256 与 app-server 身份，Broker 用镜像 ID 约束同一运行中的后续调用。设备外的凭据只由可信网关持有。调用上限使用 `max_calls`，用量取自网关审计，答案取自 SDK 完成事件。Worker 通过 `agent.worker.backend: codex` 及该角色的镜像、模型、预算配置选用，编辑过程先按 Scope 准备私有工作区，再对回传文件验证差异和写回。独立的 `agentic_mutator` CLI 模式仍按原配置选择。

Target 的 `allow_web_search` 缺省为 `false`。容器启动参数与 Broker 网关分别执行该策略。Worker 固定关闭搜索。控制端要求 Broker 提供 `responses_sse`、`responses_tool_policy` 与 `physical_max_calls` 能力。

Compose 从 `corsi.adapters.shared.experiment_broker` 启动服务，新建 Responses 网关使用 `corsi.substrate.sandbox.gateways.responses`。Broker 按已核实归属的容器入口发出停止信号并收集审计，收尾同时识别历史入口 `corsi.adapters.broker.responses_gateway`。

Responses 网关复用 Broker 生命周期和账单回收。网关固定模型、上游、输出预算与 reasoning effort，并转发原生事件。用量完整且合法时才发出成功终态。EOF、仅收到 DONE、收到 failed/incomplete 或缺失 usage 均判为失败。

网关不重试，每次物理尝试独立记账。同 LiteAgent/JiuwenSwarm 的可信 Chat Completions 网关一致，任一已派发请求产生审计 error（包括非 200 HTTP、传输/解析异常、失败终态或缺少有效 usage）即停止当前任务网关，在持有请求锁期间保存停止状态。后续原生重试在本地拒绝，不再请求供应商。Broker 仍按任一请求审计错误判定本题失败；合法 usage 保留，未知用量不计为零。

此规则作用于同一任务网关，不改变 `evaluation.recovery` 对独立执行尝试的策略，不影响成功的多轮工具调用。决策与验证见 [B_20261119_1607_codex-responses-review（当前设计）](../designs/D-20261125-harness-integration/design.md)。

网关提供 `/v1/responses`。`/responses/compact` 和服务端会话续接均未开放。

网关通过锁定的 OpenAI Python SDK 从可信上游读取 SSE 响应字节，关闭 SDK 重试和自动重定向。网关增量解析事件并限制单行与流的总字节数。HTTP 拒绝保留上游状态码，使用通用错误正文。整次请求的期限包含等待响应头和读取流，零星来流不会延长期限。Broker 回收 Responses 网关前先发出停止信号，使网关取消仍在等待的请求并发布最终审计。停止时仍在等待上游结果的调用记为未结算，用量为未知。

`response.failed` / `response.incomplete` 必须保留原始终态事件（含 `response.error` / `incomplete_details`）；不能替换成无 `type` 的通用 SSE 错误，否则核心会将不可重试失败误判为断流。HTTP 200 仅代表 SSE 传输，失败事件的审计 `error` 必须非空；合法 usage 可计量、缺失 usage 仍为未知。`invalid_prompt` / `insufficient_quota` 等原生不可重试错误在完整调用链上只允许一次物理请求。修复证据见 [B_20261119_1607_codex-responses-review（当前设计）](../designs/D-20261125-harness-integration/design.md)。

`response.completed` 的响应体必须同时声明 `status: completed`。矛盾或缺失状态的终态不得按成功传给核心；可信网关记录原始 `terminal_type`、`response_status`、错误细节与合法 usage，向下游发出网关生成的 `response.failed / upstream_protocol_error`，停止当前题目的网关。核心若重新连接，网关以 HTTP 400 返回同一诊断，不再派发供应商请求。普通审计失败停止后的重连沿用公共 handler 的 HTTP 403；二者均不再触发上游调用。不把拒答文本当成功、不推断供应商内容策略；合法 failed/incomplete 事件仍原样转发，但也按统一失败策略停止当前任务网关。

矛盾终态的协议诊断与上游结束原因分别保留。`incomplete_details.reason` 为非空字符串时，审计 `finish_reason` 保留该值；缺少有效原因时才使用 `upstream_protocol_error`。上游明确报告 `max_output_tokens` 时，外层仍按 `output_limit` 分类；在失败计分策略、`evaluation.recovery` 重试次数和 `max_retry_tokens` 共同允许时，新建独立执行并提高输出额度。原任务网关保持停止，原失败与用量留存；没有明确原因时不推测为输出额度不足。

`AGENTS.md` 是候选指令入口，允许空初值。上游内置系统提示词由固定二进制提供。Target 将快照指令、Skill 和插件复制到私有任务目录。候选 `config.toml` 仅声明启用的本地插件。插件来自快照市场目录，运行时用官方 Codex 安装到本次调用的私有 HOME。Filter 与 Target 检查候选路径及配置，模型连接、凭据、网络和状态目录由可信侧设置。

LiteAgent 资源 profile 使用 text、benchmark-initial 或 benchmark-evolution。受管 Chat Completions 出口由 `corsi/substrate/sandbox/gateways/chat.py` 提供。框架管理本地服务和结算，容器任务入口由 Broker 选择。网关启动兼容镜像中的历史 Responses 与 Messages 模块。历史 Chat 镜像可以执行框架提供的独立 Chat 网关。LiteAgent 运行时用框架分配的地址和任务 token 构造客户端。宿主工具使用运行时注入的文档端点。容器保留内部网络，Broker 只为批准的服务地址和端口建立限时 TCP 转发。工具构造 HTTP 请求，并对原端点执行 TLS 校验。模型出口没有文档 HTTP 路由。工具配置注入任务环境，模型真实密钥由模型出口持有。FlashRSI 的算法与 SearchQA 评分来源见根第三方声明。旧专用Worker类型和编排仍按上文退役，不以模块别名恢复已移除实现。旧Target引用在只读配对中按当前兼容映射归一化，其他镜像、模型、预算及资源条件不放宽；已有运行不因入口别名而自动获得新实现身份。


## DeepSeek Harness RC

`dsh` 注册固定内核 Target 和通用 Worker。发行身份由 `agents/dsh/upstream.json` 维护，控制端在配方中冻结后交给 Task。Task 在运行 SDK 前核对本地发行声明、SDK/runtime 包版本和实际可执行文件报告的版本。归档包含启动器摘要。两个角色使用官方预编译运行时和各自的临时 `DSH_HOME`。Worker 修改由公共 Scope 检查后提交。固定 Target 将所选快照中的 `AGENTS.md` 作为字面指令载入 DSH，使用官方 Cordis patch 加载本地 `plugins/*.mjs`。每个插件必须导出 `apply`，成功激活后 Task 才能提交模型任务。

`dsh-source` 是 Target 专用注册名。显式 `corsi agent setup` 在仓外准备只读上游和专用构建容器环境。Scope 取项目声明与实验选择的交集。候选在独立目录内离线编译。构建环境、候选文件和产物通过摘要绑定。Task 使用同一快照的提示词与插件。Broker 从可信产物根校验发布回执并只读挂载，Task 再核对摘要并从私有目录通过绝对 `dsh_bin` 启动。身份冲突和缺失产物终止任务。

两个 Target 使用公共 AgentTarget 归档任务快照。三个角色通过 Broker 的 Messages 路由发送流式协议请求。Broker 按可信路由覆盖模型参数并限制物理调用与输出上限。Task 只持有占位凭据。Broker 根据上游终态记录实际 token 用量。未完成调用或缺少最终输出 token 计数时，用量记为未知。运行恢复沿用原配方、快照和已记录的产物身份。


## Pi Coding Agent

`pi` 注册通用 Worker 与固定内核 Target。官方 npm 包、Node 及 Git 基线身份在 `agents/pi/upstream.json` 维护。Recipe 冻结身份，Task 在启动前核对发行、安装元数据、CLI 和 Node 版本。CLI 使用绝对路径和独立 `PI_CODING_AGENT_DIR`，关闭项目配置及扩展发现。Worker 使用共同的 CLI JSON 协议和 Scope 写回流程。固定 Target 将所选快照中的 `AGENTS.md` 和 `extensions/*.mjs` 显式载入；扩展必须完成激活才准入模型任务。

`pi-source` 只提供 Target。显式准备将固定源码和构建缓存保存在仓外私有目录，Scope 取项目声明与实验选择的交集。候选离线构建，Node 产物回执与恢复规则遵循本规约的共享 Node 产物恢复规则。Task 使用同一快照的提示词与扩展。Task 从只读挂载的归档取得源构建 CLI，由镜像中的固定 Node 通过绝对路径启动。归档记录快照、镜像、CLI、Node 与产物摘要。

三个角色使用 Broker 的流式 Chat Completions 路由，由可信侧限制调用、模型和输出并计量。Task 只收到占位凭据。身份不符、产物缺失或扩展激活失败时结束执行，并遵循既有失败及恢复规则。


## Claude Code

`claude` 注册通用 Worker 和固定内核 Target。Recipe 冻结官方 SDK 及其 CLI 发行身份，Task 校验 SDK 包版本和实际 CLI 版本后使用绝对路径启动，并归档 CLI SHA-256。SDK 使用独立 `CLAUDE_CONFIG_DIR`、关闭会话保存和项目设置。Worker 问答与编辑沿用公共 Broker 和 Scope。

固定 Target 从选定快照读取 `AGENTS.md` 和本地插件清单及 Skill。插件外围范围限于 `plugins/<name>/.claude-plugin/plugin.json` 与 `plugins/<name>/skills/<skill>/SKILL.md`。Task 通过 SDK 会话初始化信息核对所声明的 Skill，然后提交模型任务。可信 Messages 网关冻结模型、物理调用、输出上限与推理级别，过滤客户端身份和本地请求上下文参数，由可信侧计量。

Anthropic 公开 SDK 发行与 CLI 发行物，闭源内核没有受支持的源码 Target。`claude-source` 或给固定 Target 指定源码构建选项时，在准备入口返回明确错误。

## JiuwenSwarm 统一 Broker Worker 与源码 Target

`agent.target.source_layout` 可选 `entry`、`process-cli`、`harness-behavior` 或 `harness-subtrees`。子树布局从固定上游清单冻结初始 Python 文件和增删改范围，保留两个 Process CLI 入口以及受信 shell 环境、审批模块和同名包路径。构建以基线补齐布局外文件，以同一候选的文件内容和删除状态覆盖布局内的源码。未指定布局时沿用完整项目模式。联合编辑时，候选的系统提示词与 Skill 随源码快照评估。JiuwenSwarm 源码仓库补丁任务使用原生提示 profile。Harness 候选按源码快照准备。注册的 `workspace_entry` 接收 Task 底座已准备的 checkout 和执行时限。工具清单、Skill 注入上限和环境预检输出上限由镜像随包发行的任务策略指定。候选配置选择实际提示词和 Skill。[任务策略](../../../corsi/substrate/defaults/jiuwenswarm_task.yaml) · [仓库任务及评分规约](S-38-swebench.md)

内置 AHE Optimize 配置 `workspace_rounds` 后，LiteAgent 通过受管 JSON 请求逐轮列出、查找、读取并编辑 Scope 内的临时候选。每轮调用单独计量，下一轮只带有界工具结果与进度。Optimize 在收到有效清单后提交候选文件，未完成的编辑留在临时状态。选用原生编辑入口时仍按 Worker 的编辑预算执行。

原生 runner 从剩余截止时间和原生运行预算取较小值作为模型超时，首片段与空闲时限按该值的 0.9 和 0.8 计算。输出层将相邻兼容文本片段有界合并，仍由进程输出硬限约束整个协议流。前者处理未及时到达的片段，后者处理实际写入量。两类故障的具体证据分别见[相关设计](../designs/D-20261125-harness-integration/design.md)和[原生响应信封与正文语义的适配边界](../notes/N-20261119-component-diagnosis-envelope.md)。

原生 runner 让 Core 的文件锁管理器单独管理进程内锁的生命周期，避免在后续读取或写入时复用已关闭的 SQLite 连接。仍使用原生的跨进程文件锁和覆盖前完整读取检查。Broker Task 使用含该 runner 的任务镜像。

JiuwenSwarm Task 将空文本和越界读取记为返回零行，原生工具回执仍提供续读提示。写入保护以实际返回的文件行累计覆盖，补读缺少的行后才能覆写。


1. JiuwenSwarm Worker 使用 `agent.worker.execution: broker|process`，生成 Recipe 冻结内部 `worker_execution`。省略时默认通过 Broker 使用 `corsi-jiuwenswarm:latest` 或配置选定的镜像。显式 Worker 本地环境使用进程，直接 Recipe 中声明的本地运行路径也进入同一进程配置校验。
2. Broker Worker 由 Task 镜像提供原生环境，控制端不要求 source_dir/python_executable。显式 Worker environment 与 Broker 模式冲突。process 模式继续使用独立环境，连续会话保留原协议。AHE 的内置 LiteAgent editor 规则继续生效。
3. Task 按 worker_operation 分流；Worker 只加载可信模板，候选文件作为工作区数据。回执声明 read/create/modify；删除未开放。最终差异通过 Scope 检查后才回写，失败和取消不提交候选。
4. 容器 Target 和 Worker 请求必填 `runtime_identity`，其中冻结来源、依赖锁、平台和运行时版本。当前工作区 Task 使用运行时版本 4。控制端与 Task 在模型派发前核对同一身份。源码环境收据同时核对当前运行时与打包定义。恢复旧 Task 身份的运行时使用与其归档匹配的发行版。网关物理调用与原生 `max_turns` 分别解释。
5. `jiuwenswarm-source` 只提供 Target。显式 setup 在仓外私有目录准备；`source_environment` 和 `source_build_identity` 沿用源码后端配置契约。可编辑源码来自固定的 JiuwenSwarm 上游项目。同一快照还承载提示词、Skill 和配置。Core 与依赖使用冻结环境。基线文件清单记录内容 SHA-256 与可执行标记并独立保存，Recipe 仅保存清单摘要与环境身份。环境身份冻结 task_image 引用；实际镜像解析身份由 Broker 归档。
6. Python 候选产物按有效源码与环境定位，每 key 使用 POSIX 锁。独立发布身份保存在 artifact-identities；产物和回执缺失不能抹去已发布事实。完整孤立产物可核验后补回执；已登记产物丢失、损坏或身份冲突时失败。准备和打包进入任务时限。
7. Broker 校验并只读挂载 `CORSI_JIUWENSWARM_SOURCE_ARTIFACTS` 下的产物，Task 核对后解包到私有目录，显式绑定候选 Swarm 和固定 Core；启动及任务结束后的导入来源检查禁止宿主 fallback。源码组不提供 Worker，不改变评分与 Gate 职责。

实现与实际验证范围见 [F_20261125_1745_jiuwenswarm-harness-unification（当前设计）](../designs/D-20261125-harness-integration/design.md)。原生验收限制以该记录为准。

## 相邻模块契约

| 交界 | 维护入口 |
| --- | --- |
| 快照内容及文件权限 | [S-02](S-02-snapshot-management.md)、[S-03](S-03-surface-permissions.md) |
| 账本与受管执行 | [S-06](S-06-call-metering.md)、[S-10](S-10-managed-execution.md) |
| Worker 消费与筛选 | [S-08](S-08-basic-operators.md) |
| Recipe 与 Experiment 装配 | [S-11](S-11-recipe-assembly.md) |
| CLI、安装与环境探测 | [S-12](S-12-unified-cli.md)、[S-20](S-20-doctor.md) |
| RSI Lab 与狼人杀的独立会话 | [RSI Lab Harness](S-30-harness-base.md)、[狼人杀](S-35-werewolf-arena.md) |
| Benchmark 与评分 | [S-05](S-05-evaluation-engine.md)、[JiuwenSwarm Benchmark 实施（当前设计）](../designs/D-20261125-harness-integration/design.md) |

## 独立文本玩家连续会话

狼人杀 game 持有玩家会话、历史和落盘策略。LiteAgent 接收已有消息并返回本次运行消息。CodexConversation 保有官方 Codex SDK 的独立原生 thread 和私有 CODEX_HOME。Jiuwen连续驱动允许显式instructions与空tools，提供arun_turn和最终answer。未显式声明instructions的已有绑定保持默认配置身份。玩家与Harness编辑Worker使用独立会话、目录与生命周期；关闭或失败后不得自动重建。LiteAgent 显式 `max_tokens: null`不发送输出硬上限，缺省值保留原默认。NativeEdit默认32000不变，任务只读设置文件可用max_tokens正整数或null显式覆盖。Codex普通超时返回非空错误并保留合法原生事件前缀。

## LiteAgent 的 JEV 决策服务

HybridJevAgentTarget 按评估快照加载 JEV 模型。每个服务实例拥有独立端口和令牌。Broker 根据部署配置选择模型宿主地址，将任务的固定端口转发至该实例，并把任务专属地址交给 LiteAgent。JEV Rail 在工具执行前后及最终回答前记录模型决定、概率和延迟。

## 原生 Target 执行入口

原生 Harness 执行由 `corsi.adapters.target.local.LocalTarget` 承接，生成的新 Recipe
默认使用该入口。该类保留原有候选资源、工具、执行环境、轨迹、用量和重试交接契约，
宿主及 Broker 配置继续生效。历史 `corsi.adapters.target.harness.agent.AgentTarget`
是同一实现的兼容入口。旧配置无须改名，已冻结运行仍按原实现身份核验，不自动迁移。
公共基类 `Target` 不增加六阶段；带目录准备的 `SnapshotTarget` 可用于自定义桥接。
