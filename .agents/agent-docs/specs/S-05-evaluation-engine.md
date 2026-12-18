---
title: 三分评估引擎规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-05-evaluation-engine
modules:
- evaluation
files:
- src/corsi/substrate/evaluation/evaluator.py
- src/corsi/substrate/evaluation/evaluation_records.py
- src/corsi/contracts/evaluation.py
- src/corsi/kernel/evaluation/managed.py
- src/corsi/kernel/runtime.py
- library/algorithms/ace/reflection_grading.py
- tests/unit_tests/substrate/test_evaluation_resume.py
- tests/unit_tests/kernel/test_durable_concurrency_recovery.py
---

# 三分评估引擎规约

本规约定义快照评估、Train/Validation/Test 反馈边界、完整性与可比性、有限恢复及失败计分。Benchmark 定义任务和评分语义，Target 运行被评估对象，Evaluator 负责计划与报告。

原生 Agent Target 可声明 `requires_usage=true`：成功输出要求明确完整的 token_usage，被终止而缺账单的调用记录未知。默认在 conditions 固定 require_all_graded=true，逐题成功方可 complete。显式 allow_failure_scores 的 Target 则固定 require_all_attempted=true：每项 graded 或 error 后可完成全题集处理；失败采用 Benchmark 固定 failure_scores，分母不缩小。cancelled/not_started 不称 complete；coverage 始终为 graded/planned。历史报告不补条件，两种条件都参与身份和可比性校验。执行失败与计量不完整分别记录，成功重试不抹除此前未知用量。

启用 `score_on_model_call_budget` 时，评估条件保存这一例外。Target 确认单题共享调用额度耗尽、已派发请求完成结算且执行已清理后，提交非致命、不可重试的 `model_call_budget` 失败。该题使用 Benchmark 的固定失败分和全部计划项分母，保留错误、用量和实际判分覆盖率。其余项目继续执行。逐题身份、终态和回执有效时，这类失败计分满足评估完整性，并在接续评估时复用。其他失败沿用原条件与恢复规则。

启用 `score_on_execution_timeout` 时，评估条件冻结单题执行超时的失败计分策略。Target 核对执行身份、超时、退出、资源清理和网关回执后，提交可重试、非致命的超时。Evaluator 用尽原重试额度后，将仍超时的题记为 `execution_timeout`，按 Benchmark 规则计分并继续下一题。实际判分覆盖率、重试和已知或未知用量分别保留。已完成的超时计分项进入接续评估的可复用集合，恢复仅重派其余符合条件的项。

MiniAgent Gateway 将上游的 `content_filter` 和 `content_policy_violation` 记录为受信审计中的 `error_code`。允许失败计分的 Target 将这两类失败记为 `filtered`，单题直接按 Benchmark 的失败分计入汇总并继续处理其他题。缺少该分类的 HTTP 400 仍按配置错误处理。

可选 execute_with_recovery(snapshot_id, task, timeout, previous_failures) 接收本题已持久化的执行失败 facts；ManagedEvaluation 只为实现该能力的 Target 转发，其他 Target 契约不变。预算增长由 Target 根据冻结配置决定，调度、退避、次数、执行 ID 和计量仍属于 Evaluator。每次失败执行均记录用量；确认终止的超时在显式失败计分策略下可有限重试，未确认终止仍抛 ExecutionUncertain。Target 可通过 usage_metric 声明将本题所有执行请求的已知 Token 总和用于成功项成本指标，避免只计算最终成功请求。

Gate 投影追加 usage_complete 布尔值，不暴露私有输出或原始调用；任一 Validation 项失败或此前任一请求用量不完整时，AgentGate 拒绝晋升。read_report 的失败列表仅含 task_id、重复号、状态、阶段、重试数和原因类别；不复制参考答案、题面或私有评分错误。

## 1. 范围与职责

TargetAdapter 负责运行被评估对象，Benchmark 负责组织任务、准备任务环境、判分和定义指标汇总规则。Evaluator 固定评估计划，协调执行与判分，校验结果并生成报告。Gate 算子消费完整且可比的正式结果，决定接受或拒绝候选。

Rollout 算子选择 Train 任务或申请复用已有反馈，底座校验后执行评估或读取有效结果。Rollout 反馈可以来自代码、文档产物或 Harness 执行，不要求包含 Agent 对话轨迹。

