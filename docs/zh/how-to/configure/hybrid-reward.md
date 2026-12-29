# 配置判卷先验自奖励与三模式混合评分

本指南说明如何在官方判卷仅返回 `0/1` 二值总分或缺少现成判卷脚本的任务中，使用判卷先验与纯内存探针（`corsi/adapters/benchmark/judge`）编译并冻结自监督检查清单，并通过顶层 `reward:` 预设或显式绑定算子运行 `official`、`self`、`hybrid` 三模式同条件 RSI 演进。

## 适用场景与前置条件

- **适用**：多步表格核算、数据库/JSON 状态变更、多轮策略约束办理、长对话偏好检索等原生评分呈 `0/1` 二值阶梯或缺少现成测试脚本的工作区演进任务（`target.kind: workspace`）。
- **不适用**：原生连续分数或细粒度单测输出已直接提供明确错因的任务，可直接使用原 Benchmark。
- **前置条件**：
  1. Target 将公开执行证据归档到 `result_artifacts`（若内嵌校验器的 Target 在 `target.adapter.config` 中显式声明了 `run_official_eval: bool`，`self` 模式会同步将其设为 `false`；标准 Target 直接在 Benchmark 层切换为 `ConfiguredBenchmark` 跳过官方判卷）；
  2. 若检查清单包含 `llm` 语义核验项，准备好裁判模型环境变量（支持将 `temperature` 设为 `null` 以完全省略请求体中的温度字段，以及可选 `max_tokens` 正整数上限，默认 `4096`）。

## 操作步骤

### 1. 基于判卷先验与纯内存探针冻结检查清单

`corsi/adapters/benchmark/judge` 从 28+ 个主流开源 Agent 基准的官方判卷器中提炼出 10 类跨基准通用的轻量过程状态判卷先验卡（`paradigm_cards.py`，不含待测目标基准私有题库或判卷细节；每张卡统一封装「触发特征、公开状态桥接准则、防误杀红线、防骗分不变量、分层门控与推荐探针」五元组，分别覆盖电子表格公式守恒 `spreadsheet_accounting`、办公文档/PDF 增量 `office_docs_slides_pdf`、数据库多应用状态修改 `stateful_db_multi_app`、时序依赖设置 `sequential_milestone_settings`、多约束规划 `multi_constraint_planning`、CLI 数据流水线 `cli_skill_pipeline`、代码补丁零回归 `codebase_patch_evolution`、带引用调研报告 `research_report_synthesis`、双控交互策略 `interactive_policy_dual_control` 与长对话记忆检索 `conversational_memory_retrieval`），并配套零三方依赖的纯内存确定性探针（`probes.py`，通过 `probe_registry.py` 注册到 `judge/checks.py`）：

| 检查方法名 (`method`) | 证据格式与上限 | 核心用途 |
| --- | --- | --- |
| `xlsx_workbook_probe` | `raw_bytes`（`<= 20MB`） | 扫描工作簿动态公式数量、错误格（`#REF!` / `#DIV/0!` 等）与非空单元格 |
| `csv_schema_conservation` | `raw_bytes` 或 `text` | 列序无关的表头完整性、唯一主键、来源白名单与数值列求和守恒校验 |
| `sqlite_state_diff` | 前/后 `raw_bytes` | 纯内存 SQLite 前后表记录新增、删除与非自由文本字段精确比对 |
| `workspace_collateral_guard` | 前/后摘要 `json` | 校验允许修改白名单之外的受保护工作区文件 SHA-256 零误改 |
| `json_state_confirmation_guard` | 前/后状态 `json` + 事件 `json` | 核验可信用户授权边界内的记录级零误改（仅信任 `role="user"` 授权，排除助手自身工具参数自授权；空快照或缺声明集合判 `unknown`）及高危写工具调用前的逐次用户显式确认（单次确认仅消费一次高危写调用，工具执行回执不重复扣减；若状态已变更但缺失工具调用证据则判失败） |

批量编译并冻结 `judge.confirmed-manifest.v1` 清单时，仅依据公开任务要求（如任务题面或公开业务规则 `policy.md`，严禁读取单题私有用户剧本或标准答案）构建 `EvaluationPlan`：

1. 默认调用 `match_paradigm_cards` 与 `render_paradigm_guidance_for_compiler` 注入对应任务类型的防误判红线与必查不变量；若需在陌生领域或对照消融中关闭先验卡，可在 `planning.propose_self_supervised(..., use_paradigm_priors=False)` 与 `reward_batch.prepare_batch(..., use_paradigm_priors=False)` 中显式关闭（仍完整保留公开反馈权限脱敏与空状态无效检查剔除）；
2. 仅当某检查项引用的全部 `evidence` 均为 `public: true` 时才可开启 `feedback: true`，确保训练集 `public_feedback` 仅透出公开证据结论；
3. 通过 `reward_batch.prepare_batch` 与 `validation_cases.py`（正例/反例/等价变形及初始空状态试跑）剔除空跑即过或漏判反例的无效规则，再调用 `freeze_batch` 产出带摘要签名的确认清单。

### 2. 使用顶层 `reward:` 预设一键切换三组同条件对照

在 `target.kind: workspace` 配方顶层添加 `reward:` 块，`corsi.orchestration.reward.expand_reward` 会在组件校验前自动展开对应的 Benchmark、`hybrid_coplay_diagnose` 与 `hybrid_coplay_gate`：

