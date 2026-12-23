---
title: 检查点设计
author: william9200000
author_email: wangchen309@h-partners.com
type: D
id: D-20261210-checkpoint
modules:
- checkpoint
files:
- corsi/kernel/checkpoint/publish.py
- corsi/kernel/checkpoint/restore.py
- corsi/kernel/checkpoint/catalog.py
- corsi/kernel/checkpoint/branch.py
- corsi/kernel/checkpoint/compatibility.py
- corsi/kernel/checkpoint/training.py
- corsi/kernel/checkpoint/session.py
- corsi/kernel/checkpoint/model_ref.py
---

# 检查点设计

一次 SearchQA 的 `default` 运行在第 3 轮裁决后发布 `checkpoints/round-3.json`，算法状态写在 `checkpoints/round-3.state.json`。用户执行 `corsi checkpoint create --source ./run-a --source-run-id RUN_ID --checkpoint-id round:3 --output ./run-b` 时，检查点模块核对清单版本、状态摘要和依赖，再发布一个从第 4 轮开始的独立运行。原文件字节保持不变。

## 职责与代码组织

模块负责轮末清单、训练步日志、容器会话现场和快照内模型引用的读写。编排器通过 `commit_round` / `import_round` 提交方法状态，不写清单文件。算法在自己的 `checkpoint.py` 中导出状态、读取历史版本并规划导入。CLI 与 RSI Lab 共用 `list`、`preview`、`create`。Trainer 仍执行训练命令，Worker 仍持有轮次锁和 Broker 派发，BlobStore 仍保存权重字节。

```text
corsi/kernel/checkpoint/
├── contracts.py        # 状态包、导入上下文和导入计划
├── manifest.py         # 公共清单的编码、读取和结构校验
├── publish.py          # 收集依赖，保存状态，提交轮末
├── catalog.py          # 查询已提交轮末和可用候选
├── branch.py           # 预览、装配和发布独立分支
├── restore.py          # 核验资源，调用目标算法的状态读取器
├── compatibility.py    # 公共清单版本识别和读取分派
├── binding.py          # 按方法名取得算法 checkpoint 实现
├── algorithm.py        # 稳定字段编码和未声明方法的 JSON 读取
├── training.py         # 训练步日志，以及编号恢复目录
├── session.py          # broker-checkpoints 与 pending.json
└── model_ref.py        # 读取 model/checkpoint_ref.json
```

| 组成部分 | 负责的行为 | 交接对象与内容 | 代码入口 |
| --- | --- | --- | --- |
| 轮末发布 | 写入状态文件和 `checkpoints/round-N.json`，再追加 `checkpoint_committed` | 编排器提交方法、轮次、状态和快照 | [publish](../../../../corsi/kernel/checkpoint/publish.py) |
| 历史选择 | 按 `source_run_id` 加节点或轮末 ID 定位 | CLI、RSI Lab、热修复读取源运行 | [catalog.py](../../../../corsi/kernel/checkpoint/catalog.py) |
| 分支导入 | 核对依赖摘要后发布新 `run_id` | 新运行的 Journal 读取 `branch:state` | [branch.py](../../../../corsi/kernel/checkpoint/branch.py) |
| 算法状态 | 导出稳定字段、声明快照和评测、规划重评 | 框架按方法绑定调用 `dump`、`load`、`plan_import` | [publish](../../../../corsi/kernel/checkpoint/publish.py) |
| 训练步日志 | 按作业指纹记录步号和恢复载荷 | Trainer 在同一次训练调用内续跑 | [CheckpointJournal](../../../../corsi/kernel/checkpoint/training.py) |
| 会话现场 | 保存 `broker-checkpoints/` 与 `pending.json` | 容器会话在下一轮编辑前恢复对话 | [session.py](../../../../corsi/kernel/checkpoint/session.py) |
| 模型引用 | 从候选快照读取 `ModelRef` | Target 和内核据此定位 BlobStore 权重 | [model_ref.py](../../../../corsi/kernel/checkpoint/model_ref.py) |

## 核心模型与事实归属

