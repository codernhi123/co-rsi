---
title: 通用 Agentic Mutator 与专用算子分类
author: guoyork
author_email: yongkang_guo@pku.edu.cn
type: S
id: S-19-agentic-mutator
modules:
- operator-library
files:
- corsi/orchestration/operator/optimize/agentic_mutator.py
- corsi/orchestration/operator/diagnose/agentic_diagnoser.py
- corsi/adapters/worker/agentic/cli.py
- corsi/adapters/worker/agentic/workspace.py
- corsi/orchestration/registry.py
- corsi/kernel/dispatch/worker_model.py
- corsi/adapters/worker/continuous_session/turn.py
- corsi/adapters/worker/continuous_session/manager.py
- corsi/adapters/worker/continuous_session/dispatch.py
- corsi/adapters/worker/continuous_session/driver.py
- corsi/adapters/worker/continuous_session/registry.py
- corsi/adapters/worker/continuous_session/acp_driver.py
---

# 通用 Agentic Mutator 与专用算子分类

模块机制与相邻边界见[Design](../designs/D-20261105-operator-library/design.md)。

连续会话驱动统一由 `corsi.adapters.worker.continuous_session.acp_driver.AcpSessionDriver` 提供，通过 `ACPTransport(session_mode="continuous")` 与对应 `RuntimeProvider` 管理原生会话续接与隔离 `home`。旧的 JiuwenSwarm Process CLI 驱动与 Broker 容器会话已退役。

## 报告式 AgenticDiagnoser 模板

AgenticDiagnoser 继承并复用 AgenticMutator 的暂存、CLI 协议、嵌套受管执行、时限、日志、未知用量与 Scope 差异校验。它将可见父本文件设为只读，仅开放临时 `.diagnosis/REPORT.md`，报告不进入正式候选；源文件或其他路径变化被拒绝。输入限定为同一父本的公开 Train 反馈与此前经验，输出为 DiagnosisReport。`parse_report` 可由子类校验和转换报告；模板导出位于 corsi.orchestration.operator.diagnose.agentic_diagnoser，不增加默认注册项。

AgenticMutator 提供 `platform_instructions()`、`prepare_session(workspace,state,prompt_file,ctx)`、`diagnosis_prompt(diagnosis,ctx)` 与 `history_prompt(ctx,state)` 扩展点。默认保持原交付规则、完整诊断和历史渲染，会话准备为空；现有 `delivery_instructions` / `prepare_delivery` 扩展点继续有效。宿主子类可按角色投影上下文、配置 UID 和只读资源，但执行循环、进程清理和导入仍由模板统一负责。CANNBench 使用通用产物子类和任务文件，不再通过专用子类投影方案或限制历史。

CANNBench 默认使用 ArtifactAgentDiagnoser / ArtifactAgent，按冻结任务文件完成 Markdown 诊断和源码交付。领域规则由任务函数承载，正式配方与验证约束见 S-17。旧专用类、注册项和 Node 桥已退役。

## 通用入口与默认配置

