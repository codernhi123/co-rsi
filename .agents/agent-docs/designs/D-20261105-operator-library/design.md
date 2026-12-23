---
title: 算子策略库设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-operator-library
modules:
- operator-library
files:
- corsi/orchestration/registry.py
- corsi/orchestration/operator/optimize/agentic_mutator.py
- corsi/orchestration/operator/rollout/epoch_batch.py
- corsi/orchestration/operator/filter/resource_guard.py
- corsi/algorithm/opro/orchestrator.py
- corsi/algorithm/skillopt/operators/diagnose/skillopt_reflection.py
- corsi/algorithm/skillopt/operators/optimize/skillopt_update.py
- corsi/algorithm/skillopt/shared.py
- corsi/algorithm/skillopt/prompt_templates.py
sources:
- id: S_08_basic-operators
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 12f2cf4769dce1a3c3caf95ab9e09272a84fda3d
- id: D-20261123-1941-generic-artifact-operators
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 392c22a2868b10e5475b27b8240e9967bbf1f164
- id: D-20261105-1420-basic-operators
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: ca50413a6d12ca2269490ef97f357eab60e93293
- id: F_20261123_2004_generic-artifact-operators
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: de87c803f3c1f0c53ea9b8b5506e1e5de239de1d
- id: F_20261120_1608_method_operator_contracts
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: ee2f0fbba0e3e128deaaa5d20cc274e8cbf564fb
- id: F_20261105_1957_operator-strategies
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 0bd6873e1bbe3c63fc75ae52f9ce7a6f6acdca3b
- id: F_20261201_1645_resource-filter-consolidation
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: f94cdba01fb7d2f81151aa8057ece81bfecd04e0
- id: F_20261201_1454_library-opro-text
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 0ef63de3e6d3c6cb7f653050fe9fd2394d921078
- id: F_20261119_1136_operator-library-ownership
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 208fe6b359758dd4ae25d7563a897e45b466a8a8
- id: F_20261105_1718_operator-registry
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: c931a7813b2c5560f65e4edcce787b4e252b9c48
- id: F_20261111_1739_rrsi-platform
  author: yumotu
  author_email: 924602224@qq.com
  git_blob: a3d2be58658faa4ffcb60b051aa0f2130aab7a04
- id: B_20261124_1600_diagnosis-report-initialization
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: d7cb50af55841c98c917538ec6ee7d924db567b7
- id: B_20261123_1954_opro-train-evidence
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: b24307c878e0942cbe1b503cdd05348ff5325750
- id: B_20261116_1530_rrsi-experience-projection
  author: yumotu
  author_email: 924602224@qq.com
  git_blob: a0fa64f7cde5f0ccf69c8640588c236765546a3e
- id: B_20261112_1526_rrsi-rejection-and-positive-cost
  author: yumotu
  author_email: 924602224@qq.com
  git_blob: 8cc4e206f523ffe08dbbcfb0234feed317a3c235
- id: B_20261116_1007_rrsi-initialization-and-input-boundaries
  author: yumotu
  author_email: 924602224@qq.com
  git_blob: 54c409a47948fff3c1b2dca820209773fea6082d
---

# 算子策略库设计

算子库按阶段和算法维护策略。通用算子交付声明结果，框架独立检查候选、执行身份和访问权限。

## 职责与代码

通用与算法专属阶段策略、领域任务函数。跨模块接口沿所属 Spec 维护。

```text
./
├── corsi/orchestration/
│   └── registry.py  # 内置注册目录与算法 manifest 加载
└── library/
    ├── common/operators/
    │   ├── optimize/
    │   │   └── agentic_mutator.py  # 外部编辑模板
    │   ├── rollout/
    │   │   └── epoch_batch.py  # 轮内训练采样
    │   └── filter/
    │       └── resource_guard.py  # 资源合法性筛选
    └── algorithms/opro/
        └── orchestrator.py  # OPRO 编排
```

[registry.py](../../../../corsi/orchestration/registry.py) · [agentic_mutator.py](../../../../corsi/orchestration/operator/optimize/agentic_mutator.py) · [epoch_batch.py](../../../../corsi/orchestration/operator/rollout/epoch_batch.py) · [resource_guard.py](../../../../corsi/orchestration/operator/filter/resource_guard.py) · [orchestrator.py](../../../../corsi/algorithm/opro/orchestrator.py)

## 机制与交接

```mermaid
flowchart TD
公开反馈 --> Diagnose
Diagnose --> Optimize
Optimize --> 实际候选
实际候选 --> Filter
Filter --> 正式评估与Gate
```

通用策略位于 common，GEPA、ACE、AHE、OPRO、RRSI 等方法实现随 algorithms 维护，领域知识和任务函数随案例维护。Agentic 模板负责暂存、进程、交付协议与真实 Diff；领域任务不复制这套执行循环。Filter 提供策略判断，不能替代 Scope、正式评估或 Gate。

通用算子、AHE、SWE-bench 和 Model-Harness RSI 在所属阶段的 `prompt_templates.py` 维护固定提示词。预算、目标和组件范围等实验参数由配方配置。算子组装本次的评估证据、可编辑范围和轨迹位置。诊断算子依据 finding 类型和公开 Train 投影生成结构约束，通过显式后缀交给 Worker 入口。Worker 在原生包装结束后追加后缀，并记录实际投递的消息。提示中的字段与响应解析共用诊断声明的类型。