一次评估按以下顺序进行：建立评估关联与计划，准备指定快照和任务环境，执行任务，保存输出与必要证据，判分，校验并汇总，保存终态报告。多个任务可独立完成；单项的原始输出在判分前保存，判分失败时仍可追溯已完成的目标执行。

## 2. 核心对象与不变量

一次 evaluation 绑定快照、用途和固定计划。逻辑评测项由任务 ID 与预定测量序号定位；执行和判分的恢复序号与测量序号分开。报告保存实际判分、失败计分、原始状态与覆盖率。

### 2.1 评估身份与可比条件

每次评估使用独立的 `evaluation_id`，关联 `run_id`、适用的 `attempt_id`、`snapshot_id`、用途及 split。执行前固定任务清单和内容身份、重复测量次数、适用的随机种子、判分规则及配置、相关运行条件和恢复配置。同一版本的多次评估分别保留。

根版本基线和最终 Test 审计可以没有 `attempt_id`。其他 attempt 复用评估结果时增加引用，不改变原评估归属。未结束评估续跑沿用 `evaluation_id`；已保存评估终态后独立重评使用新标识。同一标识对应不同快照或评估计划时报告身份冲突。

已提交且覆盖不完整的正式 Test、受管 Train 或 AHE 最终选版 Validation 可显式接续。接续在同一运行中使用新评估 ID，并以 `recovered_from` 记录来源评估。来源和接续必须有相同的快照、分割、题序及完整评估条件。Test 以终态选中的快照为准。Train 还要求同一个非空轮次，且来源与接续都属于该轮次的受管评估。AHE Validation 接续限于最终选版提交前的原受管评估，执行关联沿用最终选版的无轮次身份。


已正式评分的题复用原逐题事实、执行产物和评分引用，其余题才派发新的执行。原终态、失败记录及用量保留。复用评分无需重新派发或计量，接续终态按冻结题序覆盖完整题集。

父子结果可比要求任务内容、判分规则、失败计分规则和影响被比较指标的运行条件一致。正确率比较需固定测试与执行限制；耗时比较还需固定相关硬件、并发和计时口径。一次 run 的正式 Validation 评估沿用固定设置，并在结果中关联这些设置。快照身份单独记录，不作为要求父子相同的比较条件。

Benchmark 定义指标名称、单位、优化方向、汇总规则及失败计分方式，Evaluator 校验并执行。失败计分规则在评估开始时固定并保存。代码优化 Benchmark 还需声明正确性失败如何参与统计、计时范围、预热、重复测量及统计方法。框架保留原始指标，不将所有指标统一折算为单一标量。

### 2.2 不变量

- **I-1** 数据集划分与反馈可见性分别管理；私有判分资料不作为 Target 输入，Test 不进入演进反馈。
- **I-2** 已结束评估保持原结果；独立重评使用新 evaluation_id，续跑沿用原身份与条件。
- **I-3** 每个计划项只贡献一次正式结果；故障重试不增加统计分母。
- **I-4** 缺失评分按 Benchmark 固定失败规则处理，原始失败状态、原因和实际判分覆盖率同时保留。

## 3. 接口与行为

受管评估由执行器按持久化请求的截止时间实施超时控制。方法返回及终止均确认后，不用包含调用方归档和恢复开销的外围耗时覆盖有效结果；elapsed仍如实记录。非受管适配器继续使用外围限时。真实评分超时仍为不可重试设施失败，结束未确认仍阻断恢复，见[S-10](S-10-managed-execution.md)。

`TargetAdapter.execute(snapshot_id, task, timeout=...)` 返回输出、执行事实及可选用量；`Benchmark.grade(task, result, *, timeout)` 返回含单题分数及工件引用的 `TaskScore`。框架按准备结果的指标声明执行汇总。`Evaluator.evaluate(...)` 固定计划并调度，`operator_feedback(report)` 产生用途对应的反馈投影。适配器超时、错误分类与停止旧执行的责任随接口生效。

定义入口：[evaluator.py](../../../src/corsi/substrate/evaluation/evaluator.py)、[evaluation_records.py](../../../src/corsi/substrate/evaluation/evaluation_records.py)、[evaluation.py](../../../src/corsi/contracts/evaluation.py)、[evaluation.py](../../../src/corsi/kernel/evaluation/managed.py)。

### 3.1 数据划分与反馈可见性

