---
title: 六步算子策略规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: S
id: S-08-basic-operators
modules:
- operator-library
files:
- corsi/orchestration/worker_capability.py
- corsi/algorithm/opro/operators/diagnose/opro_history_diagnoser.py
- tests/unit_tests/algorithm/opro/test_opro_contracts.py
- tests/unit_tests/orchestration/common/operators/diagnose/test_worker_diagnosis_contract.py
- corsi/algorithm/gepa/operators/filter/gepa_minibatch_guard.py
- corsi/orchestration/operator/filter/novelty_and_minibatch_guard.py
- corsi/orchestration/operator/diagnose/component_rca.py
- corsi/orchestration/operator/optimize/component_rca.py
- tests/system_tests/run/experiments/test_component_evolution.py
- corsi/orchestration/operator/optimize/resource_evolution.py
- corsi/orchestration/operator/optimize/skill_patch.py
- corsi/adapters/worker/response.py
- corsi/orchestration/operator/select/greedy_best.py
- corsi/orchestration/operator/rollout/full_or_random_sampler.py
- corsi/orchestration/operator/diagnose/raw_passthrough.py
- corsi/orchestration/operator/optimize/direct_llm_patch.py
- corsi/orchestration/operator/filter/resource_guard.py
- corsi/orchestration/operator/gate/simple_hillclimb_gate.py
- corsi/orchestration/operator/shared/structured_prompt.py
- corsi/orchestration/operator/shared/file_operations.py
- corsi/algorithm/rrsi/operators/optimize/rrsi_patch.py
- corsi/algorithm/rrsi/operators/filter/rrsi_critic.py
- tests/unit_tests/algorithm/rrsi/test_rrsi_policy.py
- tests/system_tests/algorithm/rrsi/test_rrsi_runtime.py
- corsi/orchestration/operator/diagnose/agentic_diagnoser.py
- corsi/orchestration/operator/optimize/agentic_mutator.py
- corsi/adapters/worker/continuous_session/turn.py
- corsi/orchestration/operator/rollout/epoch_batch.py
- corsi/algorithm/ahe/operators/filter/ahe_manifest_filter.py
- corsi/orchestration/operator/diagnose/artifact.py
- corsi/orchestration/operator/optimize/artifact.py
- corsi/orchestration/operator/filter/task_function.py
- corsi/orchestration/operator/gate/task_function.py
- corsi/orchestration/operator/_task_function.py
- corsi/orchestration/operator/optimize/artifact_single.py
- corsi/orchestration/operator/gate/group_lexicographic.py
- corsi/orchestration/operator/_artifact_task.py
---

# 六步算子策略规约

本规约定义六步基础策略及可按阶段替换的高阶策略。它们遵循 S-01 的能力边界，使用 S-05 正式指标及 S-07 的执行、提交和恢复机制。

## 1. 范围与职责

默认组合依次使用 `greedy_best.py`、`full_or_random_sampler.py`、`raw_passthrough.py`、`direct_llm_patch.py`、`resource_guard.py` 和 `simple_hillclimb_gate.py`。前四步选择父本、取得 Train 反馈并生成候选，后两步检查候选并作出接纳决策。

业务输入由内核显式传递，`ctx` 提供阶段所需能力。算子提出策略结果；底座生成实际 Diff、执行权限校验和正式评估，内核协调结果持久化与晋升。各阶段的配置、输入、结果及实现身份按 [S-07](S-07-kernel-runtime.md) 保存，恢复沿用已确定的业务事实。

## 2. 核心对象与不变量

六个策略共享主指标及优化方向，但分别消费各阶段输入。模型文件操作是 Optimize 的执行指令；实际 Diff、正式成绩、阶段终态和接受版本由对应底座与内核产生。

### 2.1 不变量

- **I-1** Select 与 Gate 使用同一正式主指标和优化方向；同分接受，父本同分优先最近接受版本。
- **I-2** Rollout 默认全量且不主动复用历史；恢复遵循既定任务列表与身份。
- **I-3** Diagnose 保留原始反馈关联；提示词长度限制不截断已保存的诊断产物。
- **I-4** Optimize 操作全部成功且实际变更通过校验后才能提交候选；局部批次失败不形成候选。

## 3. 接口与行为

六个模块分别实现 S-01 的 SelectOperator、RolloutOperator、DiagnoseOperator、OptimizeOperator、FilterOperator 和 GateOperator。构造参数与装配示例见算子库说明；以下条款定义策略结果和错误语义。

定义入口：[greedy_best.py](../../../corsi/orchestration/operator/select/greedy_best.py)、[full_or_random_sampler.py](../../../corsi/orchestration/operator/rollout/full_or_random_sampler.py)、[raw_passthrough.py](../../../corsi/orchestration/operator/diagnose/raw_passthrough.py)、[direct_llm_patch.py](../../../corsi/orchestration/operator/optimize/direct_llm_patch.py)、[resource_guard.py](../../../corsi/orchestration/operator/filter/resource_guard.py)、[simple_hillclimb_gate.py](../../../corsi/orchestration/operator/gate/simple_hillclimb_gate.py)。

### 3.1 Select：单指标最佳父本

`select/greedy_best.py` 从底座提供的可选版本中选择一个父本。排序使用 Benchmark 声明的正式 Validation 主指标及优化方向：最大化指标取较大值，最小化指标取较小值。正式报告中的失败计分遵循 [S-05](S-05-evaluation-engine.md)，与其他评分共同参与排序。

