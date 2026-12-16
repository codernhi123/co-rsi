---
title: 跨算法底座能力缺口登记清单
author: zhouguangliang
author_email: zhouguangliang5@huawei.com
type: N
id: N-20261212-algorithm-substrate-gaps
modules:
- operator-library
- orchestration
- harness-integration
files: []
status: active
---

# 跨算法底座能力缺口登记清单

本清单汇聚各演进算法接入 CO-RSI 时发现的**通用底座能力缺口**（即算法 `README.md` 未对齐表中标注为 `**底座能力补齐**` 的项目），用于识别多算法共性瓶颈并驱动统一的底座升级。

## 维护规则

1. **接入即登记/认领**：每当通过 `corsi-algorithm` 接入新算法且其未对齐表中出现 `**底座能力补齐**` 时，必须在收尾前检查本表——已有同类缺口则将新算法追加到「涉及算法」列，否则按序号递增新增一行。
2. **共性立项触发**：同一缺口关联到 **≥ 2 个算法**时，状态自动升级为 `建议立项`，作为底座迭代的优先输入。
3. **补齐后回填消项**：底座补齐并合入主干后，将状态改为 `已补齐`，并按「涉及算法」列逐一评估是否移除各算法中的临时简化。

## 底座缺口总表

| 缺口 ID | 所属底座模块 | 涉及算法 | 缺失能力与效果影响 | 当前临时简化 | 建议补齐方案 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `GAP-001` | `harness-integration` | `evo_harness` | **任务前独立 Skill Selector 与 Eager Prompt Injection**：每道题执行前按任务描述筛选相关技能子集，并将选中技能正文直接拼入 Solver system prompt（Train/Val/Test 一致）。缺少该能力时，单轮无工具任务（`max_turns=1`）、弱模型或技能库膨胀（20+ 条）场景下懒加载容易漏读技能，削弱演进收益。 | 依赖 `LiteAgent` 内置 `rails/skills.py` 暴露摘要列表，由 Solver 自主调用 `read_skill` 懒加载。 | 在 `LiteAgent`（及通用 Target Harness 适配层）的 `skills` Rail 增加可选 `injection_mode: eager_select` 与 Selector 模型配置，纳入 Target 计量与快照身份约束。 | 待观察 |
| `GAP-002` | `evaluation` / `harness-integration` | `evo_harness`, `wallace` | **Train 公开通道导出 Solver 完整对话态（In-Context Continuation / Step-Level Trace）**：允许反思/消化算子直接延续或通过受管 `HistoryService`（`public_feedback.execution_artifacts`）读取脱敏后的完整 Solver 对话轨迹 `messages`，保留完整工具调用、Skill 打开记录、中间推理链与长文档上下文。缺少该能力时，压缩事件级 `trace` 会丢失部分中间推理细节，未主动发布 `execution_artifacts` 的 Benchmark（如 AIME、SearchQA）在 Wallace RSI 的 `DigesterSwarm` 中也会退化为仅含 `⟦Episode outcome⟧` 摘要。 | Target 与 Worker 解耦，反思/消化算子消费归档后的压缩轨迹与公开反馈（`public_feedback.execution_artifacts`），缺失时自动降级为结果级摘要。 | 扩展 Target/评估归档在 Train 公开反馈中可选导出脱敏后的完整 Solver 对话 `messages`（通过受管 `ScoringContext` / `execution_artifacts` 契约，供受管 Worker 续接或消化，严守 Val/Test 隔离与现有 Benchmark 默认行为不变）。 | 建议立项 |
| `GAP-003` | `orchestration` / `evaluation` | `arbor`, `darwinx`, `modular_rsi` | **`Optimize` 阶段内受管 `TrainProbe` 与多轮自测修复闭环**：允许 Executor/Editor（Optimize 算子）在单次尝试的隔离工作区内自主触发小样本冒烟或完整 Train 试跑，根据真实运行报错与输出迭代修复实现后再提交候选。缺少该能力时，复杂源码改动单次编译/运行失败率偏高，需退化为跨轮 `needs_retry`、基于父快照的内循环重试或外层 `max_gate_repairs` 重试，增加额外编排轮次。 | `Optimize` 仅负责产出单次候选快照，之后由内核依次执行 `Filter`、可选预筛（如 `smoke_eval_size` / `mini_eval` / Execution Validation）与全量 `Train` 评估；失败节点通过外层重试或有界修复循环恢复。 | 将现有 `FilterContext.probe` 的受管 `TrainProbe` 能力按需扩展至 `OptimizeContext`（含次数上限、长时进度回传与统一计量），严禁接触 Validation/Test。 | 建议立项 |
| `GAP-004` | `orchestration` / `kernel-runtime` | `arbor`, `modular_rsi` | **长生命周期受管 Agentic Coordinator/Editor 协议与跨轮上下文压缩**：允许编排层的规划或编辑智能体在长生命周期受管会话中自主调用框架工具（查码、翻阅原始轨迹、派发并发执行、触发验证门禁），同时原生支持上下文压缩、`--resume` 检查点恢复与精确计量。缺少该能力时，需拆分为确定性编排器驱动的分阶段结构化调用，缺少自主多轮按需查码与查轨迹再决策的即兴灵活性。 | 由确定性编排器维护持久化状态机（随 `commit_round` 归档），按阶段分步调用受管 Diagnose/Optimize 算子完成结构化推理、审查与修改。 | 在编排运行时扩展支持受管工具回调、会话压缩与检查点重放的长生命周期 Agentic 执行原语。 | 建议立项 |
| `GAP-005` | `snapshot-storage` / `run-entry` | `adas` | **多异构初始种子快照（Multi-Seed Initial Archive）挂载与预评估**：允许档案/种群类算法在运行初始化阶段挂载多个预置手工基线快照（如 ADAS 的 7 个手工 Agent 设计），统一纳入 `SnapshotStore` 与初始评估账本，而非仅从单一 `expected_root` 启动。缺少该能力时，前几代缺少多样化预评估代码样例，可能略微减慢部分任务的早期收敛速度（论文 Appendix I 验证单根/空初始化仍有效）。 | 以单一 `root` 快照作为 `generation="initial"` 评估入档，并在 Meta Agent 提示词中通过可选 `include_reference_patterns: true` 提供经典设计模式概念启发（不伪造评分）。 | 在运行准备与 `SnapshotStore` 支持可选 `initial_seeds` 多快照目录挂载与规范化冻结，使归档类算法可按需预评估多个初始基线并保持单 `root` 谱系兼容。 | 待观察 |
| `GAP-006` | `evaluation` / `kernel-runtime` | `darwinx` | **单次评估调用动态覆写 `repetitions` 与 `seed`（多保真 `avg@k` 聚合）**：允许编排器在同一次运行的不同阶段按需指定不同的重复采样次数与种子（如预筛 `avg@1`、确认 `avg@3`），并在单份受管评估报告中输出每题聚合均值与方差。缺少该能力时，编排器需拆分为多次独立 `runtime.evaluate` 调用并自行聚合，且无法按样本单独注入不同种子。 | 编排器对同一快照发起 $k$ 次带稳定键（`...:s0..s{k-1}`）的受管 `runtime.evaluate` 调用并自行聚合逐题通过率。 | 在 `runtime.evaluate` / `runtime.submit_evaluation` 支持可选 `repetitions` 与 `seed` 覆写，并在归档报告中保留各次 trial 明细与每题聚合统计，兼容 `--resume` 缓存复用。 | 待观察 |
| `GAP-007` | `harness-integration` | `modular_rsi` | **任务前多模块动态组合器（Task-Aware Function Composer）与 Protocol 级模块调用埋点（`module_trace`）**：每道题执行前按任务描述从各模块的增量变体库中动态选择激活子集，并在执行轨迹中记录各模块方法的真实调用频次，用于激活校验与防死代码。缺少该能力时，候选快照以静态单活模块树执行，无法按题动态切换互斥变体，也难以直接验证新变体在运行时的细粒度调用覆盖。 | 在 CO-RSI 静态候选快照上直接演进各模块受管文件，通过两路提案与 `Function Merge` 控制复杂度，并通过 Execution Validation 验证运行时无崩溃。 | 结合 `GAP-001` 在通用 Target Harness 适配层提供可选的任务前多模块变体路由器及脱敏结构化模块调用埋点，纳入 Target 计量与快照身份约束。 | 待观察 |
