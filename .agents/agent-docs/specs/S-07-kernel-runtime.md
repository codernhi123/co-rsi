---
title: 演进运行与恢复规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-07-kernel-runtime
modules:
- kernel-runtime
files:
- corsi/kernel/runtime.py
- corsi/substrate/execution/supervisor.py
- corsi/kernel/state/journal.py
- corsi/kernel/evaluation/managed.py
- corsi/algorithm/rrsi/orchestrator.py
- corsi/algorithm/rrsi/operators/_rrsi.py
- corsi/kernel/scheduling/coordinator.py
- tests/unit_tests/kernel/test_durable_concurrency_recovery.py
---


# 演进运行与恢复规约

实施决策、验证及遗留见 [stage-timeouts-retries（当前设计）](../designs/D-20261105-managed-execution/design.md)；本规约不以测试记录代替契约，也不重复维护开发进度。

本规约定义串行演进尝试、阶段提交、评测项续跑、执行所有权和停止语义。内核组合各底座并落实算子决策，以正式记录恢复进度。

独立冻结评测通过公共 PreparedRun.evaluate_frozen，要求 max_attempts=0，在原所有权锁内固定 run:mode=frozen_evaluation，仅调用既有 Evaluator 评根快照的 Test；不执行 Train/Validation/Worker，不进入尝试/选择循环。保存正常初始化身份、截止时间、用量和固定 frozen-test 评测，完成原因 evaluation_only；预算/取消未处理完为 evaluation_incomplete。模式不能与演进互换，恢复复用原调用与计量。显式源 Prompt 迁移仍由准备层负责，内核不导入另一运行的题目或 Worker 事实。

## 1. 范围与职责

本规约适用于已确定算子、适配器、文件范围与停止条件的单阶段运行。相邻职责通过关联规约衔接。

## 2. 核心对象与不变量

Kernel 持有运行配置和执行所有权，运行记录提供恢复依据。默认尝试循环和六步顺序由 DefaultOrchestrator 通过 OrchestrationRuntime.call 推进，Kernel 承担各阶段的受管执行；population 由 PopulationOrchestrator 推进，multi_candidate 由 MultiCandidateOrchestrator 推进，OPRO 由 OPROOrchestrator 推进，ACE、AHE 的任务流也由 Library 中的对应编排通过框架 runtime 推进。编排接口及迁移边界见 [S-21](S-21-orchestration.md)。执行器的独立生命周期由 S-10 维护。run 可包含多个 attempt，每个 attempt 可产生多个 evaluation；快照保存文件身份，记录保存执行与采用事实。

### 2.1 运行、尝试与评估关系

`run` 表示一次完整演进运行，承载运行配置、版本集合、累计开销和停止条件。`attempt` 表示一次逻辑改进尝试，从 Select 开始，到接受、拒绝、无修改或最终失败结束。同一 run 可以包含多个 attempt，首版同时只推进一个。

`evaluation` 表示对一个快照按固定计划开展的评测，必须关联 `run_id` 和 `snapshot_id`。由某个 attempt 发起时再关联 `attempt_id`；根版本基线和最终 Test 审计可以没有 attempt。一个 attempt 可以产生零次或多次评估。

产生关系与使用关系分别表达。后续 attempt 复用已有评估时保存引用，不改变原 evaluation 的归属，不重新计入原评估消耗。未结束的运行、尝试和评估恢复时分别沿用 `run_id`、`attempt_id`、`evaluation_id`。实际重执行使用递增执行序号，实际模型请求沿用计量规格的独立调用标识。

### 2.2 不变量

- **I-1** 同一 run 只有一个调度者，首版同时只推进一个 attempt。
- **I-2** 已提交结果复用，未确定结果先核对执行；未确认旧执行停止时不得启动替代执行。
- **I-3** 已持久化终态不重开；恢复沿用逻辑身份，实际重执行单独编号并消耗恢复额度。
- **I-4** run、逻辑阶段与 evaluation 的固定截止时间、恢复计数及已发生开销跨重启保留；重试不得刷新阶段时限。

