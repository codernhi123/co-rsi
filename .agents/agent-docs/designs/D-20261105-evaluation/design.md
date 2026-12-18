---
title: 三分评估与反馈隔离方案
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-evaluation
modules:
- evaluation
files:
- src/corsi/substrate/evaluation/evaluator.py
- src/corsi/substrate/evaluation/evaluation_records.py
- src/corsi/substrate/evaluation/outcomes.py
- src/corsi/substrate/evaluation/bundles.py
- src/corsi/substrate/evaluation/regrade.py
- src/corsi/substrate/evaluation/guardrail_check.py
- src/corsi/kernel/evaluation/managed.py
- adapters/benchmarks/harbor/loader.py
sources:
- id: D-20261105-1420-evaluation-engine
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 9fe9f7ed916e314f1ab8db7cd39c7d996f95d836
- id: D-20261109-1449-corsi-evaluation-recovery
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: a69f23ed44df7a1cabafded0cc7af7d84d4d57e6
- id: B_20261113_1423_ace-reflection-grading
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 781509e191cc0aa412eacaf029bbba7fda9a342f
---

# 三分评估与反馈隔离方案

Benchmark 的当前接入职责、任务准备与评分绑定已由[Benchmark 接入设计](../D-20261105-benchmark-integration/design.md)承接。本文继续承载评估调度、恢复、反馈投影与离线防作弊双阶段验证的完整设计；下文涉及退役数据来源的内容不作为当前 Benchmark 接入依据。

评估把同一快照在固定任务和评分条件下的表现变成可比较的成绩，并按用途严格隔离反馈。Benchmark 拥有任务与判分协议，Target 执行公开任务，评估层负责计划固定、阶段交接、设施恢复与报告汇总。例如在主链三分评估中，`Evaluator` 与 `ManagedEvaluation` 先保存 `execute` 回执再调用 `grade`，而面向防作弊容器评测的 `TwoStageEvaluator` 与 `HarborTaskLoader` 则进一步将公开工作区（`CandidateBundle`）与私有判分资产（`VerifierBundle`）物理拆分为先销毁后验证的两阶段沙箱执行（尚待接入主 `Evaluator` 调度）。