```yaml
name: personamem-v2-hybrid
target:
  kind: workspace
  source: ./seed_workspace
  include: [RUNTIME_TOOLS.md, policy.md]
  adapter:
    module: corsi.adapters.target.personamem
    name: PersonaMemTarget
    config:
      model: gemini-3.8-flash
      base_url_env: OPENAI_API_BASE
      api_key_env: OPENAI_API_KEY
      temperature: null
scope:
  editable: [policy.md]
  readonly: [RUNTIME_TOOLS.md]
orchestrator:
  use: multi_candidate
  config:
    candidate_count: 2
  operators:
    select:
      use: greedy_best
    rollout:
      use: full_or_random_sampler
      config:
        sample_size: 8
    optimize:
      use: direct_llm_patch
      config:
        objective: Evolve policy.md from public tool specs and training diagnostics.
    filter:
      use: novelty_and_minibatch_guard
      config:
        sample_size: 4
        min_gain: 0.0
loop:
  max_attempts: 3
  run_seed: 42
evaluation:
  benchmark:
    module: corsi.adapters.benchmark.personamem.benchmark
    name: PersonaMemBenchmark
    config:
      dataset_path: ./personamem-scale-100.json
reward:
  mode: hybrid
  manifest: ./pm2_confirmed_manifest.json
  model:
    name: gpt-6.3-astra
    base_url_env: OPENAI_API_BASE
    api_key_env: OPENAI_API_KEY
    temperature: null
  mechanism_check_ids:
  - pm2_process_state_and_persona_grounding_v2_5
  lessons_log_path: ./false_kill_lessons.jsonl
  max_official_regressions: null
  include_coverage_gap: true
  quality_weight: 0.5
  max_quality_regression: 0.05
```

仅将 `reward.mode` 在 `official`、`self`、`hybrid` 之间切换，即可在其余超参完全一致的前提下运行三组对照：

| 模式 | `Target.run_official_eval` | 训练期 `hybrid_coplay_diagnose` 归因 | 验证集 `hybrid_coplay_gate` 准入策略 |
| --- | --- | --- | --- |
| `official` | `true` | 失败题公开轨迹摘录 + 官方 `0/1` 得分 | 仅比较验证集官方主指标均值 |
| `self` | `false`（全程零官方调用） | 公开轨迹摘录 + 自监督未通过项原因与工具自愈提示 | 在 `judgment_ready == 1` 前提下依次比较 `required_pass` 与 `quality_lower_bound` 均值 |
| `hybrid` | `true` | 官方 `1` 分题自动屏蔽过严正确性误杀并通过 `ctx.record("false-kill-lessons", ...)` 写入运行归档（`lessons_log_path` 仅作只读历史预加载，无诊断期直写外部文件副作用），而受保护 `mechanism_check_ids` 的过程改进提示在官方 `1` 分（防选择题侥幸猜对掩盖过程缺陷）与官方 `0` 分两侧均完整保留；`include_coverage_gap: true`（默认）时在官方 `0` 分且公开检查（含机制检查）全过时标记 `coverage_gap` 并保留轨迹摘录 | `admit_dataset` 准入（`corsi/kernel/evaluation/admission.py`）：全量 `graded` 门禁 → 可选单题官方回退上限与过程质量回退上限（`max_quality_regression`） → 默认官方主指标字典序优先（或配置 `quality_weight` 按 `(1-w)*官方均分 + w*过程质量分` 双轨联合投票以平滑小样本单次采样抖动） → 平局时依次按 `effective_hybrid_progress`、`mechanism_purity` 与双侧 `usage_complete is True` 下的 `observed_tokens` 破平 |

### 3. 区分数据集字典序准入与官方优先破平标量指标

`HybridBenchmark.grade` 同时输出两类互补指标，按所选编排器语义择一使用：

- **数据集字典序准入（`admit_dataset` / `hybrid_coplay_gate`）**：用于 `default`、`multi_candidate` 等基于 `GateOperator` 配对比较整个验证集报告的编排器。严格按字典序比较：官方平均分变化时无条件服从官方分（未配置 `quality_weight > 0` 时）；仅当主分数打平且父子两侧 `checks.judgment_ready == 1` 时，才用防误杀封顶的 `effective_hybrid_progress`（`1.0 if native_pass else hard_progress`）与 `mechanism_purity` 破平；仅当父子两侧均显式满足 `usage_complete is True` 时才启用 Token 效率破平（缺失、为 `None` 或为 `False` 时均禁用）。
- **官方优先破平标量指标（`official_plus_progress`）**：计算公式为 `1.0 if native_pass else 0.05 * hard_progress`。该指标是面向需要单一标量 `primary_metric` 进行终选排序的种群编排器（如 GEPA `PopulationOrchestrator`）设计的标量近似：当验证集规模 `N < 20` 时，失败题进度奖励总上限 `N * 0.05 < 1.0`，从而在标量均值上保证多对 1 道官方题严格优于任意失败题进度分之和（它并非跨任意规模数据集的严格字典序指标）。

## 验证成功

1. 运行 `corsi doctor --recipe <recipe.yaml> --components --format json` 与 `corsi prepare --recipe <recipe.yaml> --output <prep-dir>`，确认 `exit_code == 0` 且三组生成的初始 `root_id` 完全一致。
2. 演进结束后通过 `corsi report --output <run-dir> --format json` 检查：
   - `self` 组全程未生成官方判卷回执，`checks.judgment_ready` 为 `1.0`；
   - `hybrid` 组在父子官方验证均分打平时可通过 `stage: "stepping_stone_progress"` 记录细粒度进度破平晋升；
   - 冻结三组各自选出的 `selected_version` 快照，在封存 `test` 划分上统一使用原生官方 Benchmark 盲评对比最终得分。

## 相关参考

- [配置声明式裁判与混合评测](judge.md)
- [实验配置参考（`reward` 预设）](../../reference/experiment-config.md)
- [内置 Operator 目录](../../reference/operator-catalog.md)
- [正式支持清单](../../reference/supported-components.md)
