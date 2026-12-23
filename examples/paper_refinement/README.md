# 论文修订示例

历史记录中的 case-0 指当前 `seed/` 中的同一份初始文稿和证据。

从 [初始文稿](seed/main.tex)、[冻结证据](seed/evidence)和 [Recipe](recipe.yaml) 开始。[运行命令](#44-运行)说明模型和编译环境的配置，运行后的评分与版本读取见同节。

## 1. 场景定义

| 项 | 内容 |
|---|---|
| 输入 | 一篇已有的 LaTeX 论文目录：`main.tex`、`sections/*.tex`、`refs.bib`，加上冻结证据 `evidence/`（数字、引用、结论白名单） |
| 输出 | 经过多轮自改进、逐轮由裁判确认“比上一版好”的论文版本谱系 |
| 可改 | `main.tex`、`sections/*.tex` |
| 只读 | `evidence/**`、`refs.bib` |
| 硬约束 | 不得引入证据之外的数字、引用或结论；必须能编译；结构不变 |
| 框架约束 | 跑在 Co-RSI v1_mvp 的六步循环上。核心框架只做加法扩展，不改已有接口和测试 |

本场景的任务是在证据冻结的前提下改进表达与论证，不是从零写论文，这一点与 AI Scientist 不同。

## 2. 从 AI Scientist 参考了什么

只借鉴了机制，代码全部自写。

| AI Scientist 机制（位置） | 原做法 | 本场景的用法 | 落在哪里 |
|---|---|---|---|
| 分章节写作提示 `per_section_tips`（`perform_writeup.py`） | 每个章节一段写作要点，写作时拼进 prompt | 改写成“修订要点”：abstract、intro、related、method、experiments、conclusion 各一条。强调数字与证据一致、不新增结果。按诊断定位到的章节注入 prompt | `mutator.py` `SECTION_GUIDES` |
| 常见错误清单 `error_list` | 一段自然语言清单，交给 LLM 自查 | 把可机器判定的条目改成确定性检查：未定义引用、引用不在 bib、图文件不存在、label 重复、环境未闭合、标题重复、证据外数字。LLM 自查改为程序硬检查 | `guardrail.py`、`evidence.py` |
| 编译修复循环 `generate_latex`（pdflatex + bibtex + `chktex`，最多 5 轮让 LLM 修） | 编译报错后回填给 LLM 修，直到编译成功 | 在固定 docker 镜像 `paper-tex:min` 中编译（断网，关 shell escape），结果按内容哈希缓存。编译失败直接拒绝候选，不在本轮修；错误进入下一轮诊断。`chktex` 只作软告警 | `latex.py`、`guardrail.py` |
| 章节自我反思 `refinement_prompt` / `second_refinement_prompt` | 写完后让模型批判并重写本章节 | 保留为开关 `self_critique`（让模型按验收清单自检），默认关闭，只做消融 | `mutator.py` |
| 评审基准 `review_iclr_bench`（ICLR 2022 论文与录用标签） | 评估 AI 审稿人与人类录用结论的一致性 | 只用作裁判器的校准数据（弱参照），不进公开 benchmark | `judge/calibration/` |
| 审稿器 `perform_review`（NeurIPS 审稿表、集成、反思） | 对单篇论文给绝对分和录用建议 | **未采用**。录用打分回答“这篇能不能中”，本场景需要回答“新版本是否比旧版本好”，所以自建了两层裁判（见第 5 节） | — |
| 文献检索（Semantic Scholar） | 写作中检索并补充引用 | **未采用**。证据冻结，不允许新增引用 | — |
| 从零写作流水线 `perform_writeup` | 由实验记录生成整篇论文 | **未采用**。本场景的输入是已有论文，只做局部修订 | — |

L1 评分口径（双量表、1–10 分、5 次采样、离散度规则、权重）来自 openJiuwen agent-core `paper_scoring`（Apache-2.0），不是 AI Scientist。prompt 原文照搬，以便与上游结果对照。

## 3. 总体架构

```mermaid
flowchart LR
  S[select<br/>选父版本] --> R[rollout<br/>Train 评测]
  R --> D[diagnose<br/>ArtifactDiagnoser]
  D --> M[optimize<br/>ArtifactPatch]
  M --> G0[filter<br/>TaskFunctionFilter<br/>L0 硬检查 + 编译]
  G0 --> EV[gate 评测<br/>L1 双量表评分<br/>parent / candidate 各一份]
  EV --> PW[成对评测<br/>L2 parent vs candidate<br/>双向盲评]
  PW --> GT[gate<br/>TaskFunctionGate]
  GT -->|晋升| S
  J[(裁判器模块 judge/)] -.-> R
  J -.-> EV
  J -.-> PW
```

每一轮（attempt）的流程如下：

1. **select / rollout**：取当前最优版本作为父版本。Train 集上每个章节是一个任务，裁判器给出章节级 L0 告警和 General 维度弱项，作为反馈。
2. **diagnose**：把反馈转成 2–4 条定位到章节文件、附带证据引用的修改建议，并附验收清单。
3. **optimize**：只看被定位的章节、摘要、引言和结论，生成局部 replace patch。
4. **filter**：执行 L0 确定性检查并编译。任何一项失败都直接拒绝，不调用裁判，零成本。
5. **gate 评测**：对父版本和候选版本分别做 L1 评分。父版本的评分命中缓存，不重复计费。
6. **成对评测**：L2 直接比较父版本和候选版本，双向盲评。
7. **gate 判定**：按第 6 节规则决定是否晋升，然后归档。

## 4. 配方与运行

### 4.1 任务代码与通用算子

案例保存初稿、公开证据和 [Recipe](recipe.yaml)。`PaperSnapshotTarget` 读取论文快照。`PaperJudgeBenchmark` 管理私有评分输入和量表，`PaperPairwiseEvaluator` 生成双向盲评结果。

| 阶段 | 通用算子 | 论文任务行为 |
| --- | --- | --- |
| Diagnose | `ArtifactDiagnoser` | 从公开 Train 结果提取章节告警和分数最低的两个 General 维度，附上证据白名单和章节映射。缺少验收清单时补齐。默认允许重试一次无效结构化输出。 |
| Optimize | `ArtifactPatch` | 为模型提供诊断定位的章节、摘要所在的主文件、引言和结论。仅允许替换可编辑的可见文件，整文件写入限于选定的现有章节。禁止删除文件，默认最多改动 400 行。 |
| Filter | `TaskFunctionFilter` | 检查只读文件、引用、数字、图片与标签、文档结构及 diff 比例。文本检查通过后执行 LaTeX 编译，记录失败原因或编译缓存键。 |
| Gate | `TaskFunctionGate` | 根据父稿和候选的正式 L1 评分及 L2 结果判断是否晋升。 |

论文输入和写作指引位于 [task.py](src/task.py)，确定性检查位于 [checks.py](src/checks.py)，准入规则位于 [gate.py](src/gate.py)。默认 Recipe 使用同一个受管模型客户端执行 Diagnose 和 Optimize。WorkSwarm 选择通用单体 Agent 方法时，Agent 从只读快照读取任务知识，任务 Filter 和 Gate 继续使用同一绑定。

### 4.2 成对评估

框架在候选通过 Filter 后取得父稿和候选的正式报告，再调用 `evaluation.pairwise`。L1 已拒绝时，`PaperPairwiseEvaluator` 默认跳过 L2。需要比较时，Benchmark 的私有归档保留双向报告，Gate 根据正式分数及比较结果判断是否晋升。 [论文评估与裁决规约](../../.agents/agent-docs/specs/S-23-paper-refinement.md#2-judge-报告与交接)

### 4.3 旧配置

旧配方中的显式 Paper 算子绑定可用于新建运行，加载时转换至表中的通用算子。用这些旧算子冻结的运行请使用原 Co-RSI 版本恢复。自定义配方的任务函数使用 `examples.paper_refinement.src.task`、`.src.checks` 和 `.src.gate`。冻结了旧函数路径的归档请使用生成该归档的代码版本恢复。

### 4.4 运行

可按下面的命令启动，也可使用 [网页与 WorkSwarm 的论文修订入口](../../docs/zh/how-to/setup/run-in-browser.md#运行论文修订)。保留本目录的初始文稿与冻结证据。Recipe 中 `target.source`、`evaluation.benchmark.config.paper` 和 Filter 的 `config.parameters.cache_dir` 都相对 Recipe 文件所在目录解析。复制到另一个目录时应更新相对路径。已安装 wheel 包含配方、初稿、证据和任务代码，可从 `importlib.resources.files("examples").joinpath("paper_refinement", "recipe.yaml")` 找到模板。建议将模板与初稿复制到可写目录，再填写模型端点和编译缓存路径。

在仓库根目录准备环境和本地 Recipe。

```sh
uv sync --locked
docker build -t paper-tex:min examples/paper_refinement/docker
cp examples/paper_refinement/recipe.yaml examples/paper_refinement/recipe.local.yaml
```

在本地 Recipe 填写 `worker.client.config.model`、`worker.client.config.api_base` 和 `worker.model_name`。模型环境文件设置 `CORSI_MODEL_API_KEY`、`CORSI_JUDGE_MODEL`、`CORSI_JUDGE_BASE_URL` 和 `CORSI_JUDGE_API_KEY`。将 `CORSI_MODEL_ENV_FILE` 指向该文件的绝对路径。正式模板允许三次尝试，启动验收可将 `loop.max_attempts` 调为 1。

```sh
uv run --locked --env-file "$CORSI_MODEL_ENV_FILE" corsi run \
  --recipe examples/paper_refinement/recipe.local.yaml \
  --output local_runs/paper-case-0 --audit-final
uv run --locked corsi report --output local_runs/paper-case-0 --format json
```

报告记录每轮候选、选中版本、最终 Test 和用量。编译检查、裁判评分和第 8 节的历史结果分别说明这些字段的来源。

## 5. 裁判器模块（judge/）

### 5.1 定位

- **独立模块**：只依赖 Python 标准库和 OpenAI 兼容的 `/chat/completions`，不 import Co-RSI。它可以单独测试，也可以单独跑校准脚本，以后能给其他论文类场景复用。
- **三个使用方**：
  - `PaperJudgeBenchmark`（L1 评分）；
  - `PaperPairwiseEvaluator`（L2 比较）；
  - `judge/calibration/`（离线校准）。
- **职责边界**：只负责“给文本打分或比较”。读快照、存归档、计预算由 Co-RSI 侧的适配器完成；是否晋升由 Gate 判定。

### 5.2 子模块

| 文件 | 职责 |
|---|---|
| `client.py` | OpenAI 兼容客户端：超时、429 退避、有界重试、截断识别、逐次 token 统计；输出 Co-RSI 的 `token_usage` 结构 |
| `rubric.py` + `prompts/` | L1 单版本双量表评分与聚合 |
| `pairwise.py` | L2 双向匿名成对比较，输出五类结果 |
| `blind.py` | 盲化：去掉快照 ID、文件路径、框架名、注释、作者与致谢、latexdiff 标记 |
| `cache.py` | 内容寻址缓存，只缓存成功调用 |
| `decision.py` | Gate 的纯函数规则 |
| `calibration/` | ICLR 清单构建、L1 和 L2 的校准脚本（输出 AUC、一致率、位置偏差，与长度基线并列） |

### 5.3 设计逻辑：为什么分两层

只用绝对分（L1）判断“改进”不可靠。同一篇论文 5 次采样的逐维极差约 0.9，小幅改进会被噪声淹没。在 ICLR 小样本试跑中，L1 区分录用与拒稿的 AUC 只有 0.60，低于“选更长的一篇”这一基线的 0.72。

成对比较（L2）直接回答“新版是否比旧版好”，对小改动更敏感，但成本和位置偏差需要控制。

因此两层分工如下：

| 层 | 回答的问题 | 做法 | 在 Gate 中的作用 |
|---|---|---|---|
| **L1 单版本评分** | 这一版整体处于什么水平？评分稳不稳？ | General 量表（soundness / clarity / contribution / overall）和 Experiment 量表（6 维）。每个量表采样 5 次，T=0.1，每维 1–10 整数分。维度分取均值，同时算 Range 和 MAD；Range≥3 或 MAD≥1.0 标记为离散。综合分 = 0.5×General + 0.5×Experiment | 必要条件：评分有效、不离散、综合分严格高于父版本 |
| **L2 成对比较** | 候选版本比父版本好吗？ | 父版本和候选版本随机分配到匿名槽位 X/Y，正反各评一次，T=0。7 个维度（正确性保持、证据一致、清晰、连贯、技术完整、简洁、学术风格）逐维给出 A/B/tie，再给总胜者。两次结论映射回 parent/candidate 后合并 | 充分条件：candidate_win 才晋升 |

L2 的五类结果：

| 结果 | 含义 | 编码 |
|---|---|---|
| candidate_win | 正反两次都判候选版本更好 | 1 |
| tie | 两次都判持平 | 0 |
| parent_win | 两次都判父版本更好 | -1 |
| position_conflict | 两次结论随位置变化，不取平均 | -2 |
| invalid | 输出不合规、截断或超时 | -3 |

### 5.4 可靠性设计

| 问题 | 设计 |
|---|---|
| 裁判看到版本信息产生偏向 | 盲化：去掉快照 ID、路径、框架名、注释和 diff 标记；L2 的槽位分配隐藏且由 seed 决定 |
| 位置偏差 | 正反两次换位；不一致时记为 `position_conflict`，按 abstain 处理，不平均 |
| 长度偏好 | prompt 明确不偏好长度；校准指标与长度基线并列输出 |
| 推理模型输出长、易截断 | `max_tokens` 设为 32000；`finish_reason=length` 记 invalid，但截断前消耗的 token 照常计费 |
| 输出格式不合规 | L2 必须整体是一个 JSON 对象，字段完全匹配，否则 invalid，不从自由文本里猜胜者。L1 把错误回填到 prompt 后重试，最多 3 次 |
| 限流 | 默认并发 2，429 时退避重试 |
| 重复计费 | 缓存键包含内容哈希、任务、方向、prompt/量表哈希、模型和解码参数，命中即不再调用。每轮复评父版本、断点续跑时都会命中 |
| 成本不透明 | 每次调用的 token 都上报为 `grading_usage`。provider 没返回的计数记 unknown，不用 0 冒充；已知部分照常累加 |

### 5.5 校准

- **ICLR 2022 数据**（来自 AI Scientist `review_iclr_bench`）只作弱参照：
  - 测 L1 的区分力，以及 L2 的同文对照偏差和跨文对照偏差；
  - 必须开启 ICLR 盲化。录用论文是署名的 camera-ready，拒稿是匿名投稿，不盲化会直接泄漏标签。
- **主校准集**：人工构造的同一论文版本对，覆盖明显改进、明显退化、等价改写、位置诱导、事实损坏五类。Gate 阈值以这个校准集为准，冻结后再调整。
- **主校准集首次结果**：
  - 规模：从 case-0 谱系的 4 个底稿构造出 26 对，其中 25 对有预期结论。
  - 裁判：DeepSeek-V4.1-Flash（与 Worker 相同），以及不同模型家族的 Qwen3.8-Max。

  | 指标 | DeepSeek | Qwen3.8-Max |
  |---|---|---|
  | 与预期一致率 | 96% | 92% |
  | 长度基线（更长者胜） | 36% | 36% |
  | 篡改数字识别 | 6/6 | 6/6 |
  | 位置冲突率 | 3.8% | 11.5% |

  - 位置冲突只出现在差别很小的版本对上：内容等价、只删限定语。冲突时 Gate 记为 abstain、不晋升，方向是保守的。
  - 局限：标签由构造方式决定，不是独立人工标注；所有版本对都来自同一篇论文。阈值暂不调整。

## 6. Gate 判定规则（按顺序）

1. 报告不完整，或评测不在 gate split 上：视为配置错误。
2. 父版本或候选版本的 L1 无效：`abstain:l1_invalid`。
3. 候选版本 L1 离散度超标：`reject:dispersion`。
4. 候选版本综合分没有严格高于父版本（`l1_min_delta=0`）：`reject:composite`。
5. 看 L2（候选版本 vs 父版本）：
   - candidate_win：**accept**；
   - tie：`reject:tie`（`accept_tie=true` 时接受）；
   - position_conflict 或 invalid：abstain；
   - parent_win：`reject:parent_win`。

第 2–4 步已经拒绝时，成对评测不调用裁判，直接把 L2 记为 `skipped`，省下 2 次调用。如果评测端认为 L1 已拒绝、Gate 却认为没有拒绝（例如两边的 `l1_min_delta` 配置不一致），Gate 记为 `abstain:l2_skipped`，保证没有经过 L2 的候选永远不会晋升。

设计取向是保守晋升：每次晋升都要同时满足“L1 稳定且提升”和“L2 直接胜出”。宁可错过一次改进，也不接受噪声带来的提升。

## 7. 实现与验证状态

修改评分协议或 Judge 后，可用 [Paper Benchmark 测试](../../tests/unit_tests/adapters/benchmark/paper/test_benchmark.py) 核对评分和重评用量，再用 [成对裁判缓存测试](../../tests/unit_tests/adapters/benchmark/paper/judge/test_judge_pairwise.py) 检查缓存命中和恢复。

| 项 | 状态 |
|---|---|
| 目标适配、证据索引、编译与 L0 Guardrail、case-0 | ✅ 完成 |
| 裁判器模块（L1、L2、盲化、缓存、计量、校准脚本） | ✅ 完成 |
| Benchmark L1 评分、grade 阶段计量 | ✅ 完成 |
| Diagnoser、Mutator、Gate、注册表、recipe 端到端 | ✅ 完成 |
| 成对评测端口与 runtime 挂点、PaperPairwiseEvaluator、Gate `decide_paired` | ✅ 完成（core 只做增量：可选 `evaluation.pairwise` 端口，未配置时行为与原来一致） |
| L1 已拒绝时跳过 L2、L2 人工版本对校准脚本 | ✅ 完成 |
| 诊断不读入二进制和样式文件 | ✅ 完成 |
| 场景测试 | Paper 模块测试与 Recipe 闭环的当前入口见[测试说明](../../tests/README.md)。原场景验收共 191 项，全部通过 |
| 全量回归 | 1960 passed / 97 skipped / 3 failed。2 个数值评测用例因环境缺 SciPy 失败，1 个在 `test_native_methods.py`（ace 用例）；3 个在上游基线上同样失败，本场景没有新增失败 |

## 8. 真实运行结果

前两次运行使用 case-0，DeepSeek-V4.1-Flash 同时担任 Worker 和裁判。运行目录和原始数据不随仓库提供，以下为汇总。

### 8.1 real-1（3 轮，成对评测端口实现之前）

耗时约 37 分钟，47 次调用，约 34.7 万 token。

| 轮次 | 结果 | 说明 |
|---|---|---|
| 初始版本 | 综合分 3.67 | General 4.22，Experiment 3.12 |
| 第 1 轮 | ✅ **晋升**，3.67 → **4.36**，L2 candidate_win | 结论中的 1.3x 改为 1.8x，与摘要一致；删除未定义引用和过度声称；精简 related；编译通过 |
| 第 2 轮 | ❌ reject:dispersion | 候选综合分 4.175，低于 4.36，且离散度超标 |
| 第 3 轮 | ⚠ diagnose 失败 | 模型输出 JSON 格式错误，之后加了重采样 |

第 1 轮的父版本就是初始版本，所以这一轮的 L2 等价于候选 vs 父版本；第 2 轮在 L1 规则上已被拒。两轮的判定与最终方案一致。

### 8.2 real-2（4 轮，最终方案：L2 与父版本比较）

耗时约 37.6 分钟，74 次调用，约 54.8 万 token（裁判占 78%）。

| 轮次 | L1 综合分（父 → 候选） | L2（候选 vs 父） | Gate |
|---|---|---|---|
| 初始版本 | 3.635 | — | — |
| 第 1 轮 | 3.635 → 4.295，soundness 离散 | candidate_win | ❌ reject:dispersion |
| 第 2 轮 | 3.635 → 4.26 | candidate_win | ✅ 晋升 |
| 第 3 轮 | 4.26 → 4.515 | **parent_win** | ❌ reject:parent_win |
| 第 4 轮 | 4.26 → **4.865** | candidate_win | ✅ 晋升 |

结论：

- 谱系连续晋升两次（3.635 → 4.26 → 4.865）。第 2 轮修掉了 case-0 预埋的四类缺陷。
- 第 3 轮 L1 上升且不离散，但 L2 正反两次都判父版本更好，理由是候选删掉了剪枝位置的动机和加速比较小的解释。
  - 但这个结论不稳：当时 7 个维度中有 4 个位置冲突。
  - 校准时复测同一对，DeepSeek 判候选胜，Qwen 判位置冲突。
  - 因此这一轮只说明两版差距很小，不能作为“与父版本比较拦下坏候选”的有力证据。
- 第 4 轮候选比父版本长 7%，增加的是适用范围说明，方向合理。校准显示裁判整体不按长度判，但这一轮本身仍不能完全排除长度偏好。
- 四次比较在总体结论上都没有位置冲突。诊断重采样没有被触发，修复效果仍只有单元测试支撑。

### 8.3 real-3 / real-3b（外部示例论文，各 4 轮）

输入是 AI Scientist 的示例论文 `data_augmentation_grokking`（素材不随仓库提供），没有预埋缺陷；对照原始实验数据整理出 11 条天然缺陷（Worker 不可见）。配置同 real-2。real-3b 只多了一处场景代码修复：诊断不再读入 PNG 和 sty/bst。

| 运行 | 结果 | 用量 |
|---|---|---|
| real-3 | 4 轮全部在 L1 被拒（2 次 composite、2 次 dispersion），L2 未执行；初始基线 4.365 | 64 次调用，约 412 万 token；每次诊断约 83 万输入 token，其中 97% 是 PNG |
| real-3b | 第 1 轮改写失败；第 3 轮 ✅ 晋升（4.175 → 4.265，L2 candidate_win，6/7 维度候选胜）；其余 2 轮 dispersion | 61 次调用，约 84 万 token；每次诊断约 2.3 万输入 token |

结论：

- 7 个候选都修掉了同一批 6 条数字和结论错误（无依据的 76%、把 793 步说成更慢、“所有策略都优于基线”等）；格式和结构类缺陷（未转义 `%`、重复图、章节重复）基本没修。
- L1 综合分对事实修正不敏感：claim_evidence_alignment 上升，但被 soundness、contribution 等维度的波动抵消。同一个初始版本的基线跨运行相差 0.19，real-3b 的晋升有运气成分。
- L2 一旦执行，判断清楚，理由直接点出了数字错误。
- 新的改写失败模式：同一句话在两个文件中各出现一次时，改写器把两处编辑都指向同一个文件。

## 9. 风险与下一步

| 风险 | 应对 |
|---|---|
| L1 区分力有限（AUC 0.60，低于长度基线 0.72） | L1 只作必要条件，晋升由 L2 决定；用人工版本对校准 |
| 裁判成本高：一份 L1 约 10 次调用、约 15 分钟；一次 L2 是 2 次调用 | 缓存；Train 集只跑单次 General 评分；用量计入预算 |
| Worker 和裁判是同一个模型，存在自评偏差 | 校准中 Qwen3.8-Max 的一致率（92%）与 DeepSeek 接近；正式运行仍需换用不同的裁判模型，sealed 集用独立模型复核 |
| 推理模型输出不稳定 | 重采样；`max_tokens` 设为 32000；截断判 invalid |
| L2 对差别很小的版本对不稳定（real-2 第 3 轮复测不可复现） | 位置冲突一律 abstain、不晋升；核对两次运行的 conditions_id 差异 |
| L1 综合分对事实修正不敏感，同一版本跨运行波动达 0.19（real-3） | 待定：父版本与候选同批重评，或事实修正明确时更多依赖 L2 |
| 图片不进诊断和裁判，正文对图的描述无法核对 | 目前只列文件名和大小；后续可考虑多模态读图 |

**下一步**：

1. 在更多论文上扩充校准集，然后冻结裁判模型和阈值。
2. 解决 L1 对事实修正不敏感、跨运行波动大的问题（见上表）。


## 查看论文修改

执行 `corsi report --output DIR --format json`。报告中的 `selected_version` 给出最终选中的论文快照，`root_id` 是初始稿。每次尝试的 `terminal.event.candidate.snapshot_id` 记录实际生成的候选，即使 Gate 拒绝它。WorkSwarm 中的 `DIR` 为 `local_runs/<实验名>/run`，页面同时展示选中版本和候选快照 ID。

归档在 `DIR/snapshots/<快照 ID>.json` 保存正文文件。用以下命令对比两份快照，列出实际变动的文件。把 `ROOT_ID` 和 `OTHER_ID` 替换为初始稿和候选或选中版本的 ID。

```sh
uv run --locked python - DIR ROOT_ID OTHER_ID <<'PY'
import sys
from pathlib import Path
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

directory, before, after = sys.argv[1:]
store = SnapshotStore(Path(directory), FileRules(lambda _: True, "paper review"), create=False)
left, right = store.load(before).files, store.load(after).files
for name in sorted(left.keys() | right.keys()):
    if left.get(name) != right.get(name):
        print(name)
PY
```


### 同文比较与纯模型探针

新建运行中，提供给裁判的两份正文完全相同时直接判平局，不调用模型；报告记录文本哈希和 `decision_basis=exact_text`。非同文比较继续采用原有量表和双向盲评。该规则仅说明正文相同，不能证明图片或附件相同。历史冻结条件不自动开启新规则。

需要测模型本身的同文偏差时，在 `python -m corsi.adapters.benchmark.paper.judge.calibration.run_pairwise` 的既有参数上添加 `--probe-model-on-identical`，使用独立输出目录；此模式仍发起真实模型调用。报告的 `exact_text_decisions` 与 `model_comparisons` 区分规则和模型结果。不要用含规则判断的总体一致率宣传模型精度。