同分时优先选择最近接受的版本，以持久化接受记录的顺序确定先后。根版本在完成基线初始化后作为初始可选版本，排在后续接受版本之前。排序仍相同时按 `snapshot_id` 字典序选择，保证结果稳定。最终交付版本从可用版本中沿用这套排序，Test 结果不参与选择。

可选版本需具备当前条件下可用的正式成绩；Select 不为缺失报告自行生成分数。可选集合为空时报告无法选择父本，由内核记录并处理。供优化参考的历史记录与可选父本集合保持分离。

### 3.2 Rollout：全量或均匀抽样

`rollout/full_or_random_sampler.py` 默认选择全部 Train 任务。配置抽样时，使用独立随机数生成器，在固定任务顺序上按本次 attempt 的种子进行均匀、不放回抽样。抽样数必须是正整数；达到或超过任务总数时使用全部任务。Train 集为空时报告配置错误。

本次抽样种子由运行种子和 attempt 的稳定身份确定，并与实际任务列表一起保存。算子返回观察计划，由底座校验和执行。恢复时读取已保存列表；需要重新执行尚未提交的抽样阶段时，沿用原输入与种子。

新 attempt 默认重新申请 Train 评估，不主动申请历史结果复用。同一 attempt 内的评估续跑按 S-05 复用已完成项，保持原任务列表与 `evaluation_id`。


#### 3.2.1 Train epoch 采样