## 3. 接口与行为

`Kernel.run(root)` 初始化或恢复运行，返回已保存的运行结果；`Kernel.audit(snapshot_id, evaluation_id=...)` 为明确选定版本开展独立 Test 审计。执行的启动、终止和恢复查询通过 [受管执行接口](S-10-managed-execution.md) 完成。阶段事实由 Journal 与 Archive 协作保存，语义以以下提交顺序为准。

定义入口：[runtime.py](../../../corsi/kernel/runtime.py)、[worker.py](../../../corsi/kernel/dispatch/worker.py)、[supervisor.py](../../../corsi/substrate/execution/supervisor.py)、[journal.py](../../../corsi/kernel/state/journal.py)、[evaluation.py](../../../corsi/kernel/evaluation/managed.py)。

### 3.1 初始化与六步推进

[S-11](S-11-recipe-assembly.md) 定义运行身份、生效配置、根快照与任务准备的提交边界。统一入口完成这些准备后交给 Kernel，初始化与运行推进使用同一所有权；初始化恢复不能重置已有截止时间。直接构造 Kernel 的旧场景调用仍由场景提供这些对象。

启动时，内核校验算子、适配器、Scope、预算和停止配置，保存运行身份及影响行为的配置和实现身份。创建根快照并完成正式 Validation 基线评估；全部计划项按 S-05 取得实际判分或失败计分、报告校验并保存成功后，将根版本作为可用父本进入循环。基线可以包含失败计分，报告保留原始失败事实与实际判分覆盖率。初始化的已提交事实也参与恢复，不因重复启动创建第二份根版本或重复完成基线。

每次新 attempt 在 Select 前分配身份，保存开始事实并固定本次 Scope。内核按以下顺序推进，每个算子输出通过结构和语义校验后才供后续步骤使用：

1. Select 从底座提供的可选父本中选择父本。
2. Rollout 提出 Train 观察计划或复用请求，底座校验后执行或读取有效结果。
3. Diagnose 产生诊断，保存供 Optimize 使用的产物。
4. Optimize 修改候选工作区；底座计算实际 Diff、校验 Scope 并保存合法候选。空 Diff 形成无修改终态。
5. Filter 决定是否进入正式评估；拒绝时保存尝试终态。
6. 底座完成正式 Validation 评估并校验完整性和可比性，再由 Gate 决定接受或拒绝。

父本缺少当前条件下的可比 Validation 报告时，内核安排相应评估；报告取得后按 S-05 校验，无法形成合法报告则记录失败。

候选生成、评估完成和晋升分别记录。Gate 接受后，候选、评估产物及关联事实就绪，内核才保存接受终态；持久化成功后候选进入可选父本集合。下一次父本仍由 Select 选择。语法检查、快筛和接纳阈值由算子策略定义，内核负责执行顺序与结果契约。

### 3.2 幂等行为与执行次数

同一逻辑身份的重复请求不得重复产生正式效果。运行中的同一 run 返回已有状态而不启动第二个调度者；可恢复的 run 继续原进度；已经结束的 run 返回已有结果。attempt 已提交阶段不重复执行，evaluation 已完成项不重复评分或增加样本数，接受终态不重复晋升。

同一标识必须对应同一份逻辑请求。复用 `evaluation_id` 却更换快照、任务计划或判分规则等情况，报告身份冲突。正式保存使用 S-04 的记录幂等机制。

幂等保证覆盖已提交结果及正式状态，不承诺远端请求物理上只发生一次。模型请求可能已执行而响应未保存；核对后仍需重新请求时，保存新的执行与调用事实，并计入实际消耗。外部操作不能安全重复时，停止自动重执行并报告原因。