Train、Validation、Test 是一次 run 内固定的数据集划分。Benchmark 可以加载已有划分，或按固定种子确定性划分。任务 ID 在数据集中唯一，三个划分的成员互不重叠；任务内容身份随划分保存。不同 ID 的语义重复由数据集构建方处理。

Train 用于优化观察和受限探测；Validation 使用固定正式任务集进行接纳评估；Test 在最终版本选定后用于审计。每次 Train 评估可以只选择其中一部分任务，完整性按本次选定任务检查。

Benchmark 将公开题面装入 `Task.public_input`，将执行环境的逐题引用装入可选的 `Task.execution_input`。TargetAdapter 根据这些已冻结的数据执行任务。标准答案、隐藏测试与私有判分配置保存在判分侧。演进反馈按用途投影，只从任务的公开输入选取题面。

Benchmark 在准备结果的 `conditions.execution` 声明环境及输出要求。其中 `workspace` 和 `result` 是框架保留字段。缺省时，Harness 使用普通工作目录及文本结果。声明 `workspace.kind: git` 时，每题在 `execution_input.workspace` 提供完整的 `base_commit` 和含 `key`、`sha256` 的工件回执。准备阶段核对声明、逐题引用和 Target 能力。`result.kind: git_patch` 要求 Git 工作区。恢复沿用已提交的任务和执行条件，缺省字段保留原记录形状。

评估完整记录与优化反馈分别组织：

- Train 提供允许用于优化的逐题结果和诊断证据。
- Validation 的汇总指标与接纳建议属于优化算子可读的历史版本信息，由算子实现决定是否使用。底座按固定字段范围提供反馈，隐藏逐题私有资料及可能包含该资料的诊断文本。接纳建议来自对应决策记录，不由记录模块推断。
- Gate 算子获得决策所需的正式父子评估结果。
- Test 结果保存并提供给使用方，不进入演进算子输入。

Gate 阶段独占 validation_feedback 投影：汇总、条件及每题 task_id/repetition/status/scores。私有答案、执行输出与判分诊断不进入该投影，模型阶段继续只读取公开 Train 反馈。

### 3.2 任务输出与证据生命周期

TargetAdapter 的结果包括任务输出、执行事实和可选过程证据。任务输出可以是可序列化数据或产物引用；执行事实包括完成状态、耗时、已知资源消耗，以及错误分类和摘要。过程证据可以是消息轨迹、工具调用、stdout/stderr 或性能分析文件。

代码任务可以返回计算结果与运行耗时，文档任务可以返回文档引用，Harness 可以返回回答和交互轨迹。Benchmark 使用任务输出和必要执行事实判分。可选证据缺失不影响评估完整性；某项证据若是判分必需输入，应在 Benchmark 契约中明确。

执行器负责临时工作区及进程生命周期，快照物化遵循[快照管理规格](S-02-snapshot-management.md)。被判分或正式记录引用的产物必须在临时工作区清理前保存到持久化位置，并关联实际执行的快照和任务。

评分器接收 `ExecutionResult`。框架从受管调用绑定快照、任务及重复序号，校验回执身份，文本回答使用 `answer`，结构化结果使用 `payload`。Git 补丁通过 `result_artifacts.git_patch` 交付并保留原始字节。命名引用必须属于当次已发布的 `artifacts`，评分器通过 `ScoringContext.read_execution_artifact` 按名称读取文件并重新核对摘要。原始 Target 回执与账务事实留在执行记录中。可判定的业务失败回执仍交给评分器，取消和设施异常执行失败路径。受信网关内重试成功的答案允许评分，其账务保持不完整。账务先结算，可用预算不足时取消尚未开始的评分调用。

Target 可在执行结果顶层附带可选 `score_receipt`。版本 1 回执包含快照、任务、任务内容、
重复序号、`conditions_id`、有限数值 `scores` 和已声明的证据引用。Evaluator 校验结构和
执行关联并随 execute 事实持久化；只有 Benchmark 校验协议和证据后返回的 `TaskScore`
才成为正式成绩。Target 获得的 `evaluation_conditions` 仅包含公开的 grader/runtime 身份与
指标声明，不交付私有判分工件。没有回执的 Target 沿用原评分路径。

外部分数所属条件须由 Benchmark 核对；已有评分回执的 grade 恢复复用原 execute 回执
和工件，不重派 Target。未提供评分回执时，Benchmark 可调用自身评分或底层测量能力，
但不能递归触发完整 Target—Benchmark 流程；有物理副作用的分支不声明可盲目重试。设备派发同时传入 Target 和 Benchmark，冻结的分割及反馈可见性不变。

