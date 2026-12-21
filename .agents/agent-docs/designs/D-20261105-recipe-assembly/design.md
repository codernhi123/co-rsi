---
title: Recipe 解析与公共装配方案
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-recipe-assembly
modules:
- recipe-assembly
files:
- src/corsi/kernel/recipe.py
- src/corsi/kernel/assembly.py
- src/corsi/orchestration/recipe.py
- src/corsi/run/experiment.py
- src/corsi/run/experiment_composition.py
sources:
- id: D-20261105-1541-recipe-assembly
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 80031739b34313598018ebe7ebc6ea09c4070c49
- id: D-20261117-1528-corsi-experiment-composition
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 2eea56fdd9f2dbc169977442e3e907020d80292f
- id: D-20261119-1507-neutral-runtime-names
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: f0c9e17f460c3f4d9278108730bf790cd943cf3f
- id: D-20261110-0937-corsi-compose-entry
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: e538926e61323639885b19db2a89fc58f389e72c
- id: D-20261109-1945-corsi-flashrsi-baselines
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 9171f728735e279e1bb1ccb0ff159ea9d6a6868d
- id: F_20261124_1643_jiuwenswarm-research-recipes
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: d07a0abb364c17ac7522f5970763ca0fc1fd3f5e
- id: F_20261120_1138_research-recipe-layout
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: cbf17b55f6c1dc7931c9d7b6bfc22f10acb66bc2
- id: F_20261105_1611_recipe-assembly
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 2f21f1de39f974f57885ecb5281719b26375cd29
- id: F_20261125_1552_searchqa_initial_evaluation
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 20baddfedaf3121279328a6a78eff62349f579f3
- id: F_20261117_1647_corsi-experiment-composition
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 009457740842d2d3a8be31c0d873258546701dcf
- id: B_20261117_1648_searchqa-runtime-and-scale
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 56ee1c9e57fa7ae9fa3fa37764b1fe9821ffe89d
- id: B_20261120_1101_threadpool-runtime-order
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 3a13e242beee75ca549fe4bd03eade88eb2ff56a
---

# Recipe 解析与公共装配方案

Recipe 装配把用户配置编译成可执行、可恢复的运行输入。CLI 与 Compose 提供入口和环境，Experiment 解释研究条件，Recipe 固定执行需要的实现和资源。

