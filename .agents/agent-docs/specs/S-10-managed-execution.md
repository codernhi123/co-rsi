---
title: 受管执行规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-10-managed-execution
modules:
- managed-execution
files:
- corsi/adapters/shared/task_entry.py
- corsi/substrate/sandbox/gateways/chat.py
- corsi/adapters/worker/agentic/workspace.py
- compose.yaml
- corsi/substrate/execution/supervisor.py
- corsi/kernel/evaluation/managed.py
- corsi/substrate/process/supervision.py
- corsi/substrate/process/_parent_guard.py
- corsi/kernel/scheduling/coordinator.py
- corsi/substrate/process/process_scope.py
- corsi/kernel/dispatch/worker_events.py
- tests/unit_tests/kernel/test_worker_events.py
- corsi/adapters/worker/agentic/cli.py
- corsi/adapters/shared/experiment_broker.py
- corsi/adapters/shared/broker_task.py
- corsi/substrate/sandbox/broker.yaml
- corsi/substrate/sandbox/local_broker.py
- tests/system_tests/substrate/sandbox/test_experiment_broker.py
updated: '2026-12-02'
---


# 受管执行规约

实施决策、验证及遗留见 [broker-sandbox（当前设计）](../designs/D-20261114-sandbox/design.md)、[stage-timeouts-retries（当前设计）](../designs/D-20261105-managed-execution/design.md)；本规约不以测试记录代替契约，也不重复维护开发进度。

本规约定义单次受管调用的执行边界、启动、结束确认、结果获取和恢复查询。算子阶段、Target 执行与 Benchmark 判分共同使用这一能力；它们各自的业务重试和终态由调用方管理。

原生 Agent 的 POSIX ProcessRun 使用独立进程组和父进程管道守护。正式 Worker 给出本次执行的 child-scopes 登记目录；守护进程先登记组身份，再启动原生命令。外层 Worker 死亡时管道关闭，守护进程杀死所属组；正常结束时 ProcessRun 沿用组清理并移除登记。ProcessExecutor 在发布结束确认前同时等待其原 Worker 组与仍登记组全部无存活进程，无法确认时保持 ExecutionUncertain。该机制管理框架启动的进程，不是限制候选任意系统调用的 OS 沙箱。

## 1. 范围与责任

ProcessExecutor 管理所属执行及其后台子进程的生命周期，保存可用于恢复核对的执行结果。调用方分配执行身份，提供已确定的输入、时限及可选工作区，并负责结果的业务校验和正式提交。具名 JSON 产物随相应 execution 发布。上层只从成功提交的生产调用读取，核对文件摘要，并将其关联到调用结果。产物访问与阶段可见性见 [S-21](S-21-orchestration.md)。

运行调度与阶段恢复见 [S-07](S-07-kernel-runtime.md)，评测项恢复见 [S-05](S-05-evaluation-engine.md)。文件物化见 [S-02](S-02-snapshot-management.md)，持久证据保存见 [S-04](S-04-version-records.md)。

### 1.1 执行档位

档位、载荷及权限边界由[沙箱 S-28](S-28-profiles-and-payloads.md)维护。process 不提供安全隔离，restricted 当前不可用；调用方不得静默扩大权限。容器生命周期见[沙箱 S-31](S-31-broker-lifecycle.md)。

## 2. 对象与不变量

`execution_id` 标识一次实际执行，与 run、attempt、evaluation 的逻辑身份分开。重执行使用新执行身份；对原身份的恢复查询用于核对已有执行。阶段与评测项的执行序号由其调用方持久化。

请求携带实现描述、方法、参数、可选工作区及模型配置。返回结果携带执行身份、状态和可用结果；失败时保留原因、恢复分类及可取得的事实。具体结构与序列化类型见 [supervisor.py](../../../corsi/substrate/execution/supervisor.py) 与 [worker.py](../../../corsi/kernel/dispatch/worker.py)。