新发布的公共清单使用 `schema_version` 2。算法状态单独保存，并带自己的 `state_version`。兼容身份是算法 ID 加状态版本，不使用 Python 类路径。`default` 与 `multi_candidate` 可以互读；其余方法只读取同名清单。schema 1 清单仍可读取，导入时把内嵌状态交给同一套算法读取器。其他清单版本直接拒绝。

| 对象 | 身份与作用域 | 写入方 | 读取方 | 权威来源或派生依据 |
| --- | --- | --- | --- | --- |
| 轮末清单 | `checkpoint:round:<轮次>`，文件 `checkpoints/round-N.json` | `publish` | 分支导入、`import_round` | 归档事件 `checkpoint_committed`；同键内容冲突则拒绝覆盖 |
| 算法状态 | `checkpoints/round-N.state.json`，由清单中的摘要引用 | `publish` | 目标算法的 `load` | 状态文件字节的 SHA-256 |
| 候选节点 | `source_run_id`、`node_id`、`snapshot_id` | 归档投影 | 从候选重新开始的分支 | 正式尝试与快照事件；无变化节点可引用父快照 |
| 导入状态 | 新运行的 `branch:state` | `create` | 对应编排器的 `import_round` | 源清单的已核对字节，以及算法 `plan_import` 给出的重评列表 |
| 训练步日志 | `trainer_checkpoints/<作业指纹>/journal.json` | `CheckpointJournal` | 同一次训练调用 | 日志中的 `schema_version`、指纹和 `latest_checkpoint` |
| 会话现场 | 会话目录下的 `broker-checkpoints/<序号>` | 容器会话交付 | 下一次编辑前的准备 | `pending.json` 与会话 `binding`、`scope_id` |
| 模型引用 | 快照内 `model/checkpoint_ref.json` | Trainer 提交候选时写入快照 | Target、内核 | `ModelRef` 与 BlobStore 的 SHA-256 |

`Kernel.checkpoint(label)` 是运行时注入的观察回调，默认不落盘。它不代表上述任一对象。归档事件种类仍由 Archive 统一校验；本模块是 `checkpoint_committed` 与 `checkpoint_imported` 的业务写入方。

## 一次完整运行

`default`、`multi_candidate`、`population`、`artifact_group`、`tree_exploration`、`ace`、`ahe`、`opro`、`rrsi`、`skillopt`、`dgm`、`hyperagents`、`meta_harness`、`evo_harness` 和 `arbor` 在本轮裁决完成后调用 `commit_round`。`publish` 在 Recipe 身份已经提交时工作。它调用该方法的 `dump`，把显式传入的快照合并进依赖，补齐根快照、谱系、变更摘要和计量进度。算法声明的评测 ID 若不存在，发布失败并指出该 ID。调用方传入的 baseline 评测在归档中存在时一并收集；该记录不存在时继续发布。

目标清单已存在且方法、状态、请求快照一致时，只补同一条事件并返回原内容。树探索还要求该轮的 evolution-round 提交已经存在，并只收集该序号之前的谱系和评测。

状态文件先写入。清单写完后，`publish` 先触发 `checkpoint:before-commit`，再追加 `checkpoint_committed`。列表只承认带这条事件的轮末。

```mermaid
sequenceDiagram
    participant O as 编排器
    participant C as checkpoint.publish
    participant A as 算法 checkpoint
    participant R as Archive
    O->>C: method、轮次、状态、快照
    C->>A: dump
    A-->>C: 状态字段、快照和评测 ID
    C->>R: 写入状态文件和 round-N.json
    C->>R: 追加 checkpoint_committed
    R-->>O: 返回已发布清单
```

`preview` 返回起始轮、继承评测、待重评快照和将重建的会话，不创建目录。待重评列表来自目标算法的 `plan_import`，并按该计划的顺序保存。`create` 重新读取源清单和依赖摘要，在源目录之外的临时目录装配，核对通过后改名到目标路径。目标已存在、目标位于源目录之内，或导入被取消时，不留下可恢复的运行。

`import_round` 按 `branch:import` 中的重评列表执行验证集评测。计划引用未导入快照时，在派发前拒绝。基线已经覆盖的候选复用其报告。