[算子引用与冻结身份](../../specs/S-11-recipe-assembly.md#322-算子引用与冻结身份) · [恢复输入](../../specs/S-11-recipe-assembly.md#5-新建与恢复) · [CLI 契约](../../specs/S-12-unified-cli.md)

## 代码入口

从仓库根目录定位本模块实现：

```text
.
├── src/corsi/kernel/recipe.py
├── src/corsi/kernel/assembly.py
├── src/corsi/orchestration/recipe.py
├── src/corsi/run/experiment.py
└── src/corsi/run/experiment_composition.py
```

## CLI、Compose、Doctor 与使用 Skill

run --config 接收 Experiment，run --recipe 接收直接 Recipe；独立基线和迁移使用 evaluate。prepare 生成运行输入，report 从归档读取结果。Compose 管理镜像、环境变量、缓存及挂载，容器内调用同一 CLI。Doctor 检查本地依赖、凭据引用、镜像与输入，需外部副作用的探测遵循各自选项。预检在新运行持久化前尽早报告错误，正式准备仍有独立提交。运行者和适配器 Skill 分别提供操作入口与接入模板。 [CLI](../../../../src/corsi/run/command.py) · [Compose](../../../../docs/zh/how-to/setup/install.md) · [Doctor](../../specs/S-20-doctor.md) · [实验 Skill](../../../skills/corsi-experiment/SKILL.md) · [接入 Skill](../../../skills/corsi-adapter/SKILL.md) · [S-12](../../specs/S-12-unified-cli.md)

## 从方法和数据组合到冻结 Recipe

1. 新 Experiment 使用单文件 `schema_version: 3`，明确声明数据、Harness 和方法绑定。范围与策略在 `evolution` 单次声明（使用规范字段 `editable`/`readonly`，元素可为注册类别或相对路径/通配规则；`modules` 可选），由公共装配派生并校验下层算子所需的 `policy`、`declarations`、`modules` 与 `optimization_object`（若显式给出冲突值则拒绝，避免多处漂移）。算法允许的最大资源上限（`scope_limit`）唯一声明在 `library/algorithms/*/recipe.yaml`，公共装配和策略编译共同以该声明为唯一上限（`frozen=True` 恢复绕过）。基线、演进、迁移分别校验允许的动作。
2. 装配解析后端、算子与预算，结合资源声明、方法需求和用户选择计算 Scope（更细粒度的 `editable` 自动覆盖更宽的 `readonly`；`editable` 含 `prompt` 但未包含 `instruction_file` 时触发非阻断 WARN）。Benchmark 从注册名称及 variant 或自定义实现绑定，准备固定任务计划与评分材料；Harness 提供初始资源、Target/Worker 选项和资源身份。配置级非阻断告警通过统一 WARN 通道传出并写入 `reports/warnings.json`，不进入配置摘要或冻结运行身份。 [Harness](../D-20261125-harness-integration/design.md)
3. Experiment 保存 reports/experiment.yaml 与 reports/experiment.json，其中是平铺配置和来源。临时准备生成 input/recipe.yaml 与资源，记录 Recipe 摘要后发布 input/。Kernel 用 Recipe 固定实现、运行和档案身份。 [组合解析](../../../../src/corsi/run/experiment_composition.py) · [准备与执行](../../../../src/corsi/run/experiment_run.py) · [Recipe 解析](../../../../src/corsi/kernel/recipe.py) · [S-11](../../specs/S-11-recipe-assembly.md)

### 方法阶段绑定

编排入口声明需要哪些绑定，以及哪些实现由方法固定。用户在 `orchestrator.operators` 提供可配置阶段，公共装配先检查阶段再解析实际绑定，错误定位到具体配置路径。固定阶段随生效配方写入归档，这使 Lab 流程图和框架恢复能从同一份记录知道实际执行者。Lab 预览并选择配置，框架负责生成正式 Recipe。

以 AHE 为例，编排入口固定 `ahe_attribution_gate`。用户可以配置 Rollout、Diagnose、Optimize、Filter 及有效阶段的超时。用户在 `orchestrator.operators.gate` 填任何覆盖时，框架在准备阶段报错。`artifact_group` 仅声明 `optimize`、`filter`、`gate` 三个可配置阶段，未声明的阶段直接由装配拒绝。恢复读取冻结的固定绑定，比较当前方法声明和实现身份后才调度。方法间阶段对照与错误条件由 [S-11 §3.9](../../specs/S-11-recipe-assembly.md#39-显式绑定准备与冻结) 维护。归因如何进入下轮由 [编排设计](../D-20261116-orchestration/design.md) 维护。 [装配实现](../../../../src/corsi/orchestration/recipe.py)

## 规范名称、冻结配置与恢复

新资源 profile 使用 benchmark-initial 和 benchmark-evolution。历史兼容映射、旧术语别名、`runtime_schema_version == 0` 与旧配置版本兼容层均已移除，数据包名称、评分标识、用户文本与资源字节保留原值。内部文件和新入口依职责命名。

**继续原运行。** 恢复读取原运行冻结的平铺配置和已发布的输入，核对配置与 Recipe 摘要、准备身份及运行动作。输入尚未发布时，用冻结配置继续准备。直接 Recipe 入口按原准备记录继续。装配按兼容映射解析旧名称后，恢复仍须核对实现身份，按匹配的实现继续；不支持的记录格式明确拒绝。验收覆盖模板变更、输入发布前中断和冻结文件被改写。 [运行底座](../D-20261105-kernel-runtime/design.md) · [工作区](../D-20261109-run-views/design.md)

**创建冻结迁移运行。** 通过 `corsi evaluate --from-run <source> [--resources ...]` 或 `corsi prepare --from-run <source>` 从源运行选中快照只读提取已演进资源（或指定类别子集）并校验固定 Harness 文件未变化；迁移来源记录保存在 `reports/experiment.json["transfer"]`，不进入评估 `eval.yaml`。Runner 在新目录用目标数据独立评估，源运行保留原归档与正式事实。


## 行为契约与经验


- [Recipe、Experiment 配置与公共装配规约](../../specs/S-11-recipe-assembly.md)


## 初始化与运行条件身份

实现身份在初始化准备前固定并在准备后核对，避免初始化到首次运行之间的代码变化被忽略。历史 AlgoTune 线程池故障说明，无序枚举不能直接当成有序身份：当时通过稳定排序完整条目，保留库路径、版本、架构与线程数，区分枚举顺序与真实环境变化。这项经验不表示当前装配层统一排序所有列表，任务顺序等有语义顺序必须保留。旧身份和已提交事实不因规范化修复而改写。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261105-1541-recipe-assembly` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261117-1528-corsi-experiment-composition` | longyongliu | longyongliu@huawei.com |
| `D-20261119-1507-neutral-runtime-names` | longyongliu | longyongliu@huawei.com |
| `D-20261110-0937-corsi-compose-entry` | longyongliu | longyongliu@huawei.com |
| `D-20261109-1945-corsi-flashrsi-baselines` | longyongliu | longyongliu@huawei.com |
| `F_20261124_1643_jiuwenswarm-research-recipes` | longyongliu | longyongliu@huawei.com |
| `F_20261120_1138_research-recipe-layout` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261105_1611_recipe-assembly` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261125_1552_searchqa_initial_evaluation` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261117_1647_corsi-experiment-composition` | longyongliu | longyongliu@huawei.com |
| `B_20261117_1648_searchqa-runtime-and-scale` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261120_1101_threadpool-runtime-order` | longyongliu | longyongliu@huawei.com |
