# 评估、版本比较、复评边界与双轨计量

一份评分只有绑定到具体的快照版本、任务集合、评分协议与执行条件时才具有可比性；脱离这些条件直接对比两个数字，最容易把基础设施故障、失败替代分或数据泄漏误判为算法改进。总体架构与沙箱边界见 [Co-RSI 架构](architecture.md) 与 [V2 三边界清洁沙箱架构](sandbox-architecture.md)。

---

## 一、三态裁决与 `failure_score=0` 撞车陷阱

只用一个平均分，无法区分“模型答错了”与“基础设施故障被填了 0 分”。假设 100 题中 90 题完成且均分 0.0、10 题因沙箱 OOM 被强行填 0，结果表面上与“100 题全部真实答错”完全一致——这就是 **`failure_score=0` 撞车陷阱**。

Co-RSI 在两阶段评测层通过 `VerdictState` 显式拆分三态结果，并在 `outcomes.py` 中禁止把 `NO_VERDICT` 强行折算为 `0.0`：

| `VerdictState` | 含义 | `has_verdict` | `score` |
| --- | --- | --- | --- |
| `GRADED` | 获得真实、有限数值判分 | `true` | 有限浮点数 |
| `NO_VERDICT` | 基础设施或判分器异常，未产生有效裁决 | `false` | `null`（必填 `failure_category`） |
| `GUARDRAIL_REJECTED` | 触发不可变护栏违规（如修改 `guardrails/**` 或 `SECURITY.md`） | `false` | `null` |

`NO_VERDICT` 细分 7 类 `NoVerdictCategory`：`PREFLIGHT_UNAVAILABLE`、`SANDBOX_OOM`、`EXEC_TIMEOUT_124`、`EGRESS_VAULT_FAULT`、`VERIFIER_OUTPUT_INVALID`、`ARTIFACT_COLLECTION_FAILED` 与 `CANCELLED`。

汇总时同时保留固定计划分母与两种均值，避免静默掩盖缺失：

- **常规任务报告**：用 `score_source` 区分真实判分与预声明失败分；`complete`、`valid` / `coverage`、`failure_scored` 各自独立统计。标为 `zero_is_failure` 的指标默认用 0，耗时等指标须显式声明失败分。
- **两阶段评测聚合（`aggregate_outcomes`）**：输出 `total`、`graded_count`、`no_verdict_count`、`guardrail_rejected_count`、`no_verdict_rate`、`judged_mean_score`（仅对 `GRADED` 求均值）以及 `conservative_mean_score`（分母含 `GUARDRAIL_REJECTED`，仍排除 `NO_VERDICT` 设施故障）。

源码入口：[三态裁决与聚合](../../../src/corsi/substrate/evaluation/outcomes.py) · [护栏校验](../../../src/corsi/substrate/evaluation/guardrail_check.py) · [评测引擎](../../../src/corsi/substrate/evaluation/evaluator.py) · [报告契约](../../../src/corsi/contracts/evaluation.py)

---

## 二、两阶段物理拆包与三层无重跑复评边界

容器与工具类任务通过 `CandidateBundle` 与 `VerifierBundle` 将公开任务资产和私有判分脚本物理隔离，避免候选在执行阶段窥探或篡改评分逻辑：

![两阶段隔离复评、三态裁决与双轨计量架构](../images/architecture/evaluation-two-stage-regrade.svg)

`regrade_from_manifest` 基于已落盘的 `ArtifactManifest` 独立重跑 Stage B，并在血缘中记录 `source_execution_id` 与 `agent_execution=None`。开始判分前强制执行四项校验，任一失败抛出 `RegradeError`：源执行已完成（`source_completed=True`）、`task_id` 完全一致、必填输入齐全、以及每个产物磁盘字节的 SHA-256 与清单吻合。

### 三层复评边界：什么时候允许无重跑复评

| 证据层 | 依赖内容 | 允许无重跑复评的条件 | 必须拒绝或重跑的情形 |
| --- | --- | --- | --- |
| 答案层 | 已提交的模型文本回答 | 调整文本规则或补充 LLM/VLM 判分标准 | 缺失原始回答或答案被截断 |
| 已采集产物层 | `ArtifactManifest` + 哈希校验产物目录 | 更换 `VerifierBundle`、重跑离线脚本 | 清单不完整、必填产物缺失或 SHA-256 不匹配 |
| 补丁与环境层 | 源码补丁 + 当时的依赖与容器状态 | 运行时快照与依赖均已冻结且可复现 | 缺乏运行态现场（如远端临时数据库或外部动态状态） |