`EpochBatchSampler` 按冻结的 Train 成员和 `attempt-N` 取批，每个 epoch 以 `benchmark.seed + epoch` 独立打乱有序 Train 成员，无独立持久游标。重建未提交的计划得到同一批次，尾批保留，同一 epoch 每题只出现一次。每批重新评分本轮父本，采样器不返回 `reuse_result_id`。配置与尝试上限归 [S-11 §3.8](S-11-recipe-assembly.md#38-train-epoch-训练装配)。阅读页只从已归档完整 Train 评估统计实际覆盖。

### 3.3 Diagnose：结构化反馈透传

`diagnose/raw_passthrough.py` 将本轮 Rollout 反馈组织为诊断产物，供 Optimize 使用。内容包括任务与测量标识、执行状态、评分、错误信息以及输出和证据引用，保持反馈中的事实和关联，不调用模型生成根因分析。

反馈同时保留成功任务与失败任务。代码优化可以使用正确任务的耗时等指标；基础设施故障也保留原分类。判分缺失时，报告同时呈现失败计分及其原因，使 Optimize 能区分测得的低分与按规则计入的失败分。

Diagnose 保存完整反馈。提示词长度控制由 Optimize 在组装模型输入时处理，不通过截断诊断产物来减少输入。Validation 历史只使用 S-05 允许的汇总指标与接纳建议，Test 内容不进入输入。

### 3.4 Optimize：基于反馈的文件修改

`optimize/direct_llm_patch.py` 根据候选的 Scope 可见文件、诊断报告和优化目标，通过框架模型调用能力生成一批文件操作。提示词说明可修改范围及输出格式；文件权限仍由底座执行。一次正常阶段执行生成一批修改，模型调用与使用量按 [S-06](S-06-call-metering.md) 记录。

#### 3.4.1 模型输入与反馈长度

模型输入区分可编辑内容和只读参考，带入任务状态、指标及相关诊断证据。较长的内联日志和证据可以按配置限制长度，提示词及执行记录明确省略情况，完整材料继续保存在诊断产物中。实际发送的提示词与模型响应随阶段产物保存。

AHE 的 LiteAgent 工作区编辑可用 `workspace_diagnosis_chars` 限定每轮提示中的诊断序列化长度。设置该项时，按字段分配结构化诊断预算，保留可解析的 JSON。编辑轮数由 `workspace_rounds` 决定，各轮继续使用受管调用预算。

受管工作区编辑器从同一份协议声明生成动作示例并校验请求。Diagnose 引用这份声明中的动作名。具体文件操作仍受当前工作区 Scope 约束。

文件引用表示证据位置；单次模型请求没有文件读取工具时，引用不代表模型已读取文件内容。模型输入的组织遵守 Scope 与评估反馈可见性，不因提示词组装扩大访问范围。

#### 3.4.2 文件操作格式

模型返回一个包含有序 `operations` 列表的 JSON 对象。首版处理 UTF-8 文本文件，支持以下三种操作：

- `replace`：包含 `path`、`old_text` 和 `new_text`。`old_text` 必须非空且在当前文件中精确、唯一匹配；将匹配文本替换为 `new_text`，后者可以为空字符串。
- `write`：包含 `path` 和 `content`。用于新增文件或完整重写，文件最终内容为 `content`；空字符串表示空文件。
- `delete`：包含 `path`，删除指定文件。

`path` 使用受限文件视图中的相对路径。局部修改以 `replace` 为主；读取视图可以提供行号辅助理解，修改应用以原文匹配定位。未被操作涉及的文件保持原样，已有文件保留可执行位，新文件默认不可执行。

以下示例将同一文件中的两行替换为一行：

```json
{
  "operations": [
    {
      "op": "replace",
      "path": "operators/select.py",
      "old_text": "    candidates.sort(key=score)\n    return candidates[-1]\n",
      "new_text": "    return max(candidates, key=score)\n"
    }
  ]
}
```

#### 3.4.3 应用顺序与候选提交

Optimize 先检查整个响应的结构，再通过受限文件能力按列表顺序应用操作。允许多次操作同一文件，后一个操作针对前一个操作完成后的内容执行。精确匹配失败、多处匹配、文件不存在或写入失败等应用错误均使本批修改失败；原始响应和错误原因作为诊断证据保存，本批的部分修改不形成可提交候选。

操作全部完成后，底座根据候选文件生成实际 Diff，校验 Scope 并保存合法快照。操作列表是执行修改的指令，不作为实际变更清单。权限违规按 S-03 拒绝整个候选。响应格式无效属于无效算子输出；明确的空操作列表或操作后实际 Diff 为空，形成无修改终态。

模型返回空内容且以 `finish_reason=length` 结束时，记录为输出 Token 上限耗尽导致的无效输出，保留完整响应和用量。该情况与模型明确返回空操作列表区分，不能作为正常无修改处理。

基础 Optimize 不在内部增加自动纠错对话。可恢复的模型调用故障由 S-07 的有限恢复机制处理；恢复需要重新执行 Optimize 时，从原父本重新物化工作区，不在失败批次的部分修改上继续应用。

### 3.5 Filter：作用域、资源与候选内容

`resource_guard` 使用 FilterContext 中框架解析的 Recipe Scope 检查实际 Diff。新增、修改和删除均要求路径为 Editable。ReadOnly、NoAccess 和未匹配路径拒绝修改，尚不存在的路径按同一规则匹配。底座在保存候选之前独立强制执行 Scope。

`required_entries` 指定必需入口。值为 true 时入口还须非空。Python 校验编译新增或内容改动的 `.py` 文件并检查源码编码，归档包含出错路径和位置。编译不执行候选代码或写入字节码。配置 `python_version` 时，框架检查运行解释器版本。Harness Target 绑定 `backend` 后调用对应的可见资源校验。LiteAgent 会拒绝空的或缺失的可见 Prompt 引用，包括已授权且尚未创建的路径。隐藏固定资源由完整快照及启动入口校验。

受管绑定从快照读取当前候选及参考版本的完整目标资源值，比较范围限定在 Scope 的可编辑路径。缺失与零字节分别表示。匹配任一参考版本时返回 `duplicate_instruction`。编排负责参考版本集合，受管调用在恢复时沿用同一逻辑调用和已提交裁决。Scope 或比较输入缺失属于运行装配错误。 [参考集合与恢复](S-21-orchestration.md#2-状态与恢复约束)

### 3.6 Gate：单指标不退化接纳

`gate/simple_hillclimb_gate.py` 接收底座校验后的正式父子报告，使用与 Select 相同的主指标和优化方向。最大化指标在候选值大于或等于父本值时接受，最小化指标在候选值小于或等于父本值时接受。因此，同分候选可以晋升，并在后续 Select 的同分排序中优先。

比较使用正式指标数值，不使用展示时舍入后的值，不隐含加入误差容忍区间。决策记录包含指标名称、优化方向、父子数值和比较结果。Gate 返回决策，由内核在正式记录保存成功后落实晋升。

正式指标及失败计分遵循 [S-05](S-05-evaluation-engine.md)。Gate 对已通过底座校验的报告执行同一比较策略，不因其中存在失败计分而自动拒绝，也不自行补造缺失报告。

### 3.7 高阶策略与配置

基础策略行为保持不变。高阶实现使用相同六步接口，参数均在 Recipe 的对应 config 中声明；未知字段和非法范围在组件检查阶段失败。

| 注册名 | 必需参数 | 判定契约 |
| --- | --- | --- |
| pareto_selector | cost_metric | 正式同条件效果/成本非支配前沿；稳定排序后按种子均匀抽样；成本须有限、非负且单位一致 |
| cached_failure_sampler | sample_size, exploration_fraction, success_threshold | 已观测失败优先，其次执行耗时；探索数量向上取整；无历史均匀抽样；最新完全匹配缓存可复用 |
| structured_rca_diagnoser | components | 模型输出 summary/findings；严格校验字段、重复键和允许引用，保存输入、响应与错误 |
| targeted_component_mutator | objective, components | 建议组件的显式路径与 Editable 取交集；整批路径校验后应用共同文本操作；无结构化目标失败 |
| novelty_and_minibatch_guard | similarity_threshold, sample_size, min_gain, syntax_check | 同父本同条件范围精确去重或 Jaccard 相似度达到阈值拒绝；父子同批 Train 改善达到 min_gain 放行；设施失败明确失败 |
| retention_cost_gate | cost_metric, success_threshold, min_retention, min_gain, max_cost | 主指标改善、已解题保持率及绝对目标成本上限同时满足；缺失或失败计分成本不能使用 |

components 是组件名到显式相对路径列表的映射。基础诊断的空 findings 不兼容定向修改，应组合 structured_rca_diagnoser。min_gain/max_cost 非负；比例与相似度在 [0,1]；sample_size 为正整数。成功阈值按主指标方向比较，同题所有重复测量 graded 且达到阈值才算已解。父本已解集合为空时保持率取 1。

高阶诊断及定向修改的共享文本调用支持字符串、content 响应对象和 AgentClient 的 output 聚合结果。原生响应须无执行错误且 agent_usage.complete 严格为 true；原始响应保留其记录与用量证据，缺失正文、无效/未知用量和 finish_reason=length 不作为有效正文。模型调用异常保持原异常传播；用量仍由绑定 ModelCalls 独立归账，不由文本解析器推算。

结构化 Diagnose 依据实际 finding 类型生成输出示例，并从可见文件、组件声明和本次公开 Train 投影收集允许的引用。普通诊断使用六字段。SWE-bench 双轨迹诊断要求 `trace_references`，其领域算子提供事件引用示例。提示与解析沿用同一 finding 类型。显式诊断入口在派发前校验 Train 投影。GEPA 使用当前保留的任务集合。

`WorkerText` 装配原生指引后，共享 Worker 入口追加调用方明确提供的系统提示后缀，并将实际投递的消息另存 `diagnosis-effective-input-*` 阶段产物。直接提交消息沿用调用方提供的内容。诊断在原始响应与计量保存并验证后，继续解码完整 JSON Markdown 代码块外壳，另记 `diagnosis-envelope`。响应字段、重复键、当前资源与 Train 引用及历史权限由诊断入口校验。参见 B_20261123_1920_worker-diagnosis-references。

`OPROHistoryDiagnoser` 按主指标方向选择可比历史前 `history_limit` 条记录，按成绩从差到好输出，并附固定 Train 计划中的少量公开示例。示例包含公开输入、逐题状态、分数和可见输出。`OPROTextOptimizer` 将初始全文、已评分历史、公开 Train 示例和目标交给 Worker。响应须包含同一组路径及各路径的完整 UTF-8 替换文本。原始评估与 Worker 响应保存在归档。

显式 RRSI 可复用失败优先采样和结构化诊断。rrsi_patch 在实际模型请求中保留 diagnosis 摘要，并投递完整 findings 六个字段；空 findings 保持基础诊断兼容。完整证据计入既有输入上限，超限失败而不省略。findings 不改变允许组件、Scope、编辑预算及 Critic 校验。

可见非 UTF-8 文件以 path、access、omitted="not UTF-8" 明确标记，没有伪造的文本正文；其存在不阻断其他文本文件的合法修改。已有 UTF-8 文件操作仍拒绝对二进制文件的文本改写，Readonly 资源继续只读。该处理沿用基础修改器的输入约定，不代表允许省略 UTF-8 源码或 findings。

RRSICritic 的 deny_patterns 检查真实新增正文，按文件区分 diff 头部；即使新增正文以 ++ 或 +++ 开头，也必须参与规则匹配。文件名和文件头不当成新增正文。命中时仍保存绑定父子快照的正常拒绝回执，不发起语义审查模型调用。相关边界及回归见 [相关设计](../designs/D-20261105-operator-library/design.md)。

RRSI 的 Optimize/Filter 还须满足提案和筛查证据协议，高阶 targeted_component_mutator / novelty_and_minibatch_guard 当前不能直接替换。高阶 Gate 可增加硬约束，但不能绕过 RRSI 编排器的规则；非负增益约束可能排除 RRSI 带内降分换降本。pareto_selector 接收当前轮唯一父本，不使 RRSI 自动变为历史多父本搜索。

近似修改使用可见文本增删 token 集，token 带路径、增删方向；精确指纹同时包含路径、变化种类及前后字节。无关父本或不同 Train 条件的历史不会触发去重。syntax_check 开关显式决定是否组合已有 Python 语法检查。

离线完整配方通过 tests/system_tests/orchestration/common/orchestrators/test_advanced_operators.py 的公共 Recipe 装配入口验收。算子配置片段位于 corsi/orchestration/recipe.example.yaml；业务场景须提供实际成本指标、适配器、Worker 和预算，示例阈值不构成策略收益承诺。

### 3.8 Benchmark 文本资源策略

BoundedPatchOptimize 由 `corsi.orchestration.operator.optimize.resource_evolution` 提供，使用既有六步接口、CandidateWorkspace 和绑定模型能力，不持有版本晋升权。SkillOpt 的专属算子与编排由 `corsi/algorithm/skillopt/` 维护，其流程见 [S-21](S-21-orchestration.md#skillopt-双时间尺度编排)。

- **I-R1** 原快速反思入口已移除，旧配置不自动映射到新方法。
- **I-R2** 原快速修改入口已移除，新 SkillOpt 使用算法专属算子。
- **I-R3** 所有 Skill 编辑先在内存完整应用，再经受限候选能力写回；非法路径、重复 JSON 键、非唯一匹配、保护区破坏及预算超限明确失败。无提议或无实际 Diff 为 no_change。
- **I-R4** BoundedPatchOptimize 复用基础文件 operations 协议和 Train 透传，允许 [S-11 §3.7](S-11-recipe-assembly.md#37-experiment-配置与编译) 授权的组件共同变化；先校验整批路径及条数。agent.yaml 只能 write 完整的受限资源选择配置，整批应用前验证，不允许删配置或注入模型/执行参数。发生部分应用错误时候选必须丢弃，不能提交部分结果。
- **I-R5** BoundedPatchOptimize 的 retry_safe=false。模型 ask 单独计量并记录输入、响应；不承诺子请求级自动恢复，不在中断后自动重放整段请求。

Skill 文本编辑的 content 与 target 须为字符串；append 的 target 可省略，缺省为空字符串，显式 null 仍拒绝。文件操作协议要求完整响应符合 JSON，不截取合法前缀或自动删掉多余闭合符号。Worker 提示给出字段类型和结构示例，提示约束不替代解析、权限或实际 Diff 检查。

策略配置由实验层 `evolution` 编译，见 [S-11 §3.7](S-11-recipe-assembly.md#37-experiment-配置与编译)。bounded_patch 使用 edit_budget=4、证据上限 30000 及显式 objective，可编辑单类或联合组件。证据截断有标识，完整 Train 事实保留。Worker 必须是无工具单轮文本 ask，未知用量不继续编辑。

Filter 使用同一 Scope 可见视图；自动配置的 ResourceGuard 必需入口只包含可见 Prompt 及 main Skill，固定隐藏 Prompt 不能导致 Skill-only 候选被误拒。bounded_patch 的 Gate 沿用严格 AgentGate，不提供 SkillOpt 的慢更新或元经验。正式 benchmark 支持的 Train epoch 分批遍历是另一项机制，其唯一契约见 [S-11 §3.8](S-11-recipe-assembly.md#38-train-epoch-训练装配)。

工具、代码或配置可编辑时装配 ResourceGuard，并经 Harness 注册表调用所选 Target 的可选 Scope 资源检查。Scope 内提供可见文件和变更路径，完整候选仍由保存及启动入口校验。LiteAgent 在 Scope 内检查可见配置与工具定义，Codex 使用自己的外围资源规则。权限、计量和实际加载条件见 [S-11](S-11-recipe-assembly.md#37-experiment-配置与编译) 和 [S-15](S-15-agent-components.md)。modules 只限制文件范围，不实现 ModularRSI 搜索或模块整合算法。

验证入口包括 `tests/unit_tests/orchestration/common/operators/optimize/test_resource_evolution.py` 和资源演进集成测试 `tests/system_tests/run/experiments/test_resource_evolution.py`。

### 3.9 A 组件策略的原生 Agent 适配

`component_rca` 复用高阶诊断与定向修改策略；原生适配负责响应、权限和计量交接，具体规则如下：

- **装配与重试：**实验 component_rca 装配 `corsi.orchestration.operator.diagnose.component_rca:ComponentDiagnose` 和 `corsi.orchestration.operator.optimize.component_rca:ComponentOptimize`，内部直接调用本规约已有 StructuredRCADiagnoser/TargetedComponentMutator，不改变其解析、组件引用、目标交集和 operations 契约；不引入新的搜索循环。C 侧适配器 retry_safe=false，避免对原生外部调用自动重放。

- **响应校验与兼容：**原生响应校验集中在 worker_response.checked_response，component_rca 不导入 resource_evolution 或 skill_patch。旧 resource_evolution 继续导出相同校验函数并支持 SkillOpt fast/bounded 策略，兼容原配置和导入路径；校验语义不变。

- **组件与文件范围：**components.yaml 声明仍为可信资源范围；modules 存在时以该具体文件分组作为诊断组件，可列出尚未创建的授权文件；否则按当前父本可见文件展开 editable_components 的 glob，仅形成实际存在的具体路径。两阶段使用相同规则，实际映射归档到 component-map。未知组件、未见任务/文件引用仍由 A 拒绝；不将定向组件策略描述为任意 glob 新建。

- **诊断输入与修改历史：**诊断仅获得选中父本 Train 的 task_id/status/scores，以及执行输出的 task_prompt/answer/error/trace；不传私有评分产物或其他划分。max_evidence_chars 限制这些输出的文本内容，截断加标识，任务身份及分数不裁剪；完整事实仍在 Archive。修改阶段 history 固定为空，不把 Gate 理由/历史结果交给 Worker。空 findings 或无组件目标产生 no_change，不调用修改模型。

- **用量与原子写回：**原生聚合响应经绑定计量能力调用并完整记录，先验证 error/records/agent_usage.complete，再转为 A 需要的 content 响应；过滤/错误/未知用量不进入 A 解析。A 定向补丁先应用到内存候选代理，检查 edit_budget、真实权限及 agent.yaml 的资源字段，整批成功才经 CandidateWorkspace 写回；非法后续操作不能留下已写入的前缀。ResourceGuard 与严格 AgentGate 继续适用，失败和空修改不等于晋升。

验证入口包括组件诊断 `tests/unit_tests/orchestration/common/operators/diagnose/test_component_diagnosis.py`、候选修改 `tests/unit_tests/orchestration/common/operators/optimize/test_component_evolution.py` 和完整场景 `tests/system_tests/run/experiments/test_component_evolution.py`。

### 3.10 GEPA 与 Train 小批量快筛

ResourceGuard 的共享比较逻辑按同一组可编辑路径读取多个参数的最终值，全部相同时拒绝。绑定提供 Scope 可编辑范围内的比较值，缺失与零字节分别表示；指令值按现有换行规则适配。GEPAMinibatchGuard 首先执行该比较，命中返回 `duplicate_instruction`。通过后复用父本反思批次的完整 Train 报告，调用一次受限 TrainProbe 评估同批候选，校验父子快照、任务覆盖、评分完成状态和条件可比性。strict_improvement 要求增益大于零，improvement_or_equal 允许同分。有效低分返回拒绝，失效报告或探测设施异常报告执行失败。

NoveltyAndMinibatchGuard 先按相同父本及 Train 条件检查修改指纹与相似度，再执行可选语法检查和同批父子 Train 探测。GEPA 的完美批次跳过由编排负责，最终值去重由 Filter 执行。已提交的 Filter 决策和探测报告均按原逻辑调用复用。唯一快筛入口及编排关系见 [S-21 §7](S-21-orchestration.md#7-population-编排)。

### 3.11 报告式 Diagnose 与 Agentic Optimize

本节承接原 S-19 的诊断与编辑策略，包括提示钩子、交付解释和连续会话 Optimize 的对象声明。Worker 请求、回执和会话由 [S-15](S-15-agent-components.md#显式连续会话与-driver)维护，隔离、取消和回收见 [S-10](S-10-managed-execution.md#外部-agent-的监督与清理)。

AgenticDiagnoser 继承并复用 AgenticMutator 的暂存、CLI 协议、嵌套受管执行、时限、日志、未知用量与 Scope 差异校验。它将可见父本文件设为只读，仅开放临时 `.diagnosis/REPORT.md`，报告不进入正式候选；源文件或其他路径变化被拒绝。输入限定为同一父本的公开 Train 反馈与此前经验，输出为 DiagnosisReport。`parse_report` 可由子类校验和转换报告；模板导出位于 corsi.orchestration.operator.diagnose.agentic_diagnoser，不增加默认注册项。

AgenticMutator 提供 `platform_instructions()`、`prepare_session(workspace,state,prompt_file,ctx)`、`diagnosis_prompt(diagnosis,ctx)` 与 `history_prompt(ctx,state)` 扩展点。默认保持原交付规则、完整诊断和历史渲染，会话准备为空；现有 `delivery_instructions` / `prepare_delivery` 扩展点继续有效。宿主子类可按角色投影上下文、配置 UID 和只读资源，执行、进程清理与暂存交接分别遵循 S-10 和 S-15。CANNBench 实现子类移除历史和原始反馈，诊断子类限制初始历史预算，不改变其他通用算子的默认输入。

默认注册名 optimize/agentic_mutator，对应 corsi.orchestration.operator.optimize.agentic_mutator.AgenticMutator；retry_safe=false，不需要 worker.model。objective 默认保持现有行为与公共接口、依据任务/诊断/经验改进产物，用户可覆盖，但不能覆盖平台交付协议和 Scope。默认后端 workswarm，command/model/provider 留空时分别采用后端可执行名和后端自身模型配置。执行和回执限额见 [S-15](S-15-agent-components.md#外部-agent-请求与暂存交接)。配置见[使用外部 Agent 修改候选](../../../corsi/orchestration/README.md#使用外部-agent-修改候选)。

Optimize 使用当前父本可见资源、诊断、历史与 Scope 制定编辑任务。默认提示要求通过受限文件修改交付源码，验证与接纳仍由平台负责。Worker 返回完成回执和经校验的实际差异；Optimize 解释合法增删改或无改动，再用 CandidateWorkspace 应用。CLI 正常退出只是交付核验的输入。写回 I/O 失败时 Kernel 丢弃本次候选，普通外部 Candidate 实现没有事务承诺。平台保存实际操作和权限结果，不以 Agent 自报改动替代真实 Diff。

带 `config.session.enabled: true` 的 `agentic_mutator` 复用同一候选导入路径。组合 ACE 时，Optimize 配置可额外声明 `optimization_object: {kind: instruction, paths: [相对文件路径]}`，
只接受单个规范相对路径。该声明参与会话绑定并进入任务提示，Kernel 提供的 `ace_phase` 同样进入提示；
这只适配 ACE 的对象声明与阶段传递，不替代所选 Optimize 策略或任务 Filter 的语义检查。
未声明该字段的既有配置行为不变，通用 AgenticMutator 不接收或处理它。

编辑失败后，由 Optimize 在新的逻辑尝试中依据新诊断重新制定任务；同一次已派发调用只由 Worker 按会话回执判断是否可继续或重连。平台进程退出后，由 [S-07](S-07-kernel-runtime.md#72-停止与恢复)决定是否重派逻辑步骤。CANNBench 的分工与输入投影见 [S-17](S-17-cannbench-product-tuning.md#对象阶段和交接)。


### 3.12 原生编辑器的输入与候选

方法 Diagnose 只读取当前父本的 Train 证据；OPRO 历史仅投影可比 Train proposals。Validation/Test 私有反馈归 [S-05](S-05-evaluation-engine.md)。AHE 内置 Optimize 使用受计量的 LiteAgent edit 交付，检查回执及完整实际 Diff，按有效 Scope 与编辑预算应用改动，manifest 必须与实际变更匹配。模型错误、越权或超预算时丢弃本次候选，保留已有的正式执行与用量事实。独立 Worker 的暂存、用量完整性和配置见 [S-15](S-15-agent-components.md)，归因与版本推进见 [S-21](S-21-orchestration.md)。

## 4. 与运行框架的交接

六个算子消费 S-01 定义的阶段输入，恢复和终态由 [S-07](S-07-kernel-runtime.md) 管理。Optimize 批次失败的部分文件不能形成候选；需要重执行时使用内核重新准备的父本视图。Gate 返回决策后由内核提交，算子本身不改变版本资格。

## 5. 适用限制与兼容性

默认 Optimize 仅修改 UTF-8 文本；二进制文件可由快照保存但不经此模型操作格式修改。基础 Filter 只做 Python 语法与必需入口检查，不证明运行正确。基础策略不含自动纠错对话、多指标 Pareto 或主动历史复用。

## 6. 关联与验收

[对应设计（当前设计）](../designs/D-20261105-operator-library/design.md)说明方案与工程依据；[模块地图](../README.md)提供相邻模块契约。下列场景是验收要求，测试执行结果单独记录。

六个基础算子应先独立验证策略，再与 S-07 的持久化运行组合验证。真实模型端到端验收应区分模型输出、文件操作应用、正式评估及晋升结果，不能仅凭模型成功返回认定闭环完成。

- Select 在输入排列变化后仍选择相同最优父本；同分时按接受记录顺序选择最近版本，支持最大化和最小化指标。
- Rollout 默认选择全部 Train；抽样不重复，样本数不超过任务总数；恢复保持原任务列表和种子。
- Diagnose 不调用模型，成功任务、失败任务、错误分类和证据关联完整保留；提示词截断不改变诊断产物。
- Optimize 可新增、完整重写、局部替换和删除授权文件；连续修改同一文件时按操作顺序使用当前内容。
- `replace` 的原文为空、无匹配或多处匹配时报告失败；批次中后续操作失败时，不提交之前的部分修改。
- 模型输出无效、文件操作失败、Scope 越权与无实际修改分别记录；实际 Diff 来自候选文件。
- Filter 拒绝语法错误，接受合法空模块；必需入口缺失或为空时按场景要求拒绝；检查过程不执行候选代码。
- Gate 对最大化与最小化指标均正确比较，同分接受，使用未舍入的正式数值并记录比较依据。
- 零分表示失败的评测缺失项按 0 汇总，全部计划项计入分母；失败原因和实际判分覆盖率保留，完整且可比的结果可以进入 Gate。
- 含失败计分的基线可以初始化可选父本；阶段恢复沿用原事实，已保存的接受终态不重复晋升。

验证入口：`tests/unit_tests/orchestration/common/operators/` 中的阶段测试及`tests/unit_tests/algorithm/` 中的方法测试、[基础算子闭环](../../../tests/system_tests/orchestration/common/orchestrators/test_basic_operator_pipeline.py)、[test_kernel_runtime.py](../../../tests/system_tests/kernel/recovery/test_kernel_runtime.py)。


## 通用产物策略与任务知识

单体由 `artifact_patch` 或 `artifact_agent` 修改候选。诊断可选 `artifact_diagnoser` 或 `artifact_agent_diagnoser`，分别复用模型诊断和受管 Agent 报告。任务知识取自只读快照 `context/KNOWLEDGE.md`，目标取自 `context/task.json`。知识文件及单份目标文件最多 64 KiB。

单角色 Optimize 接收父快照派生的候选工作区、诊断以及上下文中的 `agent_id`，从任务中读取该角色的目标与 `editable`。角色编辑范围与全局 Scope 取交集。补丁、普通 Agent 和连续会话共享这一范围。连续会话的目录和 scope 按运行 ID 与角色 ID 隔离，供同角色跨轮复用。找不到角色、目标不可读或修改越权时拒绝交付。成功的实际文件变化进入候选，空修改按无变化交回编排器。

角色清单至少有两个条目，显式 `num_agents` 须匹配清单长度。每个角色有唯一 `id`、`editable` 及二选一的 `objective` 或 `objective_file`。目标文件须为 `context/` 下可见、非空、只读的 UTF-8 文件。任务的 `joint` 或 `adversarial` 表示目标，调度和轮次交接按 [S-21 群体产物编排](S-21-orchestration.md#14-群体产物编排) 执行。

`group_lexicographic` 将指标名的 `{agent}` 替换成角色 ID，按 `criteria` 的顺序和方向比较同条件的完整 Val 报告，仅严格改善时接受。划分或完整性不符合时拒绝。评估条件不同、指标方向不匹配、值缺失或非有限数时报告错误。通用 Filter 检查候选合法性，任务侧负责训练完成性、学习方向和审计。 [指标比较实现](../../../corsi/orchestration/operator/gate/group_lexicographic.py)

- 原生 Jiuwen 会话默认只开放文件工具；训练可显式配置 bash、trusted_dirs，max_turns/max_tokens 可为 null，仍受墙钟与原生权限约束。专用实验容器可显式 allow_local_execution=true，使用原生宿主配置 permissions.file_guard.enabled=false 允许本地训练，非容器拒绝；默认不启用。shell_type=bash 通过原生工具参数指令提供，不改写 BashTool。max_turns=null 同步 react.max_iterations=null，显式工具列表关闭渐进工具替换。原生输出保持 32 MiB 有界容量。当前只导入正常完成且身份、停止与历史验证通过的交付，不启用超时草稿收集。
- 通用 Agent 可配置 workspace_uid，沿用既有 Worker 探针和暂存目录授权；不改写宿主的会话、Recipe 或审批实现。

[群体产物案例](../../../examples/tetris_group/README.md) · [Tetris Recipe](../../../examples/tetris_group/recipe.yaml) · [原专项设计（当前设计）](../designs/D-20261105-operator-library/design.md)

## 文件候选的逐角色Worker绑定

artifact_single_agent支持可选role_agents映射，键为任务agent_id，值沿用Agentic命令配置协议。Optimize根据受管上下文的agent_id选择对应Worker，缺失绑定时报错；该字段来自可信Recipe配置，候选不能决定自己的后端。未提供映射时沿用原Worker行为。角色可修改范围仍由任务editable与平台Scope共同收窄；选用不同Worker不改变Scope与Gate。

### 任务函数与产物模型调用

`artifact_diagnoser` 和 `artifact_patch` 可用 `config.function` 指定可信任务函数，并以 `config.parameters` 传递关键字参数。函数引用使用 `module` 与 `name`，可用同模块的 `normalize_parameters` 将 Recipe 相对路径解析为绝对路径并校验任务参数。受管模型调用与输出格式沿用原实现。

- `ArtifactDiagnoser` 调用 `function(parent, rollout, **parameters)`，要求返回 `ArtifactDiagnosisInput`。任务选择可见文件和诊断维度、补充模型数据及指引，并可提供缺省验收项。算子检查公开 Train 结果属于当前父本。`output_retries` 默认为 0，可设为 0–3 次，用独立的记录键归档重复采样。
- `ArtifactPatch` 调用 `function(candidate, diagnosis, **parameters)`，要求返回 `ArtifactPatchInput`。任务函数从候选读取可见文件和访问权限并返回文件列表、整文件写入白名单、行数上限、模型数据和指引。模型操作须落在所选的现有可编辑文件内，整文件写入须命中白名单。算子在写入前拒绝空批次、删除和累计超限的操作，实际应用仍经过候选工作区的 Scope。

`task_function_filter` 与 `task_function_gate` 使用同一函数配置形式。Filter 交接原 `check` 参数，Gate 交接两份正式报告、成对报告及上下文。缺少成对报告时传入 `None`。结果须为 `Decision`，异常进入受管失败路径。任务函数只通过相应入参读取公开材料，候选写入、评分、晋升、计量与归档由各自的受管入口执行。

通用 Agent 诊断临时工作区预建空 .diagnosis/REPORT.md，列为唯一可编辑输出，兼容仅修改已有文件的 Worker。父产物和上下文保持只读，空报告仍拒绝，报告不进入父快照。[仅能编辑已有文件的 Worker 写入预建报告的回归](../../../tests/unit_tests/orchestration/common/test_generic_artifact_operators.py)见 `test_diagnosis_report_is_writable_with_existing_file_only_tools`。

通用群体流程将产物和harness都视为文件候选。候选的执行语义、规则、知识、接口、目标与评分留在任务文件和Target/Benchmark，算子不分支识别狼人杀或俄罗斯方块。native_edit Worker在原生进程结束且清理确认后提供当前文件；普通模型失败和期限结束不等于候选无文件，也不等于质量通过。正式评分和晋升归任务评估及Gate。

群体编排另支持rollout_workers（默认1），与optimization_workers独立。rollout_workers限制任务执行阶段的受管并发，不改变选题、身份规则或Optimize人数；新任务可复用同一配置，不需要修改通用调度。两者都必须被loop.concurrency总容量覆盖。默认串行时不向旧归一化配置增加新字段。

## 群体候选共享评估容量

artifact_group的rollout_workers与optimization_workers独立：前者控制整个候选集合共享的正式对局并行数，后者控制修改候选的Worker并行数。rollout_workers默认1保持原串行阶段顺序；大于1时基线先完成，候选Filter后统一交给runtime.evaluate_many，报告提交后逐候选Gate并组合晋升。group:candidate-evaluations-recorded检查点之后恢复不得重跑已提交对局。游戏、方向及评价规则仍由任务文件提供。

## 通用群体候选共享评估

artifact_group 的 rollout_workers>1 时，先对待评估候选分别完成文件范围验证和Filter，再以独立 evaluation_id 批量请求 evaluate_many，整个候选集合共享 rollout_workers 容量。父本评估仍在优化前独立完成；各角色的Gate仍使用同轮冻结父本与自身报告，保持严格晋升和统一组合。候选报告提交后、Gate前提供 group:candidate-evaluations-recorded 检查点，恢复复用已提交报告。rollout_workers=1 保留原来逐角色Filter→评估→Gate顺序。optimization_workers 继续只控制优化派发，不与 rollout_workers 相乘。


## 树探索选择策略

agent_tree_selector 使用独立受管 Agent，只能读取公开树与候选版本并交付 JSON 选择结果。根据分数/趋势、访问次数、探索深度、子分支广度及失败证据评估潜力并解释选择，不执行诊断、编译或测评。初始池不足时覆盖池后重复，通过 branch_slot 为后续诊断提供独立方向上下文。其余五个阶段复用通用算子。


## 单 Agent 联合诊断

artifact_joint_agent_diagnoser 在一个报告式会话中读取全部父本经过 Scope 过滤的文件与公开反馈，先综合比较，再给每个槽位分配具体方向、理由和验证计划。只允许报告输出可写，源码均只读。相同父本可以分配多个槽位但必须提供不同方向。原 artifact_agent_diagnoser 保留给旧单线流程。



### 父本停滞降权

agent_tree_selector提示词要求将父本/谱系经历多轮或多个独立子方向探索仍无显著正式成绩提升视为软降权证据，即使绝对分数最高也不持续集中选择。依据可比较的完整评分、指标方向和已完成探索历史，不以墙钟耗时、深度、保留/正确性通过代替有效改进。缺评分、基础设施故障或尚无子节点的初始根不是性能停滞；不能编造停滞时长或阈值。理由需引用实际轮次/子节点结果、已探索方向和不确定性。新机制/新证据可解释性回访，不永久禁止。既有父本覆盖约束不变：池较小时先覆盖，额外重复槽位优先给更有潜力的父本；唯一父本仍重复并探索不同方向。这是Agent选择指导，不新增硬性评分函数或自动阈值。



## 通用批量函数 Select

`batch_function_selector`由library/common/operators/select/batch_function.py维护，实现multiple_parents=True，配置count/function(module,name)/parameters。可信函数签名为function(versions, history, *, count, ctx, **parameters)，返回ParentSelection；包装器检查配置签名及数量、可选身份、理由和池覆盖约束，异常不降级。可信函数应确定性、除ctx.record外无副作用；函数源文件参与implementation_dependencies冻结。原单父本Selection及AgentTreeSelector保留。

quality_exploration.select_parents是独立的通用具体策略，默认四权重质量0.4、近期子代收益0.2、探索0.25、停滞0.15；按(Q*wq+G*wg+E*we-S*ws)/sum(weights)排序。同分按ID，父本不足先覆盖后加临时访问重算探索项。Q为当前池质量min-max（同分0.5），G为最近5次正相对收益均值相对池最大值，E=1/sqrt(1+n+k)，S=s/(1+s)。完整评分/no_change/Filter拒绝纳入已结束探索，缺正式评分的failed保守排除。默认最小相对收益0，可按噪声配置；无历史不是停滞。记录parent-priorities全部分项与分配，不自动调用模型或评测。该例子的函数参数可替换，不属于底座排序不变量。