评分器返回 `TaskScore`，包含 `scores` 和 `artifacts`，可选 `public_feedback` 与 `token_usage`。框架从执行回执填充声明为框架来源的分数。已观察 Token 与 Validation 的用量完整性使用账本相同的回执校验，格式错误的回执标为不完整，仍可累计可核对的计数。证据路径和 SHA-256 随调用固定并进入正式评估记录，提交时核对摘要。正式评估事件通过 `metadata.report_path` 明确标识归档中保存的总报告，其余引用可保存二进制或其他格式证据。恢复沿用已保存的执行输入、判分结果和证据。评分证据仅留在完整记录，公开反馈只走明确投影。成功 Train 评分可在 `public_feedback.execution_artifacts` 发布命名文本摘要。Benchmark 负责选取可披露的内容，Evaluator 在归档公开摘要前清理已知凭据和凭据格式文本。Optimize 按评测、任务、重复号及公开名称查阅这些摘要。归档引用及其摘要用于完整性校验，读取权限来自用途、来源和公开声明。

### 3.3 完整性、失败报告与计分

Evaluator 按任务 ID 和预定重复测量序号检查本次计划。评估结束时，每个计划项都需有唯一的处理结果：实际取得的判分，或按 Benchmark 规则确定的失败计分。原始执行状态分别保留已判分、评测错误、取消和未开始，失败计分不改写这些状态。返回顺序可以不同，重复项、额外项和快照关联错误属于结果契约错误。必需数值指标须为有限值；空任务集不能产生有效评分。

一项重试耗尽后记录错误并继续其他独立项。取消、总时限到达，或共享设施无法继续执行时停止整批调度。结束评估时，未取得判分的计划项按固定规则计入失败分；取消和未开始项同时保留停止原因。报告分别给出计划数、实际判分数、失败计分数、评测错误数、取消和未开始数量。

对于零分表示失败的指标，缺失评分默认按 0 参与汇总，统计分母为全部计划项。对于耗时等零值不表示失败的指标，由 Benchmark 定义与指标语义一致的失败计分和汇总方式。报告保存采用的规则、统计分母和实际判分覆盖率；实际判分覆盖率为实际取得判分的项目数除以计划项目数。答案错误但已取得判分的项目计入实际判分数。

存在失败计分时，报告提醒其数量及原因，并保留失败阶段、重试次数和已有输出。失败计分与实际取得的判分分别标识，使使用方可以按用途筛选原始事实。

正式评估完整性表示全部计划项都有明确的判分或失败计分结果，且报告通过任务关联与指标校验。父子报告完整并采用相同评估条件和失败计分规则时，汇总指标可以进入 Gate，包括含有按规则完成失败计分的报告。实际判分覆盖率不足本身不阻断接纳决策。共享设施明确报告不可继续时，归档保留逐题故障和已发生用量，显式评估入口返回设施错误。同一评估 ID 再次读取时仍返回该错误，且复用已存记录，不重复派发或计量。运行取消、预算和截止时间是否允许继续推进，由 S-07 管理。

### 3.4 Benchmark 准备交接

Benchmark 的准备接口、公开/私有资源和运行绑定由[接入与准备规约](S-24-adapter-preparation.md)维护。本地问答切分及输入身份见[用户问答数据规约](S-29-local-qa-inputs.md)。

Evaluator 消费框架保存的固定任务和条件，不在评估时重新切分任务或替换准备结果。准备提交与初始化中断由 [S-11](S-11-recipe-assembly.md)负责；单项执行与判分的恢复仍由本规约第 4 节负责。

显式评估的调用用途与任务划分分别保存。Train、Validation、Test 仍确定数据及反馈边界；`metadata.invocation=manual` 标记由使用方发起的评估。这类结果保留在完整归档和报告中，不作为优化历史、Rollout 缓存或演进的正式 Gate 依据。评估 ID 冲突和恢复规则见 [S-12](S-12-unified-cli.md)。

## 4. 生命周期与跨模块交接

以下条款定义操作顺序、持久化完成点和失败后的责任归属。

### 4.1 超时与有限重试