源码入口：[两阶段拆包与清单](../../../src/corsi/substrate/evaluation/bundles.py) · [离线复评](../../../src/corsi/substrate/evaluation/regrade.py)

---

## 三、跨版本可比性四不变量与 Gate 防串话

正式对比前，框架逐项核对四项硬条件；任意一项不匹配都拒绝给出改进结论，不做近似折算：

| 不变量 | 核对内容 | 为什么不能放宽 |
| --- | --- | --- |
| 完成度 | 基线与候选都具备完整的最终 Test 结果 | 局部样本容易受任务顺序与难度分布偏差影响 |
| 任务与快照 | 初始快照一致，任务成员及内容身份完全相同 | 增删题或改写题面会让前后分数失去共同基准 |
| 协议与环境 | `grader_id`、指标、失败分、重复次数与 `runtime_id` 一致 | 更换评分脚本、失败分规则或运行时会引入系统性偏移 |
| 实际模型 | 实际调用的答题模型一致（取自可信计量，而非环境变量名） | 同一个环境变量名在不同时间可能指向不同模型 |

同时，Gate 对准入证据做严格身份核对：手动触发的 `audit` 报告或身份不匹配的外部报告不能绕过 Gate 校验直接进入晋升流；`guardrail_check` 确保不可变资产类别 `GUARDRAILS`（如 `guardrails/**`、`SECURITY.md`）未被候选篡改。

对于允许单题超时按失败分结算的受管任务，`score_on_execution_timeout` 仅在**已确认清理且重试耗尽**后才放行计分；共享设施故障与未确认清理仍中止运行。

> **三类易混结论的分界**：候选获得评分（仅证明已完成评测）≠ 候选被晋升（在 Validation 胜出）≠ 最终测试改善（必须由基线与最终选中版本在同条件下的两份完整 Test 报告共同证明）。

源码入口：[Gate 输入校验](../../../src/corsi/contracts/validation.py) · [跨运行比较](../../../src/corsi/views/comparison.py)

---

## 四、双轨遥测与真实计量不变量

运行观测与正式账本具有不同的可靠性要求。Co-RSI 将二者物理拆轨：

| 轨道 | 实现模块 | 可靠性与边界 |
| --- | --- | --- |
| 观测流（可丢弃） | `ObservationStream` | 有界内存队列（默认 `1 MiB`）+ 分段轮转 JSONL（默认 `4 MiB`、保留 16 段）；队列满或写盘故障时记录 `dropped`/`losses`，**绝不反压阻塞或拖垮主实验** |
| 正式归档与计量（强持久） | `Archive` / `metering/` | 独立持久化正式结果与 Token/费用回执，与观测流解耦 |

计量遵循四条硬约束：

- **单一响应流一份计量**：避免网关层与调用层对同一批 Token 重复累计。
- **未知绝不填 `0`**：缺失用量回执或缺少模型报价时，费用保留为未知并标记不完整，不伪造零成本。
- **答案无效不抹除真实账单**：即便候选超时、解析失败或未通过护栏，已经发生的模型调用仍按真实回执入账。
- **日志反向脱敏**：`log_redaction` 在观测与日志落盘前抹除凭据特征；报告刷新仅从已提交事实重建，无需重跑模型或评分器。

报价文件查找顺序、档位规则与校验约束见[模型报价规范](../reference/model-pricing.md)。

源码入口：[观测流](../../../src/corsi/substrate/telemetry/observation_stream.py) · [日志脱敏](../../../src/corsi/substrate/telemetry/log_redaction.py) · [计量与报价](../../../src/corsi/substrate/metering/pricing.py)

---

**继续阅读** · [Co-RSI 架构](architecture.md) · [运行身份、调度、租约与恢复](execution-and-recovery.md) · [模型报价规范](../reference/model-pricing.md) · [配置声明式裁判](../how-to/configure/judge.md) · [查看、恢复和比较已有运行](../how-to/operations/manage-runs.md)