演进的父本评分与 Rollout 缓存只使用内核评估事实。使用方发起的显式评估保留独立用途标记，不改变这些选择依据；其用量仍纳入同一运行的累计预算。命令行与手动评估入口见 [S-12](S-12-unified-cli.md)。

## 4. 生命周期与跨模块交接

以下条款定义操作顺序、持久化完成点和失败后的责任归属。

### 4.1 阶段提交与恢复依据

正式阶段记录是恢复依据，内核从记录重建执行位置。运行进度不依赖另一份必须与事实记录同时提交的当前阶段文件。阶段提交顺序为：保存执行开始事实、执行、校验输出并保存产物、保存完成记录，再进入后续步骤。完成记录携带继续执行所需的结果引用。

阶段结果以 `stage_result` 登记，显式携带 `attempt_id`、`stage` 和状态，引用已保存的结果产物。Filter、Gate 保存接受或拒绝状态及理由；阶段失败保存失败原因和已有执行证据。结果已保存而阶段记录尚未提交时，恢复补齐原记录后继续，不重新执行算子。重复提交沿用记录标识，查询可以直接按尝试和阶段取得结果。

ACE 和 AHE 在 `attempt_started.parent` 登记 current，GEPA 在 Select 成功后保存 `attempt-N:parent`。候选谱系、后续调用和失败收尾以本次登记的父快照为准。历史记录可读取旧 Select 或尝试终态中的父本。

各阶段保存已经确定的业务输入和结果：父本选择、Scope、算子配置、Rollout 任务和适用的随机种子、复用引用、诊断、候选快照与 Diff、Filter 结果、评估关联和 Gate 决策。恢复时重建临时工作区和阶段能力，沿用这些业务事实。需要序列化的是阶段输入和产物，不保存 Python 调用栈或运行中的客户端对象。

默认串行编排恢复已登记的 Select 调用时，沿用原调用中的版本摘要，并核对可选快照及顺序。后来取得的父本 Validation 评分用于后续决策。

恢复请求先核对运行配置及实现身份。发现影响行为的算子、适配器或配置变化时报告不匹配，不静默将新逻辑用于旧 attempt。已有完成记录的阶段直接复用；已经保存接受终态时，重建可选父本状态，不重新执行 Gate 或重复晋升。

### 4.2 未提交结果与中间续跑

执行结果先原子保存，携带所属 attempt、阶段和执行序号，随后由内核校验并提交阶段完成记录。若进程在结果保存后、完成记录提交前退出，恢复流程核对执行状态、结果完整性及关联；通过原阶段校验后继续提交。仅有文件或候选目录存在，不能推断阶段已经完成。

恢复按实际已保存内容处理：

- 已提交阶段：读取结果，继续下一步。
- 有完整执行结果但未提交阶段：核对并完成提交，无需重跑算子。
- 没有可复用结果：确认旧执行结束后，仅在 §4.3 的安全重执行条件全部满足时重新执行。
- 执行状态或外部副作用仍不确定：先核对，不将缺少本地终态直接当成没有执行。

Optimize 的结果还需经过实际 Diff、Scope 和快照校验。没有有效候选可提交时，保留旧执行证据，仅在满足安全重执行条件时从原父本重新物化工作区再执行，不在未提交的半成品上叠加修改。

未结束的 evaluation 可以继续已固定的评估计划，保留已完成项的判分或失败计分及原始状态。目标输出已保存而判分未完成时只执行判分。已经保存评估终态后保持原结果，后续独立重评使用新的 `evaluation_id`，不覆盖原失败报告。

### 4.3 有限恢复与计数

新建 attempt 时占用一次演进尝试额度；同一 attempt 内的恢复不增加该次数。接受、拒绝、无修改和最终失败均保留在已启动尝试计数中。达到最大演进尝试次数后停止新建 attempt，已有未结束 attempt 仍按其恢复额度和其他停止条件处理。