时间限制按场景配置。TargetAdapter 和 Benchmark 的场景配置分别提供执行、判分超时默认值，开发者可覆盖；启动评估时需解析出有限的有效值。整次评估总时限可选，设置后在评估开始时确定固定截止时间并持久化，覆盖执行、判分、退避及停机等待，重试和重启不刷新。已有 run 截止时间同时约束评估。单次重新执行的超时不得越过适用的总截止时间。具体秒数由场景确定。

每个逻辑评测项由任务 ID 和预定重复测量序号定位，默认最多额外恢复两次，执行与判分恢复共享该额度。开发者可配置 `max_retries`，设为零时禁用。退避默认初始上限为 1 秒、每次翻倍、最大上限为 30 秒，每次在零到当次上限之间随机等待。服务要求的等待时间在剩余总时限内遵守。上述配置在评估开始后固定并记录。

Evaluator 根据执行器或适配器的明确错误分类决定恢复动作：

- 目标执行因可恢复的设施故障失败时，只重新执行该评测项。
- 已保存目标输出、判分服务暂时失败时，保留原输出，只重新判分。
- 结果写入失败时，使用记录模块的幂等机制处理，不重新执行目标或判分。

答案错误、产物不合格、候选确定性错误，以及 Benchmark 已规定为任务失败的超时，按判分协议处理。配置错误、需要修复的依赖缺失和用户取消不自动重试。无输出时先依据执行事实确定是有效任务失败还是评估故障，不能仅凭输出为空判定可重试。

重试次数耗尽或整次评估时限到达后停止恢复。一次恢复取得有效判定即结束该项，低分不触发继续重试。适配器使用的 SDK 重试次数和超时应显式配置，避免底层重试与评测项恢复无约束叠加。

重新执行目标前，通过 [S-10](S-10-managed-execution.md) 确认旧执行结束，并由适配器恢复该项的初始环境。无法安全重复的外部操作返回不可重试错误。评估内部恢复沿用 `evaluation_id`，每次调用保留序号、原因及证据；Benchmark 预定的多次测量与故障恢复次数分别记录。

调用执行序号和恢复计数在启动前持久化，跨进程续跑沿用累计值。已保存开始记录但无法确认实际启动的调用，核对后需要重跑时占用下一次恢复额度。重复提交同一次执行结果不增加次数，内核不在评测项恢复外再套整批自动重试。

### 4.2 缓存复用与 Train 探测

缓存必须匹配父本、任务内容、运行、评分、重复测量、种子及超时条件；只允许完整批次复用。缓存引用不触发执行或重复计量。TrainProbe 使用固定父子与 Train 任务范围，经同一受管 Evaluator 执行；完整报告中的设施失败不作为小批改善证据。

### 4.3 记录与模块衔接

Evaluator 产生任务、评估及恢复事实，内核协调正式保存，持久化沿用[版本记录规格](S-04-version-records.md)。先保存详细产物，再保存引用；已完成项及时保存，不等待整批成功。记录写入失败按记录契约停止推进并处理。

重试的全部事实和资源消耗保留，最终指标中每个逻辑评测项只贡献一次结果。目标执行耗时与恢复造成的总开销分别表达，避免将退避等待混入算子性能指标。跨进程恢复由内核和执行器依照[持久化运行规格](S-07-kernel-runtime.md)协调。

恢复未结束的评估时，核对原计划、产物关联及旧执行状态，复用已持久化的项目终态，包括已确定的失败计分。目标输出已保存而判分未完成时只补判分；从未启动的项目正常首次执行，已启动但无可复用输出的项目按剩余恢复额度处理。完整执行结果已保存但正式记录未提交时，校验后完成原提交，不凭临时文件存在推断成功。预算耗尽或截止时间已到时，保留已有结果、报告未完成范围，并按“完整性、失败报告与计分”节结束评估。

## 5. 适用限制与兼容性

单次评估内的评测项按冻结顺序推进；不同受管调用的评估可并发共享执行额度，见第 7 节。任务语义重复由数据集构建方处理。Task 输入与判分资料分离是适配边界，外部执行的系统隔离范围见 [S-10](S-10-managed-execution.md)。Benchmark 的具体数据、数值容差和计时参数由场景维护。

## 6. 关联与验收

[评估方案（当前设计）](../designs/D-20261105-evaluation/design.md)说明评估管线与反馈投影，[持久化执行方案（当前设计）](../designs/D-20261105-kernel-runtime/design.md)说明其执行与恢复底座；[模块地图](../README.md)提供相邻模块契约。下列场景是验收要求，测试执行结果单独记录。