AHE 工作区的列表、搜索、读取和回执尺寸由[默认配置](../../../../corsi/substrate/defaults/ahe_workspace.yaml)管理。配方可通过 `workspace_limits` 覆盖工作区限制，通过 `workspace_diagnosis_chars` 设置交接证据的字符预算。工作区的操作名称、请求形状和每轮操作数是 Worker 交付协议的一部分。

SkillOpt 的反思与更新由 `corsi/algorithm/skillopt/operators/diagnose/skillopt_reflection.py` 与 `operators/optimize/skillopt_update.py` 维护，复用 Skill 文本补丁协议。原版完整提示词按 MIT 许可保存在 `prompt_templates.py`。快速阶段先分成功／失败再洗牌切组、分层合并并排序至当步预算内；元经验传入反思、合并和排序，生成下一份时提供旧元经验。epoch 步骤缓冲提供训练失败模式、拒绝补丁和 Validation 聚合分数，不提供 Validation 逐题事实。慢速阶段生成受保护指导及优化者元经验。独立编排传入方法配置；旧快速策略及专属算子已移除，共享文本补丁工具与 BoundedPatchOptimize 保留。[支持清单](../../../../docs/zh/reference/supported-components.md)

连续会话由具体绑定的 `config.session.enabled` 启用。Agentic Optimize 提供 `session_scope(ctx)` 并使用当前父本及诊断组织请求。
框架把 run、stage、绑定与修订身份交给 Worker。Worker 将这些身份和作用域映射到独立会话目录，在同一次受管调用中执行暂存、原生交接与回执核验。群体算子使用角色 ID 隔离历史，Select 仍独立选择父本。恢复先复用已提交的调用结果，未确认的会话由 Worker 按租约和回执判断。

## 行为契约与经验

- [压缩后空交付的识别](../../notes/N-20261126-compaction-empty-delivery.md)

- [六步算子策略规约](../../specs/S-08-basic-operators.md)
- [通用 Agentic Mutator 与专用算子分类](../../specs/S-19-agentic-mutator.md)
- [AHE 诊断摘要截断丢失失败轨迹与总诊断](../../notes/N-20261125-ahe-evidence-truncation.md)
- [原生组件诊断混用路径引用及JSON代码块导致尝试失败](../../notes/N-20261119-component-diagnosis-envelope.md)
- [共享只读任务文件导致Agent不可读与探针提前拒绝](../../notes/N-20261125-shared-context-probe-validation.md)


## 反馈与晋升的事实边界

RRSI 将筛选拒绝保存为公开回执，使下一轮能避开已拒思路；未测候选不生成收益或成本，任意 Gate/异常正文不直接进入提示词。相对成本比较要求有效正分母，不能以 epsilon 或 Worker Token 伪造测量。轮决议提交后才投影经验，避免同轮兄弟候选提前看到尚未提交的拒绝反馈；恢复只使用已提交轮次。具体字段与输入边界由 [S-01](../../specs/S-01-operator-contracts.md)、[S-07](../../specs/S-07-kernel-runtime.md) 和 [S-08](../../specs/S-08-basic-operators.md) 维护。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `S_08_basic-operators` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261123-1941-generic-artifact-operators` | guoyork | yongkang_guo@pku.edu.cn |
| `D-20261105-1420-basic-operators` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261123_2004_generic-artifact-operators` | guoyork | yongkang_guo@pku.edu.cn |
| `F_20261120_1608_method_operator_contracts` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261105_1957_operator-strategies` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261201_1645_resource-filter-consolidation` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261201_1454_library-opro-text` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261119_1136_operator-library-ownership` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261105_1718_operator-registry` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261111_1739_rrsi-platform` | yumotu | 924602224@qq.com |
| `B_20261124_1600_diagnosis-report-initialization` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261123_1954_opro-train-evidence` | longyongliu | longyongliu@huawei.com |
| `B_20261116_1530_rrsi-experience-projection` | yumotu | 924602224@qq.com |
| `B_20261112_1526_rrsi-rejection-and-positive-cost` | yumotu | 924602224@qq.com |
| `B_20261116_1007_rrsi-initialization-and-input-boundaries` | yumotu | 924602224@qq.com |


## 平台交付与过程经验

AgenticMutator 的 delivery_policy=platform 将会话结束与源码有效性分开。任务无关的 AttemptJournal 在探针、显式检查点及阶段边界记录内容寻址源码和关联事实；同源多探针去重源码，已保存的完整验证版本可在确认结束的超时后作为本轮唯一候选。无完整验证检查点时提交最后源码待正式评估。取消、结束不明和 Scope 违规仍拒绝；生成报告或共享笔记不是源码准入条件。strict 保留原协议，改变实现后新运行，不改写旧冻结身份。

平台摘要只引用原始事实、源码身份与适用条件，保留证据缺口；共享索引限制条数与字节，Agent 按需查看相关详情。检查点不自动成为演进节点或父本。其他 Benchmark 的具名工具可复用同一组件，经验不会跨隔离实验自动混合。
