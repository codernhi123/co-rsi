# SWE-bench 双轨迹演进

SWE-bench Verified 固定版本及单 Skill TSI 的接入方式见 [Verified 说明](VERIFIED.md)。

本组配方用 SWE-bench 官方评分器评估 JiuwenSwarm 提交的补丁。自主组根据自己的 Train 轨迹演进。双轨迹组还会对同一批 Train 题生成并冻结 DSH 参考轨迹。双轨迹源码 AHE 使用 JiuwenSwarm Worker，编辑时可以读取与评测版本对应的 DSH 源码。Validation 用于准入，Test 用于最终审计。

## 快速开始

在 Lab 中试运行时，可以选择[冻结基线冒烟配方](jiuwenswarm-baseline-smoke.yaml)或[组件演进冒烟配方](jiuwenswarm-component-smoke.yaml)。两者都使用本地 ACP 生成补丁，并通过 Docker 调用官方评分器。运行记录的 `usage_source` 为 `acp` 或 `session`，分别表示 Agent 直接上报或从本次会话汇总的 Token。请将这类数据与可信网关的审计账单分开比较。已声明可信网关或网络隔离要求的研究配方不能直接在本地 ACP 下执行。

在 Linux 控制器上准备 Docker、SWE-bench 4.1.0、PyArrow 和[模型环境](../../.env.example)。JiuwenSwarm 使用 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 和 `MODEL_NAME`。演进配方另使用 `WORKER_MODEL_NAME`。双轨迹配方还使用 `ANTHROPIC_BASE_URL` 和 `ANTHROPIC_API_KEY`，其中 URL 应包含供应商的 Messages 路径前缀。

从仓库根目录运行。基线配方用 `evaluate`，演进配方用 `run --audit-final`，每份配方使用独立输出目录。

```sh
study=examples/swebench
uv run corsi doctor --experiment "$study/jiuwenswarm-baseline-smoke.yaml" --components
uv run corsi evaluate --config "$study/jiuwenswarm-baseline-smoke.yaml" \
  --output local_runs/swebench/baseline
uv run corsi run --config "$study/jiuwenswarm-trace-comparison-smoke.yaml" \
  --output local_runs/swebench/paired --audit-final
```

首次运行按配方准备固定版本的数据、基础提交和官方评分需要的固定提交依赖文件。使用本机 Docker 时，CO-RSI 自动准备镜像和 Broker，并以只读方式挂载所需产物。双轨迹运行也会为 DSH 子评估准备 Messages 网关。数据、工作区和评分依赖缓存齐全时，可以使用 `--offline`。官方评分所需的 Docker 镜像及软件包由评分环境准备。

## 选择配方

配方通过 `evaluation.benchmark.use: swebench` 选择官方评分。固定成员写在 `evaluation.benchmark.config.instances`，各切分的计数须与 `evaluation.benchmark.config.counts` 相符。

| 条件 | Smoke | 正式规模 |
| --- | --- | --- |
| 冻结基线 | [配方](jiuwenswarm-baseline-smoke.yaml) | [配方](jiuwenswarm-baseline.yaml) |
| 源码冻结基线 | — | [配方](jiuwenswarm-source-baseline.yaml) |
| DSH Test 冻结基线 | — | [配方](dsh-baseline.yaml) |
| 组件演进 | [配方](jiuwenswarm-component-smoke.yaml) | [配方](jiuwenswarm-component.yaml) |
| 双轨迹组件演进 | [配方](jiuwenswarm-trace-comparison-smoke.yaml) | [配方](jiuwenswarm-trace-comparison.yaml) |
| 源码 AHE 对照 | [配方](jiuwenswarm-ahe-control-smoke.yaml) | [配方](jiuwenswarm-ahe-control-formal.yaml) |
| 双轨迹源码 AHE | [配方](jiuwenswarm-dsh-ahe-smoke.yaml) | [配方](jiuwenswarm-dsh-ahe-formal.yaml) |