- **I-1** 相同执行身份不能绑定不同的逻辑请求。
- **I-2** 结果文件存在与旧执行已结束是两个条件，恢复须分别核对。
- **I-3** 无法确认旧执行停止时报告执行状态不确定，调用方不得启动替代执行或清理其资源。
- **I-4** 执行成功不等于阶段提交、评估完成或版本晋升；业务提交由调用方负责。

## 3. 接口与结果

接口由 `ProcessExecutor(directory)` 提供。目录隔离执行记录，实例由内核持有；适配器通过受管评估桥接层调用同一执行能力。

### 3.1 启动与等待

`execute(execution_id, operator, method, args, *, timeout, deadline=None, workspace=None, model=None, kwargs=None, cancelled=...)` 同步等待本次执行得到可确认的结果。`timeout` 必须为有限正数，单位为秒；`deadline` 是可选的绝对截止时间。有效截止时间不晚于单次超时和传入总截止时间中的较早者。

同一身份已有请求时先核对实现描述、方法、参数、工作区及模型配置；不一致时报身份冲突，一致时走恢复查询，不启动第二份执行。重新请求原执行不延长其已保存截止时间。

返回完成结果表示所属执行已确认结束且结果可供调用方校验。返回失败结果保留错误原因和执行事实，调用方决定是否恢复；参数非法、记录异常或执行状态不确定可以显式抛错，不能统一解释为可重试失败。

### 3.2 结束事实交接

执行器向上层交付已知的实际启动时间、结束时间、退出码及终止原因，关联原 execution_id；没有取得的信息保持未知。业务调用结果与进程退出事实分别表达，不能以退出码零替代业务成功。返回结果的 `execution` 字段关联这些结束事实，阶段与评估保存时沿用该字段；旧结果没有该字段时不改写原记录。

执行收尾采用独立有限等待窗口：关闭接纳、回收直接子进程、读取登记后的成员核验分别计时（当前各5秒），不让前置持久化消耗后续观测窗口。仍须接纳关闭、直接子进程已回收和两次完整空观测；恢复缺少结束证明时仍失败关闭，不重写旧执行结果。原因与反例见[独立收尾窗口](../notes/N-20261118-independent-cleanup-windows.md)。

### 3.3 查询与核对

`recover(execution_id)` 核对原执行归属、结束事实及结果关联。不存在对应执行目录时返回 `None`；已有执行但仍占有执行锁，或缺少结束确认时，报告 ExecutionUncertain。已结束且有有效结果时返回原结果，重复查询不重复执行。

`reconcile()` 核对执行目录中已有请求的执行状态，任一执行无法确认结束时报告异常。此入口不自行重试业务操作。执行身份或结果身份不一致时明确报错。

### 3.4 公共沙箱载荷与 Container Broker

请求与载荷约束见[沙箱 S-28](S-28-profiles-and-payloads.md)，资源身份及恢复见[沙箱 S-31](S-31-broker-lifecycle.md)。

从源码检出自动准备镜像时，Broker 将 `src/`、`library/`、`adapters/`、`config/` 和 `examples/` 下经过筛选的常规文件复制到临时 Docker 构建上下文，并加入 `pyproject.toml`、`uv.lock`、`LICENSE`、`Third_Party_Open_Source_Software_Notice.txt`、`.dockerignore` 和 `corsi/substrate/container/runtime/Dockerfile`。上下文排除文档、插件、测试、研究实验目录、本地凭据和缓存。必需入口缺失或类型不符时报告相对路径。Broker 按相对路径、文件权限和内容计算摘要，并在构建前核对临时副本；根许可文件变化也改变镜像身份。通过 wheel 安装时使用发布镜像的查找方式。已有运行恢复依据归档的镜像身份。

### 3.5 公共模型网关（目标契约）