实现需通过以下可观察场景验证职责边界及异常行为。执行超时与进程终止应在实际执行环境验证，接口模拟不足以证明后台执行已结束。

- 相同评估流程可以接收代码结果、文档引用和 Harness 轨迹；不含消息轨迹的合法结果可正常判分。
- Target 获得必要任务输入，无法通过提供的参数和工作区读取私有判分资料；优化历史可读 Validation 汇总与接纳建议，无法读取 Test 反馈。
- Train 只选择十项时按这十项检查；乱序返回和缺少可选日志不影响完整性；重复、额外或错误关联结果被识别。
- 十项均有有效判分、部分答错时，评估完整；一项设施失败时，仅恢复该项的失败步骤，保留其他九项。
- 判分重试复用原目标输出；获得零分后停止重试；配置次数与时间上限均可终止恢复。
- 十项零分表示失败的评测中，九项各得 1 分、一项设施故障且恢复耗尽时，均值为 0.9，统计分母为 10，实际判分覆盖率为 90%；保留故障、补零标识和提醒，完整且可比的报告可以进入 Gate。
- 耗时等指标使用 Benchmark 声明的失败规则；失败计分不使缺失测量成为零耗时的最优结果。
- 完整性与实际判分覆盖率分别表达；相同任务但不同失败计分、判分或关键运行条件不能直接作为可比结果。
- 产物在临时工作区清理后仍可读取；重试事实与开销完整保留，汇总样本数不因重试增加。
- 进程中断后沿用原评估身份、计划、恢复计数和截止时间；已完成项不重跑，已有输出只补判分，已终结评估不被覆盖。

验证入口：[test_evaluator.py](../../../tests/unit_tests/substrate/test_evaluator.py)、[test_evaluation_resume.py](../../../tests/unit_tests/substrate/test_evaluation_resume.py)。

## 7. 并发调用中的评估隔离

单次 Evaluator 继续按已冻结任务顺序保存逐项结果；多个 Rollout 的后处理可以同时在同一协调者中推进。每个评估分别创建 ManagedEvaluation 和 Evaluator，保留独立的 evaluation_id、最后执行证据与记录器，不能在调用之间共享可变恢复状态。Target/Benchmark 的实际工作使用相同受管执行器，统一受 S-10 的执行额度约束。