组件演进配方通过统一 ACP 协议驱动 `target` 与 `worker`（不再依赖旧版 `broker.artifact_stores` 与多 Harness 镜像）；如需进程级本机环境，可在 `target.environment` 指定 JiuwenSwarm 环境。源码 AHE 需要先用 `corsi agent setup --backend jiuwenswarm-source --directory PATH` 准备固定源码环境，并将该目录填到所选配方的 `target.runtime.source_environment`。自备清单中的每题都需提供已发布的 Git 工作区工件（`CORSI_GIT_WORKSPACE_ARTIFACTS`，旧部署的 `CORSI_SWEBENCH_WORKSPACE_ARTIFACTS` 仍可用于查找工件）。[实验配置](../../docs/zh/reference/experiment-config.md) · [JiuwenSwarm 源码环境](../../docs/zh/how-to/setup/install.md#jiuwenswarm-源码与-worker)

启用 DSH 源码参考时，控制端按 DSH 的固定发行提交获取上游 Git 源码。离线准备可设置 `CORSI_DSH_REFERENCE_CHECKOUT`，指向包含该提交的本地 Git 仓库绝对路径。显式指定 `--dataset-cache` 时可复用其中的 `dsh-reference-source` 缓存。参考覆盖 CLI、Python SDK、工具与会话等运行相关模块及许可文件，排除测试资料、构建产物和界面包。运行将参考归档保存在 `reports/dsh-source.json.gz`。编辑器通过 `optimize.config.reference_workspace_root` 声明的虚拟目录搜索和读取参考源码。

源码 AHE 在 `diagnose.config.evidence` 中配置补丁摘录、补丁预览和每侧轨迹预览的字符数。双轨迹配方的 `diagnose.config.source_hints` 声明 DSH Bash 的参考文件和 JiuwenSwarm 读覆盖的候选入口。`filter.config.prompt_source` 声明需要核对首条系统消息的源码文件及函数。源码路径相对于各自工作区。配方中的 YAML 锚点让诊断和编辑共用参考目录，让诊断和筛选共用提示词构建入口。

双轨迹源码 AHE 的 Smoke 和正式配方启用 `optimize.config.require_trace_evidence`。编辑器要求每个实际修改文件都引用已交付的 Train 事件，并填写冻结 Target 能验证的行为。阅读页的附加证据按同题对照父本与候选的观测值，包括首次成功写入、补丁是否非空、拒写次数和轮次上限。

源码 AHE 对照组和双轨迹组的 Smoke、正式配方均允许编辑 JiuwenSwarm 的 `prompts/system.md`、`skills/repository_repair/SKILL.md` 和声明的 Python 模块。DSH 参考源码供只读查阅。新建运行使用当前编辑范围，恢复已有运行沿用归档中冻结的配方。

复用已完成的双轨迹参考时，在 `trace_reference` 中以 `archive_env: CORSI_SWEBENCH_PAIRED_ARCHIVE` 代替 `target` 和 `system_prompt`，并将该环境变量设为包含 `run/` 和 `dsh-reference/run/` 的当前格式父归档绝对路径。使用新输出目录准备并启动实验。`trace_reference.max_frozen_events` 为每项 DSH 参考设置冻结的事件数上限，工具调用总数仍由完整轨迹计算。

固定 Target 和源码 Target 的双轨迹组件演进都使用归档中的 DSH Train 轨迹作为参考。每轮评估当前 JiuwenSwarm 父本，包括首轮。

## 逐轮验证的源码能力对照

从双轨迹组件配方保留初始指令、题目、轮数和 `default` 编排。将 Target 切换为 `jiuwenswarm-source` 与 `swebench_source`，配置源码环境和 `agent.components.code`。沿用 `TraceComparisonDiagnose` 与 `AgentGate`，为 Optimize 绑定 `AHEJiuwenSwarmMutator` 和支持 `ask` 的 JiuwenSwarm Worker。源码提示构建走 `JiuwenSourcePromptGuard`。`require_trace_evidence` 使用默认关闭状态，逐题轨迹引用由 `TraceComparisonDiagnose` 校验。

| 要开放的能力 | `evolution` | `trace_reference` |
| --- | --- | --- |
| 修改 JiuwenSwarm 源码 | `editable_components: [prompt, skill, code]`，`readonly_components: []` | DSH 轨迹 |
| 查阅 DSH 源码 | `editable_components: [prompt, skill]`，`readonly_components: [code]` | DSH 轨迹，加上 `source` |
| 修改 JiuwenSwarm 源码并查阅 DSH 源码 | `editable_components: [prompt, skill, code]`，`readonly_components: []` | DSH 轨迹，加上 `source` |

启用 `source` 时配置 `orchestrator.operators.optimize.config.reference_workspace_root`。三组共用 `agent.components` 时，可省略 `evolution.modules`，以组件声明作为路径范围。使用 `run --audit-final` 评测各组选中版本，记录逐题新增和回退。通过候选 diff 核对是否实际改动 Python，通过 Optimize 的 `ahe-dsh-source` 工件核对实际读取的 DSH 文件。

## 比较正式 Test 结果

两个组件演进组各安排 3 轮，每轮使用全部 24 道 Train 题。两个源码 AHE 组各最多执行 4 步。双轨迹源码组和自主源码组分别使用 JiuwenSwarm 和 LiteAgent Worker，也使用各自的诊断证据。两组分差衡量整套方法。单独测量 DSH 证据的贡献需要固定 Worker、模型、选题和诊断设置，再改变 DSH 证据输入。

源码 AHE 正常结束后，在 12 道 Validation 题上比较初始快照和各个完成 Train 评估的保留快照。同分优先初始快照。每组最多增加 5 次 Validation 评估，即 60 个实例评估。双轨迹源码正式配方在选中初始快照时结束运行，并在报告中标记跳过 Test。若选中改进候选，则继续评估该候选。

组件演进组与冻结基线比较，源码 AHE 组与源码冻结基线比较。源码组使用同一份已准备的源码环境和相同的 `source_layout: harness-subtrees`。在准备对照批次时固定实际 Target 镜像内容和模型版本，并核对归档记录。同一个镜像标签可以解析到不同镜像，网关记录的模型名也可能是供应商别名。

```sh
study=examples/swebench
uv run corsi evaluate --config "$study/jiuwenswarm-source-baseline.yaml" \
  --output local_runs/swebench/source-baseline
uv run corsi run --config "$study/jiuwenswarm-ahe-control-formal.yaml" \
  --output local_runs/swebench/ahe-control --audit-final
uv run corsi run --config "$study/jiuwenswarm-dsh-ahe-formal.yaml" \
  --output local_runs/swebench/dsh-ahe --audit-final
```

正式配方使用相同的 24 道 Test 题、官方评分、单次重复、评估超时和最多 3 次评估恢复重试。基线取 `frozen-test`，演进取最终选中候选的 `test-audit`。比较时要求 24 道题均有官方 `resolved` 结果，记录解题数 / 24 和相对对应基线新增、退步的题数。另行报告缺失结果的题数，待补齐后计算正式成绩。Validation 的单题变化为 8.33 个百分点，组件 Gate 要求保留父本已解的题。Test 的单题变化为 4.17 个百分点，单次运行的分差应按逐题新增和退步解读。

DSH 基线单独评估这 24 道 Test 题，用于和演进后的 JiuwenSwarm 比较最终得分。它使用与双轨迹 Train 参考相同的 DSH Target 配置和提示词，运行时沿用生成 Train 参考时的模型和 Messages 供应商。

```sh
uv run corsi evaluate --config examples/swebench/dsh-baseline.yaml \
  --output local_runs/swebench/dsh-baseline
```

## 查看结果与恢复

使用 `corsi report --output DIR` 查看 Test 完整性、分数和用量。双轨迹组的参考结果位于 `dsh-reference/`。比较同规模的基线、自主组和双轨迹组时，使用同一演进方法下的三个目录。

使用 `corsi report --refresh --output DIR` 更新源码 AHE 的阅读页。已提交的 Train 归因、轨迹对照和 Validation 排名会在阅读页中显示，也可以在 `reports/evolution.json` 的 `evidence` 字段读取。

```sh
uv run python -m corsi.adapters.benchmark.swebench.reports.comparison \
  --baseline local_runs/swebench/baseline --autonomous local_runs/swebench/autonomous \
  --paired local_runs/swebench/paired --output local_runs/swebench/comparison.json
```

比较报告核对任务和评分条件，并列出归档里实际观察到的 Target 镜像、模型名及本机 Broker 镜像。报告保留逐题分差，并标明模型名或镜像不匹配、证据缺失、Validation 不完整和同快照重评。报告的已知调用和 Token 包含主归档中的 Worker、Target 及计量到的重试。报告以已提交 Recipe 核对 DSH 参考子归档的身份和逐题证据，再将其用量计入双轨迹组。只有外部历史引用时，报告保留冻结身份，DSH 用量和双轨迹组总量为空。另起目录的失败尝试需按 run ID 汇入整个批次的用量，共用的参考归档按同一个 run ID 计一次。成本缺失时金额为空。Gate 的 Token 阈值用于当轮 Validation，报告另用相同阈值描述 Test 评分 Token 比例。

`python -m corsi.adapters.benchmark.swebench.reports.evolution_summary --help` 列出演进汇总输入，`python -m corsi.adapters.benchmark.swebench.reports.pilot --help` 列出先导运行报告输入。

中断后使用原输出目录运行 `corsi run --resume` 或 `corsi evaluate --resume`。恢复使用归档中的配方与运行身份。