此标题保留历史入链；当前网关、受信出口与用量边界见[沙箱 S-28](S-28-profiles-and-payloads.md#3-网络网关与用量)。本节不再把旧方案目标作为独立的现行规则。

## 4. 结束、取消与资源生命周期

超时、取消或调度者异常退出时，受管执行需要结束所属进程及其后台子进程。执行器确认退出后才提供可安全处理的结束结果；运行锁释放、PID 数值和阶段终态缺失均不能单独证明执行已经停止。

调度者中断后，已保存的完整结果只有在所属执行结束得到确认、身份匹配且结束状态允许复用时才能交付。没有可复用结果时返回失败或状态不确定；是否允许安全重执行由内核或评估策略决定。声明可重试的 Worker 可以在恢复前提成立后登记异常退出重试许可。只有所属进程和沙箱清理得到确认、执行异常退出且结果文件缺失时，执行器才据此标记可重试。取消、超时和已有终态继续按原规则处理。

工作区由调用方准备并持有。执行停止且必要输出和正式诊断产物已保存后，调用方才可清理临时资源；被正式记录引用的产物保持可读。日志保存采用 [S-14](S-14-runtime-logging.md) 的非致命语义，不能因日志文件失败阻止进程回收或正常结果提交。重执行从已确定的父本或任务初始状态准备新工作区，不在未提交的半成品上继续修改。

### 4.1 范围关闭与结束证明

以下增量沿用 [Runtime 设计（当前设计）](../designs/D-20261105-kernel-runtime/design.md)。执行器通过 admission 锁关闭启动入口，在所有已接受登记完成后执行两次完整空观测。

范围管理者管理本次 Worker 及已登记子范围。在途登记是关闭前已经接受、尚未完成或撤销的登记请求。启动与登记受同一范围状态约束；关闭后不能凭此前的许可启动新进程。

| 状态 | 处理规则 | 转换条件 |
| --- | --- | --- |
| 开放 | 接受登记申请；原生 Agent 子范围先登记再启动 | 收到结束、取消、超时或调度者退出信号后停止接收 |
| 停止接收 | 拒绝新申请；已有登记完成或撤销；尚未启动的进程取消启动，已启动的进程完成归属登记并纳入清理 | 所有在途请求已处理，启动入口已关闭 |
| 终止中 | 终止范围内 live 成员并完整观测；发现成员时重置空观测计数并再次终止 | 连续两次完整观测为空，且直接子进程已经回收 |
| 确认空 | 保存结束证明，关联 execution_id 与范围身份 | 证明保存成功 |
| 关闭 | 允许调用方按归属清理资源 | 后续查询读取已保存证明 |

关闭后的新申请被拒绝；绕过关闭规则完成登记或启动属于违约，管理者尽力终止已知成员并报告未确认。正常完成此前已接受的登记不属于新申请。子范围只有在终止得到确认后才能注销。

完整观测要求平台查询成功、结果未截断、数据可解析，并覆盖全部登记范围。Linux 使用 /proc，macOS 使用 libproc；ps 回退同样满足完整性要求。权限错误、解析错误及查询失败保留为未知，不能计为空。僵尸不计 live，但直接子进程仍须由父进程回收。登记来源、范围 ID 与进程身份必须可关联，PID 数值或旧进程组号不能单独证明归属。

正常返回、异常、超时、取消和调度者退出都执行相同的终止与回收流程。清理使用独立于业务 deadline 的有限期限；业务超时不能跳过回收。期限耗尽仍未确认时报告 ExecutionUncertain，保留范围登记及诊断，阻止替代执行和资源清理。独立清理期限默认 5 秒，使用单调时钟计时。

结束证明记录格式版本、execution_id、平台后端、范围身份、完整观测次数、连续空观测次数、最后观测、直接子进程回收情况、残留、错误及确认状态。只有关闭登记、处理完在途请求并满足终止条件的证明，才能支持恢复继续；result.json 和退出码不替代该证明。具体持久化字段拼写随实现固定，以上语义为必需内容。

Windows 使用 Job Object 管理进程范围。Supervisor 先加入绑定其生命周期的 Job，再启动挂起的 Worker。Worker 加入本次调用的 Job 后才恢复执行，后代沿用 Job 范围。结束时终止本次调用的 Job，由 Job API 两次观察到活动进程数为零，再确认直接子进程已退出。Job 加入或查询失败时保留执行状态不确定。

POSIX 调度者将已锁定的描述符交给 Supervisor。Windows 调度者持有单独的派发锁，Supervisor 独立持有执行锁，并通过继承的管道检测调度者退出。恢复需要取得执行锁并读到结束证明。调度者退出后，Supervisor 按原执行身份收尾。

### 4.2 旧结束记录的重新检查

旧 finished.json 缺少上述证明时，恢复先尝试检查当前状态，不仅因缺少字段拒绝。recover 按下列规则处理，并将本次复查单独保存到 termination-recheck.json。

1. 在原运行所有权内核对执行锁、原请求、Worker 身份和全部子范围登记，阻止并发恢复及新启动。
2. 通过可追溯的原归属信息确认旧 Worker 与全部受管子进程已结束，并满足本节完整观测及回收要求。旧锁已释放或一个 PID 不存在，都不足以单独得出结论。
3. 检查通过后，单独保存本次复查时间、原记录关联、观测结果及结论，再继续原恢复流程。原 finished.json 和业务结果保持原样；复查只证明现在可以继续，不补写过去的检查历史。
4. 发现仍在运行的旧成员、登记不完整、归属无法核实或探针失败时，报告 ExecutionUncertain 并保留现场。复查不启动替代业务，也不凭无法确认归属的 PID 杀进程。

报告读取按 S-12 保持只读，不触发本节复查或写入。复查通过只满足执行结束前提；配置身份、结果身份、剩余预算及业务恢复条件仍按各自规约核对。

### 4.3 沙箱资源生命周期与失败

执行器在所属 Worker 已确认结束后，按原 sandbox-scopes 核对清理与审计；任一交接无法确认时保持阻断。两个完成点、故障处置和恢复动作由[沙箱 S-31](S-31-broker-lifecycle.md)维护。

## 5. 适用限制与兼容性

当前代码包含 POSIX 进程组与 Windows Job 分支，平台结束机制见第 4.1 节；旧版“正式执行不支持原生 Windows”的描述不再代表代码分支现状，支持环境和实测范围须以对应版本的发行说明及验证证据确认。macOS 使用 libproc，Linux 使用 /proc；原生后端不可用时，ps 回退仍须提供完整枚举。平台行为验证记录见 [Runtime 与预检实施记录（当前设计）](../designs/D-20261114-doctor/design.md)。脱离受管进程组的守护进程不在当前结束保证内。执行器不提供 OS 文件系统沙箱；Scope 的接口权限和提交检查不能据此扩展为进程隔离保证。

物理执行不具备通用的恰好一次保证。外部请求可能已经生效但结果未保存，调用方须依据操作的可重复性处理。执行管理不负责撤销远端副作用。

沙箱档位、可信基础、旧实现迁移和凭据边界见[沙箱 S-28](S-28-profiles-and-payloads.md)，不在本规约重复维护。

## 6. 关联与验证索引

取消与 Worker 退出重叠时，确认终止和执行身份后读取 Worker 已发布的回执，保留监督器实际观察到的取消原因。由逻辑调用层处理取消终态。受管成功结果的方法返回时间必须有限且不晚于持久化的 deadline。监督者可在 deadline 后观察到结果，原返回时间仍作为判据。缺失或非法 deadline 的执行记录无法建立可复用的执行边界。

Broker 重试与清理/审计交接见[沙箱 S-31](S-31-broker-lifecycle.md)。procfs读取已枚举PID时的FileNotFoundError/ProcessLookupError同等视为进程消失，其他错误及两次完整空观测要求保持不变。

技术实现见 [持久化执行与中断恢复方案（当前设计）](../designs/D-20261105-kernel-runtime/design.md)。验证需要真实进程：超时或取消后所属执行结束；主进程退出后后台子进程仍能回收；调度者退出后的完整结果可以查询复用；缺少结束确认时阻止重执行和清理；同身份不同请求被拒绝。

验证入口为 [执行器行为测试](../../../tests/unit_tests/kernel/test_execution.py)、[内核恢复测试](../../../tests/system_tests/kernel/recovery/test_kernel_runtime.py) 与 [test_evaluation_resume.py](../../../tests/unit_tests/substrate/test_evaluation_resume.py)。测试执行记录单独保存。

沙箱的载荷、资源归属、网络隔离和真实容器验证入口见[沙箱 S-28](S-28-profiles-and-payloads.md#4-验证入口)及 [S-31](S-31-broker-lifecycle.md#5-验证入口)。旧 SB-01–SB-10 是原设计的验收计划，不能据此声称 restricted 已实现或全部 Task 零挂载。

## 8. 并发执行额度与关联上下文

执行额度限制同时工作的受管执行单元，不等同于全部存活的 OS 进程数。监督进程和等待框架子调用的外层 Worker 不重复计入正在工作的执行额度；等待者仍属于原逻辑调用，数量受 `SearchFrontierQuota`（`loop.scheduling.quotas.search.frontier`）限制。进程/容器的所有权、终止确认和清理职责保持第 4 节不变。独占硬件/节点资源通过 `SqliteResourceLeaseManager` 与 Fail-Closed `ResourceProbe` SPI 实施 WAL 账本租约、`VerifyingRelease` 物理清场核验及 `Quarantined` 隔离；CANNBench 的 `detached_ssh` 脱离会话执行在适配器 `corsi/adapters/target/cannbench/client.py` 内自包含实现（独立 `runner` 目录、远端 `/bin/bash`、`pgid` 进程组终止与 Fail-Closed 空组验证，不设框架级远端守护进程驱动）。

### 8.1 等待子调用时的额度

Filter 发出同步 TrainProbe 请求后，外层 Worker 等待框架返回结果。协调者在服务该请求期间让出外层执行额度，子评估取得同一个 `ComputeSandboxPool`（`loop.scheduling.quotas.compute.slots`）额度；子调用结束后，外层先重新取得额度，再继续执行。资源上限为 1 时仍能完成合法嵌套 Probe。让出额度不会释放原进程所有权或把等待者误标为已结束；取消、超时和父协调者退出仍清理所有受管范围。


Rollout 算子实际退出并取得结束证明后释放其执行额度。尚在进行的后处理可以继续持有逻辑调用，Target 与 grade 各自获得实际执行额度；它们的退出确认分别处理。中断时释放或重新取得执行额度以运行监督证据为准，逻辑完成与恢复由 [S-07](S-07-kernel-runtime.md#72-停止与恢复) 决定。

### 8.2 上下文与执行周期

新格式请求显式携带 run_id、call_id、execution_id 和适用的 trace_id、span_id、parent_span_id。执行重试沿用逻辑调用与 trace 身份，使用独立 execution_id 和执行 Span。Worker 在自身执行目录保存过程事件；执行器在轮询中持续收集，成功、失败、取消和恢复时共用最后收集；收集不依赖正常结果文件。主进程按已保存请求逐字段核对执行上下文后接收，不接受 Worker 通过过程事件提交正式事实。源文件传输位置在目标写入并刷新成功后推进，重读保留 record_id，身份冲突指出具体 execution_id。模型与工具子操作以其调用身份关联执行，不向算法历史开放管理轨迹。

ProcessExecutor.execute 保留同步接口；iterate 为协调者提供可推进的执行周期。关闭周期会关闭原父存活通道并等待监督者清理，不能用 Future 完成或 Worker PID 消失代替已有结束证明。真实并发和探测入口为 `tests/unit_tests/kernel/test_durable_concurrency.py`，进程退出与续跑入口为 `tests/unit_tests/kernel/test_durable_concurrency_recovery.py`。

进程组信号与成员退出竞争时，PermissionError 只有在完整观测确认无存活成员后才可跳过该次信号；直接子进程回收和两次空观察仍需完成。信号后仍有活成员时继续核对至原清理期限，未确认不得替代执行。问题与回归证据见 B_20261117_1543_killpg-exit-race。

## 外部 Agent 的监督与清理

本节承接原 S-19 的嵌套监督、容器执行与 SessionService 条款。Worker 的请求和回执见 [S-15](S-15-agent-components.md#外部-agent-请求与暂存交接)，提示与编辑策略见 [S-08](S-08-basic-operators.md#311-报告式-diagnose-与-agentic-optimize)。

使用嵌套现有 POSIX ProcessExecutor，AgentCommand 的 CLI 继承受管 worker 进程组；外层 scope 注册内层进程组，监督者通过父进程管道处理上级退出，超时和正常退出都清理遗留后台成员。外层 stage_timeout/total_timeout 仍有权提前终止，应按 Agent 时限配置足够开销。

默认仅传递必要系统环境（包含 Agent 自有配置的 HOME/PATH 等），额外变量经 agent.env 显式传入。临时源码与导入权限是能力边界，不宣称 OS 沙箱；外部工具可能有宿主权限，强隔离由用户配置的运行容器/UID wrapper 承担。Codex 的 workspace-write 沙箱需要运行环境支持 namespace，平台不自动绕过。

AgenticMutator 的配置、编辑交接和隔离限制如下：

- **配置：**显式设置 `sandbox: {profile: container, image: 本地镜像, gateway_ref: 网关名称}`。镜像必须包含所选 CLI 和 `/opt/corsi-env/bin/python`，CLI 必须支持网关 chat completions 接口。
- **编辑交接：**每次编辑投送独立 workspace/state；回收后继续执行原 Scope/Diff 与 CLI 完成协议校验。
- **宿主数据：**宿主 SessionService 不跨容器传递；真实模型密钥及宿主 env 白名单不投送任务。
- **支持范围：**`restricted` 未开放；旧配置缺省使用 `process`，该模式不提供安全隔离。

AgenticMutator.session_service(workspace, state, candidate, ctx) 默认返回 None；子类可返回含 instructions() 的平台 callable。说明注入真实 prompt；callable 只在平台 ProcessExecutor.execute(session_service=...) 的监督循环中执行，不序列化进 Agent 请求，不改变通用 Context。CANNBench 的阶段测量使用 `benchmark_tools` 具名接口。通用模板缺省不开放测量。

取消、超时、输出超限和父进程退出触发受管收尾。POSIX Worker 硬终止后，ProcessRun 守护进程根据存活通道关闭终止登记的调用组；监督器无法证明结束时返回 `ExecutionUncertain`。Windows 沿用 Job 管理。结束确认前保留执行范围及证据；确认实际进程或容器结束、收集必要回执后才回收目录。恢复调度资格由 [S-07](S-07-kernel-runtime.md#72-停止与恢复)判断，计量归 [S-06](S-06-call-metering.md)。

## Experiment Broker 传输与收尾

能力协商、固定载荷、可信配置和流结算由[沙箱 S-31](S-31-broker-lifecycle.md#4-experiment-broker-流结算)维护。

### 可信模型流传输

流式协议、回执校验与诊断边界见[沙箱 S-31](S-31-broker-lifecycle.md#可信模型流传输)。原锚点保留供历史引用跳转。

## 大型不可变字节输入

受管wire编码对>=4096字节内容按SHA256在单个payload内去重，buffer使用zlib/raw并声明原长度；解码校验摘要、长度和流结束，重复引用共享不可变bytes。payload自包含，旧inline $bytes兼容可读。恢复对旧新编码按同一编码规范比较语义输入，不覆写旧request。调度器发布后不保留额外编码副本；监督进程仅持有生命周期字段；worker解码后释放编码字段。该约束不改变Scope可见内容，不承诺跨调用去重或恒定磁盘占用。