默认注册名 optimize/agentic_mutator，对应 corsi.orchestration.operator.optimize.agentic_mutator.AgenticMutator；retry_safe=false，不需要 worker.model。objective 默认保持现有行为与公共接口、依据任务/诊断/经验改进产物，用户可覆盖，但不能覆盖平台交付协议和 Scope。默认后端 workswarm，command/model/provider 留空时分别采用后端可执行名和后端自身模型配置。timeout=1200 秒，max_product_bytes=64 MiB，max_log_bytes=1 MiB（每文件），最多归档 64 个会话文件。配置见[使用外部 Agent 修改候选](../../../corsi/orchestration/README.md#使用外部-agent-修改候选)。

agent 包含 backend、command、args、model、provider、env、stdin。backend 为 workswarm/codex/pi/command，env 仅接受变量名称，内置协议禁止直接在参数传递 --api-key/--password/--token/--authorization。可执行文件需预先安装，不自动安装或修改认证配置。额外配置由用户的 Agent profile 或 wrapper 承担。

自定义命令要求 args 引用 {prompt_file}/{prompt} 或 stdin=true，其他占位符为 {workspace}、{state_dir}、{session_id}、{model}、{provider}。直接执行参数数组，不经 shell。Pi provider 需同时给 model；其他后端由自身配置管理 provider。配置携带核心实现/CLI 桥 SHA-256，变化后拒绝静默恢复。

## 提示与源码交付

可见父本文件进入独立暂存 workspace，诊断、历史、全部经验与 Scope 规则进入任务文件。提示词说明目标是完整源码交付，正式 checker/benchmark、验证机连接和接纳均归平台。无 CANNBench 工程文件名或知识卡要求。允许权限范围内的新增、修改、删除与无改动。

Workswarm 的实际 process cwd、--cwd 和 project-dir 位于 sidecar state，产品 WORKSPACE 单独指定，避免 OpenJiuwen 的 logs/memory.db 相对路径输出混进源码。Codex 使用 exec --json、workspace-write、禁交互审批、产品 cwd 和 stdin；Pi 使用非交互 JSON 与显式会话目录；自定义命令 cwd 为产品目录。

CLI 正常退出不代表产物正确。Codex 要求 turn.completed 且无 turn.failed/error；Pi 要求 agent_end 且无 error/aborted 消息。完整扫描后拒绝符号链接、特殊文件、超限产物与所有非 Editable 差异；全部检查成功才经 CandidateWorkspace 写回。写回 I/O 失败由 Kernel 丢弃该候选，不承诺函数对任意外部 Candidate 实现提供事务。

## 监督、记录与边界

使用嵌套现有 POSIX ProcessExecutor，AgentCommand 的 CLI 继承受管 worker 进程组；外层 scope 注册内层进程组，监督者通过父进程管道处理上级退出，超时和正常退出都清理遗留后台成员。外层 stage_timeout/total_timeout 仍有权提前终止，应按 Agent 时限配置足够开销。

record 能力在无 model 的上下文中也由执行器绑定。agentic-input 保存任务、参数与会话标识；agentic-session 保存有界且脱敏的 sidecar 文件与可定位的 Workswarm 会话；agentic-diff 保存实际交付路径/权限/操作，不信任 Agent 自报修改。agentic-usage 在派发前保存，底座按稳定执行身份记录 unknown 外部用量，恢复不重复计账。未知用量不等于免费，不能承诺 token/cost 硬预算约束未知外部开销。

默认仅传递必要系统环境（包含 Agent 自有配置的 HOME/PATH 等），额外变量经 agent.env 显式传入。临时源码与导入权限是能力边界，不宣称 OS 沙箱；外部工具可能有宿主权限，强隔离由用户配置的运行容器/UID wrapper 承担。Codex 的 workspace-write 沙箱需要运行环境支持 namespace，平台不自动绕过。

## 容器编辑与网关接入

本节集中规定 AgenticMutator 的容器配置与交付限制。通用隔离、结束确认及审计恢复遵循 [S-10](S-10-managed-execution.md)，正式计量遵循 [S-06](S-06-call-metering.md)。

AgenticMutator 的配置、编辑交接和隔离限制如下：

- **配置：**显式设置 `sandbox: {profile: container, image: 本地镜像, gateway_ref: 网关名称}`。镜像必须包含所选 CLI 和 `/opt/corsi-env/bin/python`，CLI 必须支持网关 chat completions 接口。
- **编辑交接：**每次编辑投送独立 workspace/state；回收后继续执行原 Scope/Diff 与 CLI 完成协议校验。
- **宿主数据：**宿主 SessionService 不跨容器传递；真实模型密钥及宿主 env 白名单不投送任务。
- **支持范围：**`restricted` 未开放；旧配置缺省使用 `process`，该模式不提供安全隔离。

## 通用与专用保存

OperatorEntry.scope 默认为 generic，可声明 specialized；register 和 list 支持该分类。builtin_registry() 提供通用策略与方法条目，RRSI 的四个条目随可选方法提供；连续会话算子仍通过 module/name 显式选择，不增加默认注册项。分类不改变同阶段命名唯一性，不改变 Stage 的六步枚举。

CANNBench 通过 examples/cannbench/config/operators.yaml 选择 builtin_registry 中的通用项，不再维护专用 catalog。旧归档和源码保留；引用退役实现的旧冻结运行不直接恢复，新实验加载当前任务和实现身份。其他领域 catalog 不受本次迁移影响。


## 受管会话服务扩展

AgenticMutator.session_service(workspace, state, candidate, ctx) 默认返回 None；子类可返回含 instructions() 的平台 callable。说明注入真实 prompt；callable 只在平台 ProcessExecutor.execute(session_service=...) 的监督循环中执行，不序列化进 Agent 请求，不改变通用 Context。

通用 `session_service` 仍可绑定独立的受监督服务。CANNBench 通过 `benchmark_tools` 选择当前阶段具名能力，最终源码验证由 Filter 完成。


AgenticMutator先调用agentic_cli.launch生成参数和backend运行目录，再执行prepare_session进行UID/权限交接，最后启动CLI。平台不得在UID交接后新建Agent必需且不可访问的root-only运行目录。

## 显式连续会话算子

在普通 Optimize 绑定中设置 `config.session.enabled: true` 后启用。省略和显式 `false` 均使用普通调用。
装配要求启用的算子实现 `session_scope(ctx)`。算子提供单对象或角色的稳定键并组织请求；框架提供运行、阶段、绑定与修订身份，
Worker 以这些身份及作用域定位会话，负责租约、交付工作区和回执。通用 Scope 校验仍在候选导入路径生效。

`session` 必含 `directory/scope_id/backend/model/input_fingerprint/driver`，可选
`history_policy/adapter/bundle_digest`。目录为宿主 run 自有持久目录，scope 为 16–128 位唯一安全标识，
输入摘要为宿主计算的固定任务、数据和 Scope 的 SHA-256。算子将 scope、输入摘要、模型、Driver 配置、Optimize 配置与实现摘要绑定；
绑定变化必须新建会话。每次候选父本另行记录，允许 Select 换父本或回滚。

组合 ACE 时，Optimize 配置可额外声明 `optimization_object: {kind: instruction, paths: [相对文件路径]}`，
只接受单个规范相对路径。该声明参与会话绑定并进入任务提示，Kernel 提供的 `ace_phase` 同样进入提示；
这只适配 ACE 的对象声明与阶段传递，不替代所选 Optimize 策略或任务 Filter 的语义检查。
该字段可在启用会话的 AgenticMutator 绑定中使用。

同 scope 只允许一个 POSIX 文件锁持有者。状态为 `ready/active/blocked`；派发前持久化 active，
Worker 用 `call_key` 去重。一个 attempt 内的不同 key 可顺序执行。回执也保留 `attempt_id`，供归档和批量候选限制使用。允许普通 `attempt-N`、ACE `attempt-N-tally`、反思与整理身份；
`attempt-N-candidate-M` 并行 sibling 需要 verified fork，当前不支持。
本轮交付失败不等于会话不可续接：所属进程及其受管范围均确认结束，且原生身份、模型、项目目录与历史校验通过时，失败回执可声明 safe_to_resume=true；本轮仍失败并保留父版本，下一新 attempt 使用当前父本继续同一会话。缺少可信停止证据、身份/历史冲突或进程清理不确定时仍阻断。
原生已完成且停止安全、但 Scope 导入失败时，仅把该 attempt 标为 failed，会话仍可继续；候选是否接纳由平台决定。

成功交付必须带 schema/scope/binding/backend/attempt/call_key/sequence 一致的回执、同一原生会话 ID 及 `safe_to_resume=true`。
回执只由受信宿主 Driver 产生，状态文件原子替换并拒绝符号链接；这不是同 UID 对抗沙箱。
`session-continuity` 记录实际身份、恢复标志、历史证据与进程生命周期。
用量仍按通用外部 Agent 的 incomplete 回执处理，不修改已有预算与晋升约束。

### Driver 扩展接口与 Jiuwen

`SessionDriver` 提供 `normalize_config`、`run_turn`、`capabilities` 和可选 `implementation_files`。
Driver 源及额外运行依赖参与摘要绑定；扩展必须是宿主显式配置的可信 Python `adapter.module/name`。
仅内置 `jiuwenswarm`，其他 backend 未适配时立即拒绝，禁止退回独立会话。

Jiuwen 使用 S-19 既有 Target 桥的固定 JiuwenSwarm/Core pin、源验证、启动入口和 ProcessRun；
首次 run 不传 session ID，后续携带同一 ID、同一持久数据目录，并用只读 `session.get` 核查持久历史。
Agent 定义稳定。Jiuwen 首次绑定的项目目录不可变，Driver 因此使用会话自有的 `native/workspace`；
每轮先核查既有 checkpoint，再完整重置该目录为 CO-RSI 当前父本的新暂存内容，并映射任务中的工作区路径。
原生模型配置提供显式 alias，`session.get.model` 按单模型配置对应的精确选择键 `session.model + "#0"` 校验；
宿主 checkpoint 继续保存实际服务模型名，不能把 alias 或其他选择键视为同一模型。
旧对话产物不会自动复制覆盖父本。完成后确认消息数增长、稳定目录绑定、模型、协议终态与所属进程停止，
先保存已核实的历史 checkpoint，再扫描完整产品并复制回本轮通用暂存区；交付扫描或复制失败不撤销已验证的会话停止与连续性。扫描拒绝 symlink、特殊文件和超限产品；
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
配置示例、各层时限开销及旧归档范围见[连续会话配置](../../../corsi/orchestration/README.md#显式连续会话-optimize)。


原生超时且协议未提供可验证会话身份时，仅在每次 ProcessRun 都明确 process_exited/scope_assigned/scope_closed=true 且 cleanup_error=null 后，才将当前运行持有且设备号/inode 未变化的 native 目录原子移入同级 failed-turns/ 留存。失败回执声明 reset_session=true 与 safe_to_resume=true；SessionManager 复核停止证据后清除原生会话 ID，保留失败 attempt 并递增序号，使下一新 attempt 从当前父版本建立新原生会话。归档失败、目录替换或停止未确认仍 blocked。此路径不重放同一 attempt，不接纳失败候选，不删训练/历史证据，也不自动修补旧 blocked 状态。


通用 Agent 诊断的临时工作区须预建空 `.diagnosis/REPORT.md` 并将其列为唯一可编辑输出，使只允许修改已有文件的 Worker 能完成交付。父产物及任务上下文保持只读；报告不进入父快照。父快照含保留目录仍拒绝，空报告仍是交付失败。[仅能编辑已有文件的 Worker 写入预建报告的回归](../../../tests/unit_tests/orchestration/common/test_generic_artifact_operators.py)见 `test_diagnosis_report_is_writable_with_existing_file_only_tools`。


## 可信任务会话服务

AgenticMutator 的 session_service 缺省 None；显式引用 {module,name,config} 的可信工厂时，按 (workspace,state,candidate,ctx,config,timeout,max_bytes,uid) 参数创建平台 callable。工厂返回服务的 instructions() 注入真实任务文件，受管监督循环调用服务，默认不自动提供网络或测量。benchmark_measurement 布尔开关复用编排既有端口，将冻结 Benchmark 配置仅传给平台上下文。服务代码及声明的 implementation_files 进入实现摘要，改变后新建运行。

可选 validate_delivery(after) 在 Agent 成功退出且扫描完成之后、任何候选写入之前执行；失败沿用受管 Optimize 失败，不导入部分源码。可选 trusted_directories() 仅为 WorkSwarm 原生工具增加公开 sidecar 的精确路径；私有服务目录不授权。容器 sandbox 不支持宿主会话服务。未配置服务的现有 Agent 行为不变。

平台交付规则允许显式服务授权的公开编译、正确性与探针请求，不授权 Agent 直接操作私有 checker、服务器或自行晋升；诊断主工作区仍只写报告，独立探针仅写服务给定的外部目录。具体领域协议、回执与交付门槛由 Benchmark/任务服务维护，通用模板不识别 CANN 字段。

## 树探索阶段输入

AgenticMutator 在提示词中提供非空 ctx.inputs，ArtifactAgentDiagnoser 的报告工作区交接保留这些输入。树探索的公开树、branch_slot、parent_reason、selected_parents 可以同时供诊断和实现读取。选择 Agent 同样复用受管执行、UID 隔离和交付导入，只有报告输出可写。

## 联合诊断文件上下文

受管诊断绑定对每个 joint_branches 父本分别加载 ScopeView，核对其 Train 反馈身份和条件，并通过 operator_feedback 清理私有评分调用。联合 Agent 在 joint-context/parents/<slot>/ 读取实际文件，在 joint-context/manifest.json 读取全部反馈和演化树；源码不再重复转为提示词字节 dump。交付在 Agent 与调度绑定两侧校验，分支诊断由共同报告派生，记录来源 call_key 和槽位。

## 联合诊断一次返修

联合 Agent 保存 joint-diagnosis-delivery 原文，结构校验在调度侧、阶段提交前完成。调度拒绝仍保留真实执行与用量，允许通过限定 allow_rejected 的制品读取能力取得原交付反馈。只对 Diagnose 的已完成执行且 InvalidOperatorOutput 终态开放，不开放执行失败的任意制品。原文反馈限制32,000字符并标注截断，修复必须重交完整联合计划。


## 隔离生成 Agent 的只读资源共享

Linux root supervisor 管理、配置正数隔离 UID、且非嵌套 container sandbox 的 AgenticMutator，将 Scope 明确为 readonly 的 `context/` 文件暂存到 supervisor 拥有的内容寻址只读缓存；各工作区仅保留指向对应文件的链接。普通非隔离 Worker 沿用独立文件副本。缓存存放在运行环境临时目录，容器删除后随容器清除；不上传评测服务器。源码与可编辑文件始终独立，不跨 Agent 共享写入。

共享文件与缓存目录必须由 root 拥有且 Agent 不可写；UID 准备不得跟随链接 chown。交付扫描仅允许本次 supervisor 登记的精确链接目标，并核对原始字节、文件额度和最终 Scope Diff；其他符号链接仍拒绝。共享仅减少运行文件复制，并不免除快照身份、交付正确性或越权变更校验。


共享缓存须在安全归属检查后显式设置目录0755，不能依赖mkdir的mode绕过生产umask；文件保持root只读。Probe与交付等所有工作区消费者通过同一staging登记表验证共享链接，未登记链接拒绝。验收必须同时验证隔离UID实际可读、不可写及完整探针到交付回执的组合路径，不能仅分别测试普通文件探针与共享暂存。


## 大段证据的会话文件交接

通用AgenticMutator对Scope、路径权限、诊断、历史、交付说明和阶段输入逐块控制内联长度：超过8192字符的块完整写入受管state/evidence-*.txt，启动prompt引用绝对路径并要求按需读取。保留全部内容，不写入候选工程；UID隔离在启动前按会话state转交访问权限。该机制降低初始上下文压力，不保证外部后端压缩器自动恢复执行。


## WorkSwarm原生用量旁路

受管执行结束后，从state归属UID对应Agent home下本次session_id的session_token_usage.sqlite3只读提取usage_events，以request_id去重，将可用provider输入/输出Token发布为native-usage小产物。字段缺失和无数据库保持未知，不由日志或上下文长度估算。读取器参与实现身份，不修改已有冻结运行。

## 阶段 Benchmark 工具

工具模式使用 `benchmark_tools` 显式授权。已选 Benchmark 注册具名工具的声明与真实处理函数。框架按阶段选择工具，每次调用将 Agent 参数传给 `handler(arguments, *, context)`，由框架注入工作区、候选访问能力、冻结 Benchmark 配置、截止时间、预算状态和记录能力。Codex 通过专属 MCP 服务追加工具，Pi 通过原生扩展注册工具并核对会话清单。Pi 工具模式要求隔离 Agent UID。未知工具、无授权调用、重名和不支持的平台沙箱配置在相应边界拒绝。

调用参数、版本、终态和可公开结果随受管执行落盘。仅把与已完成 Optimize 执行绑定的工件交给 Filter。返回有效失败用例时，工具仍返回结构化结果供 Agent 修正，执行错误有独立状态。终态不确定的远端测量保留可核对的派发身份，当前会话停止后续测量。默认 WorkSwarm 入口使用原生逐会话 host tools 的 JSONL 请求与回调协议。