[评估、逐题复用与反馈](../../specs/S-05-evaluation-engine.md) · [论文 Judge 裁决](../../specs/S-23-paper-refinement.md#3-裁决表) · [CANNBench 官方评分](../../specs/S-16-cannbench-grading.md)

## 职责与代码组织

本模块维护评估计划与逐题调度（`evaluator.py`）、持久事实与终态归档（`evaluation_records.py`）、内核受管执行桥接（`managed.py`），以及 V1 离线双包防作弊评估组件：结果态模型（`outcomes.py`）、双阶段沙箱编排与清单（`bundles.py`）、零重跑复评（`regrade.py`）、护栏树不可变校验（`guardrail_check.py`）和 Harbor 任务前置静态检查与校准加载器（`harbor/loader.py`）。相邻的算子子进程环境隔离由 [command.py](../../../../src/corsi/substrate/process/command.py) 承担，结构化动作基元校验归 [actions.py](../../../../src/corsi/contracts/actions.py)。

```text
src/corsi/substrate/evaluation/
├── evaluator.py           # 主评估调度、恢复计数、失败计分与反馈投影
├── evaluation_records.py  # 逐题事实增量落盘、失败重放与正式报告引用
├── outcomes.py            # VerdictState (GRADED/NO_VERDICT/GUARDRAIL_REJECTED) 与聚合
├── bundles.py             # CandidateBundle/VerifierBundle、ArtifactManifest、TwoStageEvaluator
├── regrade.py             # 基于 ArtifactManifest 的零重跑阶段 B 复评
└── guardrail_check.py     # 8 类资产分类与 verify_guardrail_tree_diff 护栏防篡改校验
src/corsi/kernel/evaluation/
└── managed.py             # ManagedEvaluation、批次波次派发与受管超时控制
adapters/benchmarks/harbor/
└── loader.py              # HarborTaskLoader 三项前置静态安全检查与 oracle 校准
```

入口见 [evaluator.py](../../../../src/corsi/substrate/evaluation/evaluator.py)、[managed.py](../../../../src/corsi/kernel/evaluation/managed.py)、[bundles.py](../../../../src/corsi/substrate/evaluation/bundles.py)、[outcomes.py](../../../../src/corsi/substrate/evaluation/outcomes.py)、[regrade.py](../../../../src/corsi/substrate/evaluation/regrade.py)、[guardrail_check.py](../../../../src/corsi/substrate/evaluation/guardrail_check.py) 与 [loader.py](../../../../adapters/benchmarks/harbor/loader.py)。

| 组成部分 | 负责的行为 | 交接对象与内容 | 代码入口 |
| --- | --- | --- | --- |
| 主评估引擎 | 固定任务清单/重复次数/失败计分规则，协调执行、判分与有限恢复，投影 Train/Validation 反馈 | 消费 `ManagedEvaluation` 与 `EvaluationRecorder`，向 Gate 与 Diagnose 交付不可变报告 | [evaluator.py](../../../../src/corsi/substrate/evaluation/evaluator.py) |
| 受管评估桥接 | 为 Target/Benchmark 提供 `ProcessExecutor` 生命周期包装、`plan_dispatch_steps` 波次调度与 `EvaluationRecorder` | 绑定 `run_id`、`snapshot_id` 与固定 `conditions` | [managed.py](../../../../src/corsi/kernel/evaluation/managed.py) |
| 评估记录器 | 顺序写入 `evaluations/<token>/<seq>.json` 逐题事实与 `metadata.report_path` | 持久化 `execute` 输出、`TaskScore` 与恢复计数 | [evaluation_records.py](../../../../src/corsi/substrate/evaluation/evaluation_records.py) |
| 双包防作弊编排 | 拆分 `CandidateBundle`/`VerifierBundle`、编排阶段 A 销毁后执行阶段 B 断网判分、产出 `ArtifactManifest` | 调用 `SandboxBackend` 协议并接入 `verify_guardrail_tree_diff` | [bundles.py](../../../../src/corsi/substrate/evaluation/bundles.py) |
| 裁决态与聚合 | 严格区分 `GRADED`、`NO_VERDICT`（6 类设施故障）与 `GUARDRAIL_REJECTED`，禁止故障折零 | 解析 `reward.txt`/`reward.json` 并输出 `judged_mean_score` 与 `conservative_mean_score` | [outcomes.py](../../../../src/corsi/substrate/evaluation/outcomes.py) |
| 零重跑复评 | 校验已保存 `ArtifactManifest` 与磁盘文件 SHA-256 后重跑阶段 B | 直接交付 `EvaluationOutcome(agent_execution=None)` | [regrade.py](../../../../src/corsi/substrate/evaluation/regrade.py) |
| 护栏防篡改校验 | 定义 8 类 Harness 资产分类，对前后文件树哈希差执行 `GUARDRAILS` 不可变检查 | 被 `TwoStageEvaluator` 调用；与 [command.py](../../../../src/corsi/substrate/process/command.py) 和 [actions.py](../../../../src/corsi/contracts/actions.py) 协同限制算子能力 | [guardrail_check.py](../../../../src/corsi/substrate/evaluation/guardrail_check.py) |
| Harbor 加载与校准 | 执行 `allow_internet`、离线判分工具、Compose 宿主机挂载三项静态拦截，及 `oracle` 校准 | 产生强隔离 `HarborTaskPackage` 并调用 `TwoStageEvaluator` | [loader.py](../../../../adapters/benchmarks/harbor/loader.py) |

## 核心模型与事实归属

| 对象 | 身份与作用域 | 写入方 | 读取方 | 权威来源或派生依据 |
| --- | --- | --- | --- | --- |
| `evaluation_id` 与计划 | 单次评估实例（绑定 `run_id`、`snapshot_id`、`split`、`conditions_id`） | `Evaluator` / `ManagedEvaluation` | `EvaluationRecorder`、恢复流程、Gate | 评估启动前冻结；`recovered_from` 仅用于显式接续 |
| `EvaluationRecorder` 事实序列 | `evaluations/<token>/<seq>.json` | `EvaluationRecorder` | `Evaluator` 恢复与汇总 | 单调递增序号，先提交 `execute` 再提交 `grade` |
| `CandidateBundle` / `VerifierBundle` | `task_id` 级公开输入与私有判分资产包 | `split_task_bundles` / `HarborTaskLoader` | `TwoStageEvaluator` | 强制互斥拆分，拦截 `verifier/`、`solution/`、`tests/private/` 泄露 |
| `ArtifactManifest` | `(run_id, execution_id, snapshot_id, task_id)` 阶段 A 产物清单 | `TwoStageEvaluator` | 阶段 B、`regrade_from_manifest` | 含每文件路径、字节长度与 SHA-256，以及 `missing_optional` / `rejected_unsafe` |
| `EvaluationOutcome` | `(task_id, execution_id)` 规范化单题裁决 | `parse_verifier_reward` / `TwoStageEvaluator` | `aggregate_outcomes` | `GRADED`（有限数值）、`NO_VERDICT`（非空 `NoVerdictCategory`）、`GUARDRAIL_REJECTED` |
| `HarnessAssetClass` | 8 类 Harness 资产枚举 | `guardrail_check.py` | `verify_guardrail_tree_diff` | `PROMPTS`、`SKILLS`、`TOOLS`、`MEMORY`、`ROUTING`、`WORKFLOWS`、`CONFIGS` 可演进，仅 `GUARDRAILS` 不可变 |
| `HarborTaskPackage` | 加载并经静态安检的 Harbor 任务包 | `HarborTaskLoader.load` | `run_oracle_calibration` / 评测调度器 | 强制 `isolation_mode="separate"` 与 `network_mode="no-network"` |

`EvaluationOutcome` 在 `__post_init__` 中强制状态与字段互斥不变量：`GRADED` 必须 `has_verdict=True`、有限 `score` 且 `failure_category=None`；`NO_VERDICT` 必须 `has_verdict=False`、`score=None` 且显式携带 6 种 `NoVerdictCategory` 之一（`PREFLIGHT_UNAVAILABLE`、`SANDBOX_OOM`、`EXEC_TIMEOUT_124`、`EGRESS_VAULT_FAULT`、`VERIFIER_OUTPUT_INVALID`、`ARTIFACT_COLLECTION_FAILED`）；`GUARDRAIL_REJECTED` 必须 `has_verdict=False` 且 `score=None`。

单题模型调用额度由可信网关核对，Target 负责验证拒绝、结算和清理回执。启用额度失败计分后，评估条件冻结策略，Evaluator 按单题结算，恢复路径复用这条终态。覆盖率继续反映官方判分数量，汇总使用全计划分母。确认单题执行超时后，评估器先用完冻结的重试额度，再确认本题是否按超时计分。接续评估保存这条终态及其重试事实。 [失败与完整性契约](../../specs/S-05-evaluation-engine.md)

[评估器](../../../../src/corsi/substrate/evaluation/evaluator.py) · [受管评估](../../../../src/corsi/kernel/evaluation/managed.py) · [单题恢复测试](../../../../tests/unit_tests/kernel/evaluation/test_evaluation_recovery.py)

## 一次完整运行

### 1. 任务准备与三分评估主链

准备过程固定数据来源、成员、顺序、分割及评分协议，将题面与判分资料分开。抽样、全量与固定包具有不同身份；固定包校验预期成员和摘要。QA 的上下文、答案规约和评分细则随基准适配器维护。SearchQA 的文本 EM/F1 与 SkillOpt Hard/F1 保持独立，HotpotQA 只按所选答案评分协议汇总。协议、任务成员、执行条件或 grader 变化时，保留为独立比较条件。Train 提供允许的逐题反馈，Gate 比较父子报告并向普通优化输入投影公开字段，Test 用于最终审计。独立基线或冻结迁移可以走 `evaluate`，Sealed-only 的真实分割保留为零 Train、零 Gate。[评分契约](../../specs/S-05-evaluation-engine.md) · [Benchmark 注册](../../../../adapters/benchmarks/registry.py) · [相关设计](../D-20261105-benchmark-integration/design.md)




JiuwenSwarm 连续遇到已归档的网关 502 并在重试中超时时，内核分别核对原生进程、Task 和网关的清理与结算证据。恢复保留原末尾请求的未知用量和已有评分，按同一评估计划补齐。




验收时模拟首次 grade 失败和重启，核对 Target 执行次数、已存输出与恢复报告；改变 grader 或题目身份时检查复用边界，检查 Test 项是否流入训练输入。

一道题从执行到分数在主评估器遵循四步持久化顺序：
1. 评估层固定快照、任务、分割、重复序号、Target 和 grader 条件，受管执行取得候选物化视图和公开题面。
2. Target 返回输出、轨迹、用量或失败事实，评估层先单独保存 `execute` 回执，再将输出交给 Benchmark；Benchmark 根据私有答案或测量协议给出分数和公开反馈。
3. 可重试失败先核对旧执行结束状态，再按对应阶段恢复计数和延迟；`grade` 重试复用已保存输出，`execute` 失败依可重试性决定是否重派。取消、预算、执行不确定和重试耗尽保留各自状态。
4. 汇总记录计划数、实际覆盖和失败计分并保留完成性；Diagnose 与 Gate 消费各自的反馈投影。

此外，ACE 的 Train 反思通过 `ACEReflectionBenchmark` 改变执行题面而不改原题评分含义（详见 [S-05](../../specs/S-05-evaluation-engine.md)），`TrainProbe` 测初筛所需的训练成绩，论文成对评测发生在父子 Gate 报告之后（见 [TrainProbe](../../../../src/corsi/kernel/evaluation/probe.py) 与 [论文场景](../D-20261112-paper-refinement/design.md)）。

### 2. V1 双包离线防作弊评测、护栏与复评

针对可运行任意代码或代理工具的高风险基准，`TwoStageEvaluator`、Harbor 静态检查与 `guardrail_check.py` 协同实现物理隔离与防篡改评测：

```mermaid
sequenceDiagram
    participant L as HarborTaskLoader / 调用方
    participant E as TwoStageEvaluator
    participant A as 阶段 A 沙箱 (候选)
    participant G as verify_guardrail_tree_diff
    participant B as 阶段 B 沙箱 (no-network)
    L->>L: 三项前置静态校验 + split_task_bundles
    L->>E: CandidateBundle + VerifierBundle
    E->>A: preflight + create + copy_in(CandidateBundle)
    E->>A: exec(agent_argv)
    E->>A: copy_out -> sanitize_copy_out_tar -> 写 ArtifactManifest
    E->>A: destroy(handle_a)
    A-->>E: 必须返回 True 确认销毁
    E->>G: 比对前后树与 guardrail_globs
    alt 护栏资产被增删改
        G-->>E: 返回篡改路径 -> GUARDRAIL_REJECTED（阻断阶段 B）
    else 护栏完好
        E->>E: enforce_stage_b_spec (role=verifier, network_mode=no-network)
        E->>B: copy_in(产物 + VerifierBundle 后覆盖) + exec(grading_command)
        B-->>E: reward.txt / reward.json -> parse_verifier_reward -> destroy
        E-->>L: EvaluationOutcome (GRADED / NO_VERDICT) + ArtifactManifest
    end
```

1. **阶段 A 强制销毁与阶段 B 断网独占**：阶段 A 完成后经 `sanitize_copy_out_tar(raw_tar, collect_rejected=True)` 提取输出产物落盘并生成 `ArtifactManifest`，随后在 `finally` 中调用 `backend_a.destroy(handle_a)`；若 `destroy()` 未返回 `True`，直接抛出 `RuntimeError` 中止，绝不在候选进程存活时启动阶段 B。阶段 B 通过 `enforce_stage_b_spec` 强制 `role="verifier"`、`network_mode="no-network"`、`allowed_domains=()`、`proxy_port=None`，并让 `VerifierBundle` 文件覆写同名产物路径，确保候选无法篡改判分脚本。
2. **8 类资产护栏 Diff 校验**：`guardrail_check.py` 定义 8 类资产（`HarnessAssetClass`），仅有 `GUARDRAILS` 经 `is_immutable()` 判定为绝对不可变。阶段 A 结束后，`TwoStageEvaluator` 调用 `verify_guardrail_tree_diff(before, after, guardrail_globs)` 检查受保护文件是否发生新增、删除或修改；若命中直接返回 `VerdictState.GUARDRAIL_REJECTED` 并阻断评分。配合算子侧 [command.py](../../../../src/corsi/substrate/process/command.py) 的 `run_operator_in_subprocess`（使用 `ExecEnvPolicy.sanitize_env(..., disable_local_hooks=True)` 清洗环境及进程组超时强杀）与 [actions.py](../../../../src/corsi/contracts/actions.py)（将算子动作限制为 `READ_FILE`/`PATCH_FILE`/`RUN_PUBLIC_TESTS`/`QUERY_HISTORY`/`SUBMIT_CANDIDATE` 五种结构化原语），从动作、子进程和文件树三层收口自演化越权。
3. **区分 `NO_VERDICT` 与 `GRADED(0.0)` 及零重跑复评**：`aggregate_outcomes` 独立统计 `graded_count`、`no_verdict_count`、`guardrail_rejected_count` 与 `no_verdict_rate`，分别计算 `judged_mean_score`（分母仅计 `GRADED`）和 `conservative_mean_score`（分母计 `GRADED + GUARDRAIL_REJECTED`），绝不将 `PREFLIGHT_UNAVAILABLE`、OOM 或超时 `124` 伪装成能力得分 `0.0`。复评阶段通过 `regrade_from_manifest` 核验 `source_completed=True`、`task_id`、`required_inputs`、无符号链接及磁盘产物 SHA-256 一致性后，仅启动阶段 B 重跑评分（`agent_execution=None`），无需再次运行昂贵的候选代理。
4. **Harbor 前置静态安检与 `oracle` 校准**：`HarborTaskLoader.load()` 在创建任何沙箱之前执行 `validate_harbor_task_static` 三项阻塞校验：
   - `_check_allow_internet`：拒绝 `task.toml` 顶层或 `[verifier]`/`[environment]` 中的 `allow_internet=true` 及 `network="public"`/`network_mode="public"`。
   - `_check_verifier_tooling_baked`：解析 `tests/` 与 `verifier/` 下 `.sh`/`.py`（含反斜杠续行拼接），拒绝无 `--offline`/`--no-index` 的 `pip install`/`uv pip install` 以及 `apt-get install`/`npm install`/`curl`/`wget`/`git clone`。
   - `_check_compose_host_binds`：解析 `docker-compose.yaml`/`yml`，拒绝一切 `docker.sock` 引用与宿主机路径 bind 挂载（`/`、`./`、`../`、`~/` 或 `type: bind`）。
   通过校验后强制固定 `isolation_mode="separate"` 与 `network_mode="no-network"`；`run_oracle_calibration` 进一步在无模型调用下用 `solution/solve.sh` 验证任务可解性与离线判分通路。

## 失败、资源与恢复

- **主评估单题恢复与复用**：同一评估恢复时读取已保存的逐题记录或终态报告，身份冲突立即停止；内核对新生成和已归档终态报告执行同一共享设施检查。单独保存 `execute` 回执使判分服务失效时可仅补判分，不重派 Target；明确可重试失败按 `Recovery(max_retries=2, initial_delay=1, max_delay=30)` 退避。
- **双阶段评估失败分类**：阶段 A 预检失败记 `PREFLIGHT_UNAVAILABLE`；命令超时或退出码 `124` 记 `EXEC_TIMEOUT_124`；退出码 `137` 且 `peak_memory_bytes >= memory_limit_bytes` 记 `SANDBOX_OOM`；缺失必选 `required_inputs`、tar 逃逸或采集异常记 `ARTIFACT_COLLECTION_FAILED`；阶段 B 缺失或非法格式奖励文件（非 UTF-8、空、非有限数、缺 `reward`/`score` 键）记 `VERIFIER_OUTPUT_INVALID`。
- **复评校验失败**：`regrade_from_manifest` 若发现源执行未完成、任务 ID 不匹配、必需输入缺失、磁盘出现符号链接/越界路径或 SHA-256 摘要篡改，立即抛出 `RegradeError` 拒绝复评，防止脏归档产生伪造分数。

## 关键选择与适用边界

- **当前已接入主链**：`Evaluator`、`ManagedEvaluation` 与 `EvaluationRecorder` 已承担全仓三分评估、波次并发调度、逐题恢复、失败计分与反馈投影，且主 `Evaluator` 报告已通过 `verdict_summary_from_items` 原生输出兼容的 `judged_mean_score`、`no_verdict_count` 与 `guardrail_rejected_count`（`NO_VERDICT` 绝不折算为 `0.0`，合法 `0.0` 仍计入均分）；`ACEReflectionBenchmark` 反思包装已在 ACE 算法主链运行；`TwoStageEvaluator` 已在 `evaluate_task` 内接入 `verify_guardrail_tree_diff` 护栏检查并直接复用 `payload.py` tar 原语，且被 `HarborTaskLoader.run_oracle_calibration` 直接调用。
- **已实现待接主链 / 待目标环境验收**：`TwoStageEvaluator` 与 `regrade_from_manifest` 尚待接入主 `Evaluator` 作为容器型基准的默认调度通路；`HarborTaskLoader` 尚待在 [Benchmark 注册表](../../../../adapters/benchmarks/registry.py) 注册为正式 `Benchmark` 适配器；基于真实 Docker/Linux 容器的双阶段沙箱与 Harbor 任务执行尚待在独立 Linux 宿主机现场验收（当前以内存双阶段假后端及本地单测验证契约）。

| 选择 | 依据 | 代价 | 重新考虑条件 |
| --- | --- | --- | --- |
| 将 `NO_VERDICT` 与 `GRADED(0.0)` 在结构与聚合层面彻底分开 | 防止宿主机 OOM/预检缺失/超时被误判为模型能力下降，污染演进选择信号 | 上游汇总与 Gate 需同时消费 `judged_mean_score`、`conservative_mean_score` 与 `no_verdict_rate` | 当未来所有基准都强制将固定类别运行时超时定义为任务失败（0 分）时按指标声明区分 |
| 先销毁阶段 A 沙箱再启动断网阶段 B | 彻底阻断候选后台残留进程在判分期偷窥 `VerifierBundle` 或篡改奖励文件 | 每次双阶段评测需经历两次容器/沙箱创建与销毁开销 | 仅在轻量不可变快照复用且确认零状态泄漏时考虑镜像级热复用 |
| Harbor 加载期静态拒绝未离线工具安装与宿主机 bind | 在拉起任何容器前拦截隐藏联机依赖与宿主逃逸配置 | 部分未预先打入镜像的旧 Harbor 任务需重新构建离线镜像后方可接入 | 建立统一受控私有 PyPI/APT 镜像代理后可扩展白名单校验规则 |

验证入口见 [主评估器测试](../../../../tests/unit_tests/substrate/test_evaluator.py)、[评估断点续跑测试](../../../../tests/unit_tests/substrate/test_evaluation_resume.py)、[单题恢复测试](../../../../tests/unit_tests/kernel/evaluation/test_evaluation_recovery.py)、[分包与裁决单测](../../../../tests/unit_tests/substrate/evaluation/test_bundles_and_outcomes.py)、[双阶段与复评重放测试](../../../../tests/system_tests/substrate/evaluation/test_two_stage_replay_e2e.py)、[护栏树校验测试](../../../../tests/unit_tests/substrate/evaluation/test_guardrail_check.py)、[主评估三态汇总测试](../../../../tests/unit_tests/substrate/evaluation/test_evaluator_verdict_summary.py) 与 [Harbor 加载测试](../../../../tests/unit_tests/adapters/benchmarks/test_harbor_loader.py)。

## 契约划分与关联

| 规约 | 独立约束的行为 | 使用方 |
| --- | --- | --- |
| [S-05 三分评估引擎规约](../../specs/S-05-evaluation-engine.md) | 评估身份、Train/Validation/Test 反馈隔离、完整性、有限恢复及并发隔离 | `Evaluator`、`ManagedEvaluation`、Gate、Optimize |
| [S-24 Benchmark 接入与准备规约](../../specs/S-24-adapter-preparation.md) | Benchmark 注册、`prepare` 公开/私有产物分离与评分条件绑定 | Benchmark 适配器、`HarborTaskLoader` |
| [S-10 受管执行规约](../../specs/S-10-managed-execution.md) | 进程监督、截止时间与清理证明 | `ManagedEvaluation`、`run_operator_in_subprocess` |
| [S-28 沙箱执行档位与载荷规约](../../specs/S-28-profiles-and-payloads.md) | 隔离后端、`sanitize_copy_out_tar` 清洗与禁回退保证 | `TwoStageEvaluator`、`regrade_from_manifest` |
| [S-23 论文评审规约](../../specs/S-23-paper-refinement.md) | 论文成对盲评与 Judge 裁决表 | 论文场景评测 |
| [S-16 CANNBench 评分规约](../../specs/S-16-cannbench-grading.md) | 官方算子测量协议与产物身份核对 | CANNBench 评测 |

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261105-1420-evaluation-engine` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261109-1449-corsi-evaluation-recovery` | longyongliu | longyongliu@huawei.com |
| `B_20261113_1423_ace-reflection-grading` | longyongliu | longyongliu@huawei.com |