Rollout 后处理继续用原 `evaluation_id` 读取同一计划、任务及条件。某一题 execute 输出已提交而 grade 未完成时，确认旧执行已结束并允许继续后，用该输出继续判分；已提交的样本或终报告直接复用。执行输出缺失时按现有 execute 恢复与重试规则处理。是否继续派发受 [S-07](S-07-kernel-runtime.md#72-停止与恢复) 约束；实际执行额度由 [S-10](S-10-managed-execution.md#81-等待子调用时的额度) 管理。 [单题中断与复用测试](../../../tests/unit_tests/kernel/test_durable_concurrency_recovery.py)

Rollout 算子退出并确认结束后释放其执行额度，后处理中的 Target 和判分调用分别申请额度。后处理未结束时逻辑调用仍占 calls 名额，最终调用结果在整个后处理完成后保存，详见 S-21。已有完整样本、目标输出、判分和最终报告按原 evaluation_id 恢复，不因外层批次重建重新抽样或重复计分。

## 8. ACE 派生题评分

ACE 非零演进用算法内部的 `ACEReflectionBenchmark` 包装声明支持文本回答的无模型评分器。Recipe 以 `module/name` 绑定该包装，正式 Benchmark 注册表仅提供可独立选择的实现。原任务映射存为带摘要的私有引用，原始输入须完全一致。派生只允许 Train 使用固定反思前缀、反思文本和完整原题，保持其他字段不变。派生题的 `content_id` 接受原数据内容身份或前代派生题面哈希，输出继续绑定任务、内容和 repetition。仅在评分局部副本恢复原题身份。Validation/Test 禁止派生。篡改私有引用、改题、错配输出或越界为 fatal。Worker 无权读取私有映射。 [实现](../../../library/algorithms/ace/reflection_grading.py) · [评估设计](../designs/D-20261105-evaluation/design.md)

## 通用共享 rollout 调度

Evaluator.iterate在逐项持久化与恢复协议上暴露一次待执行工厂批次；evaluate继续提供原串行入口。Kernel通过既有Coordinator将多个独立评估的工厂合并调度，evaluate_many的parallelism必须为正整数且不超过受管调用和Worker容量，不新增线程调度器。每个评估保留独立ID、任务、快照、原期限和恢复事实，队列等待消耗其期限；结果按请求顺序返回。重复ID在派发前拒绝，致命失败停止同批在途执行。

## 通用rollout并发接入

群体编排的rollout_workers与optimization_workers独立；前者交给Kernel._evaluate的parallelism执行选定任务，后者限制Optimize的runtime.map。平台Coordinator仍是唯一派发器，ProcessExecutor仍负责执行身份、原截止时间和清理证明；不是另建领域调度器。默认rollout_workers=1不增加旧配置字段，保持原串行身份。

Evaluator的可选parallel_runner连接已有Coordinator.run_calls；每个评估项通过ManagedEvaluation.iterate请求Target/Grade执行，主线程串行保存call_started、call、item与用量。报告按任务/重复次数输入顺序聚合，完成顺序不改变评分；保存的parallelism是执行计划，不进入评分条件。已提交终态项恢复复用，未结束执行先核对归属。致命故障/取消停止新派发并清理已派发同批执行。直接调用Evaluator却没有受管协作runner时，parallelism>1明确拒绝。

配置并发不得超过平台调用/活跃执行容量；不以线程并发写EvaluationRecorder。具体任务规则、动作与评分不进入此调度能力。共享跨进程资源slot只负责准入，用于将正式执行与任务声明的本地调用合并限流，等待计入原墙钟，不改变Gate。


## 多候选共享 rollout 容量

OrchestrationRuntime.evaluate_many(requests, parallelism=N) 接收各自含 evaluation_id、snapshot_id、split 及可选 attempt/tasks_override 的请求，按输入顺序返回报告。N 为正整数，不超过内核的受管 call/worker 容量。重复评估ID在派发前拒绝。

每个评估保留独立条件、截止时间、逐题记录和报告。Evaluator.iterate 只暴露当前计划的题目工厂；Kernel 将各计划工厂展平交给现有 Coordinator.run_calls，再按原顺序归还结果。报告仍校验 task/repetition/snapshot 身份。串行 evaluate 和 parallelism=1 保留顺序语义，不增加线程池或任务专用调度器。

不可恢复错误或取消共享停止信号，阻止剩余候选派发，并让执行器确认在途进程退出。已经提交的题目和报告按原ID恢复；批次不是新的评分或准入权威。各评估 total_timeout 仍是墙钟限时，包含计划建立后的排队等待，不重新赠送时限。


## 可选 Benchmark 批次派发

Benchmark 可通过 batch_dispatch_enabled(config) 声明批次派发，并由受管 plan_evaluations(requests) 交付与请求等长的 JSON 分配项，包含非负整数 wave、phase。框架在执行前归档冻结计划，按 wave/phase 顺序组织独立 evaluate，保留请求顺序与单项记录。evaluation_dispatch 经 runtime 交给具体 Benchmark，评分业务由适配器决定；未启用的 Benchmark 不增加规划调用。dispatch_group 可将同一对照的多个测量绑定成同一资源、不同阶段。计划恢复复用已有结果，不重查/改派已开始测量。


## 组合评分用量回执

TaskScore仍使用token_usage字段；除原有单模型回执外，可返回components数组，每项为唯一非空id及一个原有receipt，可选metering=gateway/external/none，最多32项、不嵌套。仅评分阶段允许组件回执。计量模式由冻结的评分声明决定，Hybrid 在准备时按 native 和 checks 分别冻结，子请求沿用所属组件的模式。回执中的 metering 仅用于核对，冲突时拒绝回执。执行阶段若收到组件回执，拒绝执行结果，按 Target 冻结模式保留已知用量并标记不完整。Evaluator校验组件回执，按每个provider/model分别记录，调用身份为原评分调用ID加component及组件ID，不再额外把汇总值记一笔账。原单回执的调用ID与行为保持兼容。组件内合法的role_usage随该组件原样传入UsageMeter，不作为额外总量再次入账。

组件汇总仅供总量展示；已知计数与未知状态分别保留，缺失回执不能被解释成零调用。无效子计数使评分回执无效，但已能确认的其他计数保留在失败facts中。规范化回执可再次读取；恢复沿已有保存调用和用量幂等身份，不重复记录各组件。不同模型不得混为一个模型身份估价。