非评估阶段沿用全局 `loop.max_retries`，默认额外恢复两次，设为零时禁用，不新增按阶段 max_retries。仅当旧执行已确认结束、无可复用结果、故障明确可安全重复、算子声明 `retry_safe=true`，且剩余次数与原阶段 deadline 均允许时才能重执行。阶段超时是停止条件，不自动重试。恢复沿用原阶段输入，保存每次执行序号、原因和结果。策略拒绝、无修改、Scope 越权、无效算子输出及需要修改配置才能解决的错误不自动重试。

评测项恢复由 S-05 管理，内核不再套用整批评估重试。模型客户端的内部重试与阶段恢复分别说明，避免无约束叠加。预算耗尽、用户取消、阶段或总截止时间到达、执行状态不确定均不得借设施故障重试绕过。preparation 继续使用全局 `loop.stage_timeout` / `loop.max_retries`，不读取六阶段覆盖，不新增独立 preparation 配置。

执行序号和恢复计数在执行开始前持久化。若开始记录已保存但无法证明实际启动，核对后需要重跑时使用下一序号，并占用恢复额度；重复提交原执行结果不消耗恢复次数。进程重启不刷新计数。

### 4.4 调度所有权与执行交接

同一 run 只有一个调度者持有运行锁；重复进入正在运行的 run 返回已有运行状态。获得调度权后，内核先按 [S-10](S-10-managed-execution.md) 核对遗留执行，再决定复用结果或申请新执行。

内核负责为新执行分配序号、固定阶段输入和准备工作区；执行器负责所属执行的启动、等待与结束确认。执行状态不确定时内核停止推进。临时资源与持久证据按 S-10 的责任划分处理，随后由内核提交业务结果或失败终态。