ACE 要求 online/offline 模式与源运行相同。OPRO 要求 Scope 相同。SkillOpt 要求编排器配置与源运行相同。ACE、AHE、OPRO、RRSI、SkillOpt、DGM、HyperAgents、Meta-Harness、Evo-Harness、Arbor 和树探索在评测条件变化时拒绝轮末分支，调用方改选候选节点并从第 1 轮开始。`evaluation` 与 `composite` 不发布轮末清单。没有声明轮末能力的方法若调用 `commit_round`，使用 JSON 状态读取器，并把显式快照并入依赖。

## 失败、资源与恢复

同一轮次重试必须得到同一份状态和同一组快照。内容不同，或状态无法按该方法导出时，报冲突并保持已有文件的原字节。源快照、状态文件或依赖产物的 SHA-256 不符时拒绝导入。清单版本不是 1 或 2，算法状态版本不是当前读取器支持的版本，或方法不在互读范围内时，导入拒绝该状态。

原运行的 `--resume` 不读取轮末清单来恢复半轮调用。轮内进度仍以 Journal 和正式事件为准，并核对当时保存的实现身份。

分支会重建 Worker 会话目录并更换 `scope_id`，不复制旧会话现场。模型权重继续留在 BlobStore，新运行通过快照里的引用复用。训练步日志只服务同一次 Optimize；该调用提交后，后续评测以候选快照中的模型引用为准。

## 关键选择与适用边界

轮末清单、轮内调用记录、训练步日志和会话现场的恢复粒度不同，所以磁盘目录保持分开。方法差异由算法自己的 checkpoint 模块提供：树探索收集截止序号之前的谱系，RRSI 用决策事件投影轮次，ACE 额外核对反思评测和 online/offline 模式，OPRO 要求原来的 Scope，SkillOpt 核对原编排器配置并带上验证评测，DGM 与 HyperAgents 收集档案节点的 `eval_ids`，Meta-Harness 收集 `train_eval_id`，Evo-Harness 收集 `best_validation`，Arbor 收集 `eval_ids`。谱系节点还保存 `generation`、`decision_evaluations` 和 `search_decision`。

已有运行不改写 `checkpoints/round-N.json`。短名或类路径变化不影响已发布清单的读取；读取看清单里的算法 ID、清单版本和状态版本。

## 兼容边界

schema 1 可以继续读取。schema 2 是当前写入格式。其他 `schema_version` 由读取入口拒绝，源文件不改写。当前没有把 schema 1 改写成 schema 2 的转换器；导入 schema 1 时在内存中解码内嵌状态，再交给算法 `load`。算法状态版本不是 1 时拒绝，不按字段名猜测。

只有 `default` 与 `multi_candidate` 可以互相读取。其余方法只读取同名清单。磁盘路径仍是 `checkpoints/round-N.json`、`trainer_checkpoints/<指纹>/`、会话下的 `broker-checkpoints/`，以及快照内的 `model/checkpoint_ref.json`。schema 2 另外写入 `checkpoints/round-N.state.json`。

归档事件表、快照存储、BlobStore、权重合并和 `Kernel.checkpoint(label)` 不在本模块。编排器继续只调用 `commit_round` 与 `import_round`。这次拆分不改变 S-04、S-21 和 S-37 已经规定的结果，因此不新增 Spec。

## 契约划分与关联

| 规约 | 独立约束的行为 | 使用方 |
| --- | --- | --- |
| [S-04 历史选择与轮末提交](../../specs/S-04-version-records.md#历史选择与轮末提交) | 轮末事件、稳定键和清单不改写 | 发布与分支 |
| [S-21 轮末状态与分支导入](../../specs/S-21-orchestration.md#15-轮末状态与分支导入) | 各方法携带的状态，以及导入后的评测条件 | 编排器 |
| [S-12 历史分支入口](../../specs/S-12-unified-cli.md#历史分支入口) | `corsi checkpoint` 与 Lab 共用选择和导入 | CLI、RSI Lab |
| [S-37 权重与训练回执](../../specs/S-37-model-rsi.md#权重与训练回执) | 模型引用、权重摘要和训练派发 | Trainer、Target |
| [S-07 停止与恢复](../../specs/S-07-kernel-runtime.md#72-停止与恢复) | 同一运行的轮内恢复 | 内核 |
