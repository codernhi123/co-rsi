---
title: Co-RSI 模块地图
type: reference
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
---


# Co-RSI 模块地图

按独立职责与维护边界定位模块。新增跨模块能力、状态持久化、缓存、恢复或资源清理前，先按职责表直达所属 Design（当前机制与入口）、Spec（行为保证与不变量）和 Note（历史陷阱与取舍），优先复用已有底座原语，避免局部补丁或重复实现。

```mermaid
flowchart LR
入口与配方 --> 编排与算子
编排与算子 --> 运行内核
运行内核 --> 评估与Harness
运行内核 --> 执行与沙箱
运行内核 --> 快照与记录
快照与记录 --> 运行视图
运行视图 --> RSILab
```

| 模块 | 独立职责 | Design | 核心可复用原语与关联 S / N |
| --- | --- | --- | --- |
| `benchmark-integration` | 数据解释、任务准备和评分适配 | [Benchmark 接入](designs/D-20261105-benchmark-integration/design.md) | 准备/隔离/双轨迹契约：[S-24](specs/S-24-adapter-preparation.md) · [S-29](specs/S-29-local-qa-inputs.md) · [S-38](specs/S-38-swebench.md) |
| `sandbox` | 执行档位、Broker 资源和可信网络 | [沙箱](designs/D-20261114-sandbox/design.md) | 沙箱档位与 Broker 审计：[S-28](specs/S-28-profiles-and-payloads.md) · [S-31](specs/S-31-broker-lifecycle.md) |
| `managed-execution` | 物理调用、结束证明与恢复查询 | [受管执行](designs/D-20261105-managed-execution/design.md) | 结束证据/独立收尾窗口/信号竞争：[S-10](specs/S-10-managed-execution.md) · [N-收尾窗口](notes/N-20261118-independent-cleanup-windows.md) |
| `rsi-lab` | 用户工作区、原生会话、作业控制与结果展示 | [RSI Lab](designs/D-20261123-rsi-lab/design.md) | 轻量摘要/按需正文/轮次绑定：[S-26](specs/S-26-artifact-recipes.md) · [S-32](specs/S-32-experiment-assistant.md) · [S-33](specs/S-33-run-control.md) · [S-34](specs/S-34-result-reading.md) · [N-懒加载详情](notes/N-20261126-lazy-run-detail.md) · [N-展示绑定](notes/N-20261203-rsi-lab-display.md) · [N-独立入口](notes/N-20261207-rsi-lab-standalone.md) |
| `kernel-runtime` | 调用调度、阶段提交和恢复 | [运行内核](designs/D-20261105-kernel-runtime/design.md) | 幂等恢复/`runtime.search`/轮间水位：[S-07](specs/S-07-kernel-runtime.md) · [N-轮间热修订](notes/N-20261203-component-hotfix.md) |
| `recipe-assembly` | 解析 Experiment 与 Recipe、绑定实现和冻结输入 | [配方装配](designs/D-20261105-recipe-assembly/design.md) | 装配校验与模型演进绑定：[S-11](specs/S-11-recipe-assembly.md) · [S-37](specs/S-37-model-rsi.md) |
| `evaluation` | Train、Validation 与 Sealed 的执行和反馈隔离 | [评估引擎](designs/D-20261105-evaluation/design.md) | 三分隔离、`failure_scored` 分母：[S-05](specs/S-05-evaluation-engine.md) |
| `orchestration` | 安排阶段、绑定算子与提交方法状态 | [演进编排](designs/D-20261116-orchestration/design.md) | 算子契约/`history_query`/轮间水位：[S-01](specs/S-01-operator-contracts.md) · [S-21](specs/S-21-orchestration.md) · [N-轮间热修订](notes/N-20261203-component-hotfix.md) · [N-底座缺口](notes/N-20261212-algorithm-substrate-gaps.md) |
| `checkpoint` | 轮末清单、历史分支、训练步日志、会话现场和模型引用 | [检查点](designs/D-20261210-checkpoint/design.md) | 轮末事件、历史分支与模型引用：[S-04](specs/S-04-version-records.md) · [S-12](specs/S-12-unified-cli.md) · [S-21](specs/S-21-orchestration.md) · [S-33](specs/S-33-run-control.md) · [S-37](specs/S-37-model-rsi.md) |
| `harness-integration` | 注册 Target 与 Worker、装载候选资源和后端环境 | [Harness 接入](designs/D-20261125-harness-integration/design.md) | 统一 Target/Worker/源码构建：[S-15](specs/S-15-agent-components.md) · [S-30](specs/S-30-harness-base.md) · [N-响应信封](notes/N-20261119-component-diagnosis-envelope.md) · [N-镜像缓存](notes/N-20261124-jiuwen-image-import-cache.md) · [N-底座缺口](notes/N-20261212-algorithm-substrate-gaps.md) |
| `run-views` | 从正式记录生成报告、进度和比较视图 | [运行视图](designs/D-20261109-run-views/design.md) | 报告发布与共享记录投影 `records.py`：[S-27](specs/S-27-reports-and-progress.md) |
| `paper-refinement` | 论文候选、编译、双向盲评与领域准入 | [论文优化](designs/D-20261112-paper-refinement/design.md) | 双向盲评与准入规约：[S-23](specs/S-23-paper-refinement.md) |
| `snapshot-storage` | 双线内容寻址存储、受限工作区、租约与引用保护 | [快照存储](designs/D-20261105-snapshot-storage/design.md) | CAS 快照与模型权重：[S-02](specs/S-02-snapshot-management.md) · [S-37](specs/S-37-model-rsi.md) |
| `scope` | 文件可见性、只读优先级与实际差异约束 | [Scope 权限](designs/D-20261105-scope/design.md) | `NoAccess > Readonly > Editable`：[S-03](specs/S-03-surface-permissions.md) |
| `run-records` | 版本、尝试、正式事件与关联产物的持久化 | [运行记录](designs/D-20261105-run-records/design.md) | Archive/Attempt 权威账本与写放大防护：[S-04](specs/S-04-version-records.md) · [N-懒加载详情](notes/N-20261126-lazy-run-detail.md) |
| `metering` | 物理调用用量、价格快照与预算保护 | [调用计量](designs/D-20261105-metering/design.md) | `UsageStats`、软预算与模型计算：[S-06](specs/S-06-call-metering.md) · [S-37](specs/S-37-model-rsi.md) |
| `observability` | 过程日志、事件关联与脱敏 | [运行观测](designs/D-20261105-observability/design.md) | 运行事件流与日志脱敏：[S-14](specs/S-14-runtime-logging.md) |
| `run-entry` | CLI、运行准备、格式识别和恢复入口 | [运行入口](designs/D-20261105-run-entry/design.md) | 统一 CLI、切分支、热修订与记录迁移：[S-12](specs/S-12-unified-cli.md) · [S-22](specs/S-22-run-record-migration.md) · [N-轮间热修订](notes/N-20261203-component-hotfix.md) |
| `doctor` | 声明式资源检查、主动探测与启动前校验 | [环境预检](designs/D-20261114-doctor/design.md) | 启动前组件与模型探测：[S-20](specs/S-20-doctor.md) |
| `operator-library` | 通用与算法专属阶段策略、领域任务函数 | [算子策略库](designs/D-20261105-operator-library/design.md) | 六步算子与 Worker 策略：[S-08](specs/S-08-basic-operators.md) · [S-19](specs/S-19-agentic-mutator.md) · [N-截断](notes/N-20261125-ahe-evidence-truncation.md) · [N-共享文件](notes/N-20261125-shared-context-probe-validation.md) · [N-空交付](notes/N-20261126-compaction-empty-delivery.md) · [N-底座缺口](notes/N-20261212-algorithm-substrate-gaps.md) |
| `cannbench` | 固定算子源码、官方评分、受管探针与准入 | [CANNBench 产物优化](designs/D-20261109-cannbench/design.md) | 评分、探针与路径隔离：[S-16](specs/S-16-cannbench-grading.md) · [S-17](specs/S-17-cannbench-product-tuning.md) · [N-探针隔离](notes/N-20261127-cannbench-probe-summary-python-isolation.md) |
| `werewolf-arena` | 游戏状态、玩家会话与多角色候选评估 | [狼人杀场景](designs/D-20261123-werewolf-arena/design.md) | 群体游戏、私有练习与按用途归档：[S-35](specs/S-35-werewolf-arena.md) · [S-36](specs/S-36-games.md) · [N-游戏迁移](notes/N-20261203-games-migration.md) · [N-游戏归档](notes/N-20261207-game-storage.md) |
| `host-runtime` | 选择、启动和复用本地或外部 Broker | [宿主运行环境](designs/D-20261124-host-runtime/design.md) | Broker 发现与热修订继承：[S-25](specs/S-25-broker-selection.md) · [N-轮间热修订](notes/N-20261203-component-hotfix.md) |

D 使用 `D-YYYYMMDD-<module>` 目录，S 使用全局唯一编号的 `specs/S-NN-<topic>.md` 平铺，N 使用 `N-YYYYMMDD-<topic>.md` 平铺，通过 `modules` 与相关 D 关联。研究条件与方法变体由[SearchQA 案例](../../examples/searchqa_harness/README.md)与[历史迁移配方和数据](../../docs/zh/how-to/operations/transfer-candidates.md#历史迁移配方和数据)维护，文档写作与只读校验见[维护规则](../skills/corsi-doc-writing/references/document-metadata.md)。