执行结束按 [S-10 §4](S-10-managed-execution.md#4-结束取消与资源生命周期) 处理。旧记录缺少结束证明字段时，按 S-10 §4.2 复查，确认该旧执行及其全部受管子进程、登记范围已结束后才继续。无法确认时 Kernel 保留现场并停止推进，不分配替代执行。复查通过仍须核对原身份、结果及预算，不改变阶段恢复与提交规则。

### 4.5 截止时间、预算与原始记录

run 和 evaluation 配置总时限时，在各自开始时确定固定截止时间并持久化。重启、恢复和等待均不延长截止时间，停机时间包含在内。评测项时限仍由 S-05 管理，不得越过适用的 run、evaluation 截止时间；六阶段时限按以下契约固定，不因新 execution 重新计时。

`loop.stage_timeout` 保留全局默认；`loop.stage_overrides` 按阶段覆盖 timeout，允许 select、rollout、diagnose、optimize、filter、gate，推荐仅为 diagnose/optimize/filter 配置。未覆盖阶段继承全局，配置结构与校验归 S-11。

每个 attempt 的逻辑阶段首次执行前，Kernel 固定 effective timeout、首次开始时间及 `deadline = min(首次开始时间 + effective timeout, run deadline)`；无 run deadline 时只取前项。Journal 先保存这些时限事实，再保存执行开始事实并派发；保存失败不得启动。阶段身份不含重试序号，恢复、重试、停机及重建客户端均不刷新 deadline；Filter probe 沿用同一 deadline。覆盖只作用于算子及其绑定能力，不重写正式 evaluation 或 preparation 的计时协议。

恢复优先复用已提交结果，或核对并补交已保存完整结果；需要实际执行时检查原 deadline，已到期则保存超时原因与消耗并停止新增执行。收尾期限与终止确认归 S-10，业务超时不能跳过回收。

累计 Token、费用和已知耗时从全部正式计量事实恢复，包括未完成阶段中已经登记的消耗。恢复到前一阶段不回退已发生开销，历史引用不重复累计。预算为 run 级，不增加阶段级预算；Kernel 只在阶段/评测项边界收集并持久化可见用量，按 S-06 settled 事实检查。本地 meter 的派发前检查也由 S-06 定义，不要求 Worker 逐请求向调度者申请许可。预算耗尽后停止新增工作，已放行调用允许完成并继续计量，仍受时间限制约束，结算后可能超额，不承诺绝不超额。

每次执行的开始、结束、状态、执行序号，中断和恢复时间及原因，均作为原始事实保留。异常退出无法取得准确结束时间时保存已知事实，不虚构退出时刻。报告可以按用途展示成功路径、恢复开销、有效执行时间或包含停机的经过时间，但筛选不删除原记录。

### 4.6 执行事实与过程日志

普通阶段、初始化准备和评估均沿用原业务身份，通过执行序号区分真实重执行。重复提交同一次调用结果不增加执行次数。调度前的开始记录表达发起意图，实际启动和结束以执行器事实为准。

普通阶段和初始化准备保存稳定身份的恢复决定，关联前次执行、下一序号和原因；评估继续复用现有 recovery 事实。上层保存已知执行结束信息，旧记录缺失字段不补造。过程日志按 [S-14](S-14-runtime-logging.md) 追加，日志故障不改变恢复、预算或终态规则。

### 4.7 尝试终态、运行停止与审计

策略拒绝和无修改正常结束 attempt；局部失败的恢复额度耗尽后保存最终失败。只要后续执行条件仍有效且停止条件未触发，可以创建新的 attempt。配置无效、正式记录保存失败或无法确认旧执行停止时，不继续调度。没有终态记录只表示尚未确认终态，状态判断由内核与执行器完成。

用户取消、预算耗尽、阶段或运行固定截止时间到达、尝试额度耗尽时，保存能够确认的停止原因及已有结果。GEPA 的评测次数阈值由编排器在轮首判断。 [S-21](S-21-orchestration.md)尚未结束的 attempt 只有经过恢复核对才能继续；已经保存终态的 attempt 保持原结果，不通过续跑重新打开阶段。

演进结束后报告正式版本状态、尝试结果及累计开销。确定最终交付版本后才执行 Test 审计，审计结果不反馈给优化算子。取消、预算或设施问题导致无法审计时报告未执行原因，不绕过运行限制自动发起审计；后续可显式发起独立审计。审计失败不撤销已经持久化的晋升事实。

`PreparedRun.audit(selected_version, evaluation_id=..., recover_from=...)` 显式接续同一运行中已提交且不完整的正式 Test。内核核对最终选中版本、来源和新评估 ID，恢复已有用量及受管执行记录，再按同一 Test 条件补评缺题。接续使用独立的评估时限和共享的用量预算，已有选版和演进终态继续作为本次审计的依据。

`PreparedRun.run(recover_train=(source_evaluation_id, recovery_evaluation_id))` 可接续默认串行编排中已提交且不完整的 Train。来源须属于尚未完成 Rollout 的活动轮次。内核核对轮次、父本、已提交采样计划、原评分证据和旧执行的清理回执，然后持久化逻辑评估到新评估的绑定。之后的恢复沿用此绑定及原轮次和运行预算。接续报告齐备后，原 Rollout 调用以接续报告提交终态，同轮 Diagnose 和后续阶段按正常路径继续。

`PreparedRun.run(recover_ahe_validation=(source_evaluation_id, recovery_evaluation_id))` 可接续同一 AHE 运行在最终选版提交前已提交的不完整 Validation。内核核对来源是原选版流程对该快照的受管评估，并在执行器确认旧调用退出和清理后持久化逻辑评估到新评估的绑定。后续恢复沿用绑定和原运行期限及用量预算。新评估按原快照、评估条件和题序复用已评分项并补评其余项。选版读取接续报告并使用其物理评估 ID，原搜索历史及已提交的其他评估随运行继续沿用。

### 4.8 阶段能力与嵌套探测

Kernel 冻结正式多指标、有效 Train 缓存与经过筛选的历史后调用阶段。Diagnose 和 Optimize 的模型及证据能力在工作进程构造；Filter 获得同步 TrainProbe 代理。

TrainProbe 通过受管执行目录的请求/响应文件交接。Kernel 验证非空、无重复的 Train 任务及绑定父子快照，调用现有 Evaluator，并独占 Archive/Journal 写入。请求由 attempt、快照及任务集合确定稳定身份；完成结果保存后才发布响应。恢复复用结果，不重复执行或计量。

Filter 首次启动时保存截止时间，阶段重跑与嵌套评估沿用该时间并受运行截止时间限制。父调度者退出时，外层算子及嵌套评估进程分别由其监督者终止。预算、取消和设施异常不转成正常改善拒绝。

## 5. 适用限制与兼容性

YAML 和 Python 配置通过 [S-11](S-11-recipe-assembly.md) 的公共装配连接 Kernel；旧场景入口继续兼容。完整 CLI 与自动发现另行设计。首版固定单阶段 Scope，评测项串行执行。执行平台、终止与文件隔离限制见 [S-10](S-10-managed-execution.md)。

六阶段固定 deadline 与 stage_overrides 已接入 Runtime。旧记录已有阶段 deadline 时复用；缺 deadline 时，以原 `start:0.started_at` 和已保存的生效配置重建，不能以恢复时刻补造起点。原始时间不是有限正数时禁止新增执行，但执行器已确认终止的完整结果仍可校验并提交。尚未开始的阶段按已保存配置首次固定时限。此规则不绕过运行身份和执行终止核对。

## 6. 关联与验收

[对应设计（当前设计）](../designs/D-20261105-kernel-runtime/design.md)说明方案与工程依据；[模块地图](../README.md)提供相邻模块契约。下列场景是验收要求，测试执行结果单独记录。

验证应在阶段执行前、产物保存后、完成记录提交后及晋升提交后分别注入退出，核对恢复位置、正式状态和计数。旧执行清理与强制终止应在实际支持平台验证，不能只通过模拟回调证明。

- 同一 run 不产生两个调度者；attempt 串行推进，evaluation 的每个执行与判分结果保持正确归属。
- 重复初始化复用已提交根快照与基线；恢复原 attempt 不重新选择父本、抽样或改变 Scope。
- 基线或候选评估含失败计分时，按 S-05 校验完整性与可比性；满足运行推进条件即可继续，原始错误与覆盖率提醒保留。
- Diagnose 完成后退出，从 Optimize 继续；结果保存而未提交时，校验后提交原结果。
- Optimize 中断且没有有效候选时，从父本重新物化，保留失败证据；有效候选不重新修改。
- 评估恢复跳过已完成项，已有输出只补判分；已结束评估不被覆盖。
- 六阶段覆盖与继承均取正确 effective timeout，并在首次派发前保存受 run deadline 封顶的阶段 deadline；保存失败不派发。
- deadline 保存后或执行中退出，恢复及安全重试沿用原值；Filter probe 不延长时限。
- 仅明确安全故障且 retry_safe=true、次数和原 deadline 允许时重试；超时、非法输出、策略拒绝、取消、预算耗尽和执行未知不得绕过。
- 阶段重试、评测项重试和新建 attempt 各自正确计数；重复恢复不刷新额度，preparation 继续使用全局配置。
- 旧阶段缺 deadline 且无法可靠还原时停止自动继续；完整结果可核对补交，不为补交重发。
- Worker 事实边界收集后才参与 settled 预算；在途可完成并超额，边界保存失败不推进。
- Gate 接受记录持久化后退出，恢复不会重复执行 Gate 或重复晋升。
- 旧子进程仍运行时不启动同一阶段的第二份执行；确认退出后才清理或重跑。
- 恢复保留原截止时间及所有已知开销，停机期间越过截止时间时不启动新调用。
- 同一身份不同输入被拒绝；配置不匹配、保存失败和执行状态不确定不会被当成成功继续推进。

验证入口：[test_kernel_runtime.py](../../../tests/system_tests/kernel/recovery/test_kernel_runtime.py)、[test_evaluation_resume.py](../../../tests/unit_tests/substrate/test_evaluation_resume.py)。

## 可选 RRSI 轮次

显式 orchestrator.use=rrsi 时，沿用同一运行锁、Journal、预算及受管阶段，每轮从同一 incumbent 生成多个候选。完整正式 Validation 成绩与目标成本用于噪声地板、成本准入及择优；不能使用失败成本零值或未知用量。T=max_attempts/candidates_per_round，要求整除且为正。

恢复按冻结配置、绑定与调用身份使用已提交结果。既有源码摘要在读取时忽略。运行记录格式见 [S-22](S-22-run-record-migration.md)。

相对成本使用当前 incumbent 成本作分母。基座和晋升版本均须有正成本；候选的真实零成本测量照实保留，但以 nonpositive_candidate_cost 拒绝晋升，不能将下一轮带入零分母状态。

RRSI 在提案前冻结噪声标定，只有基座及轮次胜者更新历史最高地板。组件探索、剪枝和新颖性只使用实际测量与验证的编辑证据。显式 feedback_scope=val_aggregates 授权 Worker 获得汇总反馈，Validation 是自适应复用的选择集；题面、标签、逐题结果、私有路径与 Test 不投递。

校准评分期间触发停止条件且复测报告不完整时，运行按停止原因结束并保留根快照。不完整评分留在评测归档中，校准记录保持为空。最后一次评分完整且恰好耗尽预算时，编排仍保存校准记录，在派发候选前结束。

正常 screening 拒绝保留已声明编辑及通过身份、摘要、内容校验的公开拒绝回执，并随轮决议持久化。恢复后投递相同拒绝反馈，不重发模型请求。拒绝反馈的分数和成本增量为缺失，不能当零收益或已探索组件；自由格式的 Gate / 异常正文不进入该投影。回执字段见 S-01，实际修复与证据见 B_20261112_1526_rrsi-rejection-and-positive-cost。

全部候选裁定完成后，先保存唯一轮决议，再投影标准 attempt 终态；最多一个 promoted。合格但未胜出记录 rejected_gate / round_rank_not_selected。恢复优先补齐已提交决议的投影，不重复模型、评测或晋升。未提交轮次中途耗尽预算不晋升。

启用通用 experience 时，RRSI 仅按已提交轮决议投影已存在的终态经验；父本 Validation 使用冻结轮计划引用的评测并核对快照身份。下轮候选可获得上一轮的经验，同一轮候选不因中断恢复而提前获得未决议的 sibling 经验。恢复幂等补齐经验与只读投影；摘要执行沿用运行截止时间与取消状态，停止后不启动新摘要，以事实回退保存记录。内置 rrsi_patch 只投递最近 40 条的身份、状态及 Validation 汇总，不投递任务输入、自由文本摘要、证据路径或 Test；未启用经验时提案保持原有输入。

RRSI 最终 selected_version 为最后 incumbent；search.best_version 与 best_score 仅作观察。未选择 RRSI 的运行继续使用对应编排器的规则，不注入 RRSI 配置。实现入口为 corsi/algorithm/rrsi/orchestrator.py 与 corsi/algorithm/rrsi/operators/_rrsi.py，验证入口为 tests/system_tests/algorithm/rrsi/test_rrsi_runtime.py。
## 7. 单协调者并发调度

新运行保存 runtime_schema_version=1；旧运行的已保存 config 缺少该字段时沿用原调用结果恢复语义，不自动升级；包含旧 `loop.concurrency` 的历史归档在只读阅读视图中保持兼容读取。新运行的 `loop.scheduling` 采用三层渐进式配置（零配置 `{}` 自动由 cgroup/宿主机资源推导；意图层 `parallelism` / `profile` / `devices`；专家层 `quotas: {search, model, compute, exclusive}`、`clock_budget`、`max_staleness`），由 `resolve_scheduling_config` 与 `build_run_quota_scope` 解析为单次 `run_id` 隔离的四维正交配额 `RunQuotaScope`（`SearchFrontierQuota`、`ModelEndpointPool`、`ComputeSandboxPool`、`ExclusiveResourceQuota`），并配合单文件 `SqliteLedger` WAL 账本与 Fencing Token 持久化调度状态。非默认 `loop.scheduling` 纳入运行身份，续跑不能改变；批次覆盖只能降低 `SearchFrontierQuota`（`quotas.search.frontier`）上限。配置与编排入口由 S-21 维护。

### 7.1 派发与提交

Coordinator 在同一个线程推进状态与四阶段生命周期（`Queued -> Acquiring -> Running -> Teardown`）及双时钟预算（`wall_deadline` / `working_limit`）。`subprocess_exec.run_subprocess_steps` 先保存身份、固定 deadline 和执行开始事实，再交出 ExecutionRequest；外部工作在受管进程中并发，正式记录、校验、用量结算、候选生成和后处理均回到协调者线程串行执行。`compute`/`edit`、`map_ops` 与 `work_stream` 共用这一调度路径。待执行请求的窗口受 `SearchFrontierQuota`（`quotas.search.frontier`）限制，不能一次创建全部外部执行。

### 7.2 停止与恢复

调度者先处理已观察到的完成结果与结算，再放行等待中的新执行；每次放行再次核对预算、取消和 run deadline。预算达限后停止新派发，已在途任务继续结算，保留超额的真实用量。用户取消或 deadline 由各执行器执行受管收尾。正式记录故障与执行状态未知会关闭新增派发，结果文件与现场按 S-10 保留，不能直接启动替代执行。

执行额度与驻留进程的区别、等待框架子调用时的让出与重新取得规则唯一维护于 S-10。逻辑调用终态、批次冻结和后处理恢复唯一维护于 S-21。执行序号、retry_safe、原 deadline 和已有重试次数继续沿用第 4 节，不因并发、停机或重建队列刷新。

运行入口创建所属 run 的 RunEvents，并交给 Journal、评估/计量记录器与执行器；运行结束统一刷新关闭。正式提交和 Worker 接收不依赖日志作用域，事件存储不触发统计计算。

Rollout 已退出、逐题评估仍进行时中断，恢复先确认旧执行结束，再按冻结批次和原逻辑 key 读取 [S-04 的提交证据](S-04-version-records.md#73-完整调用终态)。调用终态存在则复用；只有已提交算子结果时继续后处理，评估按 [S-05](S-05-evaluation-engine.md#7-并发调用中的评估隔离) 复用已存任务输出与判分。缺少可信结束证明时保持不确定，只有满足重试安全、剩余次数和原截止时间的未提交步骤才重派。恢复不重新采样或重算已结算用量。 [并发恢复测试](../../../tests/unit_tests/kernel/test_durable_concurrency_recovery.py)

## 通用演化树与轮次提交

CandidateTree 是 Archive 的只读投影，支持单线和分叉，保留无改动及失败尝试；不增加第二份可写状态。summary 提供 revision、父子关系、深度、访问/子分支数、失败子分支数、正式 val 分数与分数差、公开诊断方向和选择理由。Test 和私有评分项不进入摘要。默认隐藏未提交轮次和选择控制节点，committed_only=False 可查看进行中分支。

带 evolution_round 的 admitted 终态不直接进入版本池。commit_evolution_round 先核对所有分支的轮次、候选父本、Optimize、通过的 Filter、Gate 和正式报告，再以 evolution-round:<round>:commit 发布 retained 和 selected。未完成、遗漏采用证据、未知选中版本或错误报告不得部分提交。中断后可复用阶段与终态并补全同一提交。version_state、accepted_versions 与报告采用同一个提交标记。
