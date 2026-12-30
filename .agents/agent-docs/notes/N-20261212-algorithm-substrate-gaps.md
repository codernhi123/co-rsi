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

1. **接入即登记/认领**：每当通过 `corsi-algorithm` 接入新算法且其未对齐表中出现 `**底座能力补齐**` 时，必须在收尾前检查本表——已有同类缺口则将新算法追加到「涉及算法」列并刷新「登记 / 更新日期」，否则按序号递增新增一行并填写登记日期。
2. **共性立项触发**：同一缺口关联到 **≥ 2 个算法**时，状态自动升级为 `建议立项`，作为底座迭代的优先输入。
3. **补齐后回填消项**：底座补齐并合入主干后，将状态改为 `已补齐` 并刷新更新日期，再按「涉及算法」列逐一评估是否移除各算法中的临时简化。

## 底座缺口总表

| 缺口 ID | 所属底座模块 | 涉及算法 | 缺失能力与效果影响 | 当前临时简化 | 建议补齐方案 | 状态 | 登记 / 更新日期 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `GAP-001` | `harness-integration` | `evo_harness`, `dynamic_cheatsheet` | **任务前独立 Skill / 历史例题检索器与 Eager Prompt Injection**：每道题执行前按任务描述筛选相关技能子集或相似历史例题，并将选中正文直接拼入 Solver system prompt（Train/Val/Test 一致）。缺少该能力时，单轮无工具任务（`max_turns=1`）、技能库膨胀（20+ 条）或 Dynamic Cheatsheet 检索合成变体（`DC_RetrievalSynthesis` / `DC_CumulativeRetrieval`）无法按题动态检索注入（与 `GAP-007` 同属每题执行前动态资产路由）。 | `evo_harness` 依赖 `LiteAgent` 内置 `rails/skills.py` 暴露摘要列表由 Solver 懒加载；`dynamic_cheatsheet` 当前实现离线累积版 `DC_Cumulative`。 | 结合 `GAP-007` 在 `LiteAgent`（及通用 Target Harness 适配层）增加可选 `injection_mode: eager_select` 与受管任务前检索器配置，纳入 Target 计量与快照身份约束。 | 建议立项 | 2026-12-14 / 2026-12-25 |
| `GAP-002` | `evaluation` / `harness-integration` | `evo_harness` | **Train 公开通道导出 Solver 完整对话态（In-Context Continuation）**：允许反思算子直接延续 Solver 刚完成该题的多轮对话上下文追问反思，保留完整推理链与长文档上下文。缺少该能力时，压缩事件级 `trace` 会丢失部分中间推理与长上下文细节。 | Target 与 Worker 解耦，反思算子消费归档后的压缩轨迹与公开反馈做独立 LLM 调用。 | 扩展 Target/评估归档在 Train 公开反馈中可选导出脱敏后的完整 Solver 对话 `messages`，供受管 Worker 直接续接多轮反思（严守 Val/Test 隔离）。 | 待观察 | 2026-12-14 |
| `GAP-003` | `orchestration` / `evaluation` | `arbor`, `darwinx`, `modular_rsi` | **`Optimize` 阶段内受管 `TrainProbe` 与多轮自测修复闭环**：允许 Executor/Editor（Optimize 算子）在单次尝试的隔离工作区内自主触发小样本冒烟或完整 Train 试跑，根据真实运行报错与输出迭代修复实现后再提交候选。缺少该能力时，复杂源码改动单次编译/运行失败率偏高，需退化为跨轮 `needs_retry`、基于父快照的内循环重试或外层 `max_gate_repairs` 重试，增加额外编排轮次。 | `Optimize` 仅负责产出单次候选快照，之后由内核依次执行 `Filter`、可选预筛（如 `smoke_eval_size` / `mini_eval` / Execution Validation）与全量 `Train` 评估；失败节点通过外层重试或有界修复循环恢复。 | 将现有 `FilterContext.probe` 的受管 `TrainProbe` 能力按需扩展至 `OptimizeContext`（含次数上限、长时进度回传与统一计量），严禁接触 Validation/Test。 | 建议立项 | 2026-12-14 / 2026-12-17 |
| `GAP-004` | `orchestration` / `kernel-runtime` | `arbor`, `modular_rsi`, `autosaddler`, `harness2` | **长生命周期受管 Agentic Coordinator/Editor 协议与跨轮上下文压缩**：允许编排层的规划或编辑智能体在长生命周期受管会话中自主调用框架工具（查码、翻阅原始轨迹、派发并发执行、触发验证门禁），同时原生支持上下文压缩、`--resume` 检查点恢复与精确计量。缺少该能力时，需拆分为确定性编排器驱动的分阶段结构化调用，缺少自主多轮按需查码与查轨迹再决策的即兴灵活性。 | 由确定性编排器维护持久化状态机（随 `commit_round` 归档），按阶段分步调用受管 Diagnose/Optimize 算子完成结构化推理、审查与修改。 | 在编排运行时扩展支持受管工具回调、会话压缩与检查点重放的长生命周期 Agentic 执行原语。 | 建议立项 | 2026-12-14 / 2026-12-19 |
| `GAP-005` | `snapshot-storage` / `run-entry` | `adas` | **多异构初始种子快照（Multi-Seed Initial Archive）挂载与预评估**：允许档案/种群类算法在运行初始化阶段挂载多个预置手工基线快照（如 ADAS 的 7 个手工 Agent 设计），统一纳入 `SnapshotStore` 与初始评估账本，而非仅从单一 `expected_root` 启动。缺少该能力时，前几代缺少多样化预评估代码样例，可能略微减慢部分任务的早期收敛速度（论文 Appendix I 验证单根/空初始化仍有效）。 | 以单一 `root` 快照作为 `generation="initial"` 评估入档，并在 Meta Agent 提示词中通过可选 `include_reference_patterns: true` 提供经典设计模式概念启发（不伪造评分）。 | 在运行准备与 `SnapshotStore` 支持可选 `initial_seeds` 多快照目录挂载与规范化冻结，使归档类算法可按需预评估多个初始基线并保持单 `root` 谱系兼容。 | 待观察 | 2026-12-17 |
| `GAP-006` | `evaluation` / `kernel-runtime` | `darwinx`, `modular_rsi`, `harness2` | **单次评估调用动态覆写 `repetitions` 与 `seed`（多保真 `avg@k` / `K`-roll 聚合）**：允许编排器在同一次运行的不同阶段按需指定不同的重复采样次数与种子（如 DarwinX 的预筛 `avg@1` vs 确认 `avg@3`，或 ModularRSI 的 Stage A `k_rollouts=3` vs Gate 3 / Val 单次评测），并在单份受管评估报告中输出每题聚合均值与方差。缺少该能力时，编排器需拆分为多次独立 `runtime.evaluate` 调用并自行聚合，且无法按样本单独注入不同种子。 | 编排器在 `evaluation.repetitions == 1` 时对同一快照连发 $k$ 次带稳定键的受管 `runtime.evaluate` 调用并自行聚合逐题结果（ModularRSI 在全局 `repetitions >= k_rollouts` 时虽可复用，但会放大 Gate 3 / Val 开销）。 | 在 `runtime.evaluate` / `runtime.submit_evaluation` 支持可选 `repetitions` 与 `seed` 覆写，并在归档报告中保留各次 trial 明细与每题聚合统计，兼容 `--resume` 缓存复用。 | 建议立项 | 2026-12-17 / 2026-12-19 |
| `GAP-007` | `harness-integration` | `modular_rsi` | **任务前多模块动态组合器（Task-Aware Function Composer）与 Protocol 级模块调用埋点（`module_trace`）**：每道题执行前按任务描述从各模块的增量变体库中动态选择激活子集，并在执行轨迹中记录各模块方法的真实调用频次，用于激活校验与防死代码。缺少该能力时，候选快照以静态单活模块树执行，无法按题动态切换互斥变体，也难以直接验证新变体在运行时的细粒度调用覆盖。 | 在 CO-RSI 静态候选快照上直接演进各模块受管文件，通过两路提案与 `Function Merge` 控制复杂度，并通过 Execution Validation 验证运行时无崩溃。 | 结合 `GAP-001` 在通用 Target Harness 适配层提供可选的任务前多模块变体路由器及脱敏结构化模块调用埋点，纳入 Target 计量与快照身份约束。 | 待观察 | 2026-12-17 |
| `GAP-008` | `orchestration` / `kernel-runtime` | `darwinx`, `modular_rsi`, `autosaddler`, `harness2`, `miprov2` | **独立控制面模型调用阶段（`Select` / `Reflect` / 规划）与无 LLM 确定性多父本快照组合原语**：内核目前仅向 `Diagnose` / `Optimize` / 特定 `Filter` 注入受管 `model`，且每次受管算子调用均须挂靠在候选 `Attempt` 账本下；导致基于 LLM 的父本选择、跨轮反思或无 LLM 的确定性整文件多父本组合不得不借壳 `Diagnose` / `Optimize` 阶段并占用 `control=True` 尝试记录，与候选终态评测证据契约存在职责耦合。 | 由编排器在 `Diagnose` 算子内按模式路由控制面会话（`evolve`/`reflect`/`parent_select`/`summarize_dataset`/`propose_instruction`），在 `Optimize` 算子内承接确定性整文件拼装，并将控制尝试锚定到已有正式评测报告的快照以规范收口。 | 在内核编排运行时提供独立于候选 `Attempt` 账本的受管控制面调用原语（为 `Select` 与反思注入受管 `model` 和计量）及受 `ScopeGuard` 约束的确定性多父本快照组合接口。 | 建议立项 | 2026-12-18 / 2026-12-25 |
| `GAP-009` | `harness-integration` / `evaluation` | `memevolve` | **受管在线记忆生命周期**：显式管理同一运行中跨任务的记忆更新、读取、隔离与恢复。缺少统一契约时，无法在单次评估批内衡量实时在线记忆适应并确保不同候选在等价状态下比较。 | 外层已实现 LiteAgent Python Memory Rail（`rails/memory.py` + `middleware/memory_store.json` + `agent.yaml`）代码级架构元演进；内层批后由受管算子蒸馏/整合不可变记忆快照，评估批内不跨题写入。 | 定义读写边界、快照归属、前缀缓存键、计量和恢复协议；Val/Test 不得向演进反馈。 | 待观察 | 2026-12-16 / 2026-12-25 |
| `GAP-010` | `harness-integration` / `evaluation` | `textgrad`, `miprov2` | **进程内多节点自动微分计算图与多 Predictor 程序追踪（`SUB-D`）**：允许将 Target 内部多步串联 LLM/工具调用（含 DSPy 多 Predictor `Signature` 与多模态变量）暴露为结构化节点图，实现逐节点文本梯度归因或逐模块 `(instruction, demos)` 联合优化。缺少该能力时，黑盒 Target 仅能按声明的可编辑文件粒度演进。 | TextGrad 对标准 2 层 Prompt 图完整实现两跳链式反传；MIPROv2 按可编辑 Prompt 文件维度联合搜索 `(instruction, demos)`；多模块串联程序与多模态任务暂做文件级简化。 | 在 Target 执行轨迹与评估协议中可选暴露结构化多节点中间变量依赖图及多模态载荷引用，供受管反传或提议算子按节点归因与组合。 | 建议立项 | 2026-12-22 / 2026-12-25 |
