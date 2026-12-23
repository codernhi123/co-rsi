# CO-RSI 算法接入：能力评估与内置集成速查

## 一、仓库能力四维评估表

接入前逐项核对目标算法需求与当前仓库能力；存在缺口时标明“补齐底座”还是“算法私有实现”。

| 评估维度 | 核对问题 | 仓库现有能力入口 |
| --- | --- | --- |
| **演进对象与 Scope** | 改 Prompt / Skill / Playbook / Harness 源码 / 产物代码 / 模型权重？读写边界能否用 Scope 表达？ | `corsi/substrate/storage/scope_guard.py`、`corsi/harness/registry.py` |
| **编排与调度原语** | 串行轮次、同父多候选、树/图搜索、按完成顺序推进、群体协同或跨层交替？ | `corsi/orchestration/runtime.py`、`search.py`、`corsi/orchestration/orchestrator/` |
| **信息流与反馈隔离** | 需要逐题分数、轨迹、淘汰分支 `history_query` 还是阶段工具 `benchmark_tools`？是否严守隔离边界（模型诊断仅用 Train 公开反馈、绝不读 Test；`Select`/`Gate` 允许按需消费 Val 汇总标量分）？ | `corsi/contracts/interfaces.py`、`corsi/contracts/benchmark_tools.py`、`corsi/orchestration/operator/shared/evidence.py` |
| **执行、计量与恢复** | 使用单次模型调用、Agentic Worker、连续会话 Worker 还是外部 Trainer？状态与随机种子能否随轮次/决策流持久化并支持 `--resume`？ | `corsi/orchestration/native_worker.py`、`corsi/substrate/metering/` |

---

## 二、仓库内置集成点

仅做 Recipe 接入时，可在 YAML 中直接使用 `module` / `name` / `config`，无需修改下列框架注册点。正式内置进仓库时，按需同步：

| 集成点 | 文件路径 | 说明 |
| --- | --- | --- |
| Operator 短名注册 | `corsi/orchestration/registry.py`、`corsi/algorithm/<name>/manifest.py` | 通过算法 manifest 或 `builtin_registry()` 登记阶段短名 |
| Orchestrator 短名注册 | `corsi/orchestration/orchestrator/__init__.py` | 在 `BUILTINS` 登记编排器短名 |
| 算法默认配方 | `corsi/algorithm/<algo>/recipe.yaml` | 顶层保留 `scope_limit`、`orchestrator` 与 `loop`（`method_recipe()`、`corsi/orchestration/scope_limit.py` 与 `agent_lint` 严格校验；完整用户配置中禁止写顶层 `scope_limit`）；须声明 `scope_limit`（`editable` / `readonly` 取 `"any"` 或闭合类别子集），`loop` 使用 `max_attempts` 与 `run_seed`（不写 `orchestrator.config.seed` 或旧轮数别名），所绑定算子的 `config` 须能直接通过各自 `normalize_config()`（不缺必填参数，算子支持时同步写明 `optimization_object` 等目标信息） |
| Experiment 方法与组件约束 | `corsi/application/native_methods.py`、`evolution.py`、`recipe/policy.py` | 正式内置时，编排器声明 `RETIRES_ORCHESTRATOR_SEED = True` 并读取 `ctx.runtime.run_seed`；`recipe/policy.py` 统一消费 `recipe.yaml` 的 `scope_limit`（不再按算法硬编码类别）；在 `native_methods.py` 登记 `METHOD_FLOWS`、`NORMAL_ENDINGS` 与 `harness_adaptations()`，并在 `evolution.py` 的 `compile_policy()` 同步算子编译映射，补充对应契约 UT |
| 断点分支 / 热更新 / 视图 | `corsi/algorithm/<algo>/checkpoint.py`、`corsi/kernel/checkpoint/binding.py`、`corsi/kernel/checkpoint/branch.py`、`corsi/report/evolution_details.py` | 算法通过 `commit_round` 持久化含分数或成本的 `archive` 状态时，在该算法模块实现 `CHECKPOINT` 并在 `binding.py` 的 `_MODULES` 注册，声明评测 ID 及 `plan_import` 在评分条件变化后能否继承，同步补齐 `tests/unit_tests/checkpoint/test_algorithm_checkpoint.py` 与 `scripts/ut_selection.json`；需报告详情或热更新时同步适配 |
| 对照实验配方 | `examples/<case>/recipe.yaml` 或 `examples/<case>/variants/`（如 `examples/searchqa/recipe.yaml`） | 遵循统一 Schema（必填 `target.kind: agent` 或 `workspace`，禁止 `schema_version` / `agent` / `evolution` / `benchmark` 等已移除顶层键，通过 `agent_lint` 零告警校验），并在算法 UT 中校验加载；新增官方示例时须同步更新 `corsi/application/catalog/catalog.yaml` 及 `tests/unit_tests/examples/test_example_catalog_and_init.py` |
| 选测规则 | `scripts/ut_selection.json`、`scripts/st_selection.json` | 新增 `checkpoint.py`（登记至 `algorithm-checkpoint-modules`）、动态注册入口、独立 UT 组或新增算法 ST 文件时同步更新，并跑 `uv run --no-sync python scripts/select_ut.py --preview` 与 `scripts/select_st.py --check-rules --light` 核对命中 |

---

## 三、高频内核契约与测试防呆清单

1. **编排器装配与切分声明**：`prepare(config, *, operators, tasks, **requirements)` 须返回 `(normalized_config, identity_dict, True)` 三元组；支持纯 Train 模式（无 Validation 切分）的编排器须显式声明模块级 `required_training_splits = frozenset({"train"})`（见 `corsi/orchestration/assembly.py`，默认要求 `{"train", "val"}`）。
2. **尝试终态与评测证据**：`runtime.finish_attempt(attempt, "no_change", ..., parent=p)`（见 `corsi/orchestration/runtime.py`）要求 `p` 已有 Validation 报告或传入满足 formal Train 条件的 `parent_train_evaluation=`；`rejected_filter` / `rejected_gate` 必须同时提供 `parent` 与 `candidate`。控制面/反思尝试应锚定到已有合规评测的快照并保证每条 `attempt_started` 均有终态（零孤儿记录）。
3. **S-05 脱敏通道与 Train 嵌套轨迹**：所有送入模型的 Train 报告必须经过内核 `corsi/kernel/evaluation/evaluator.py` 中的 `operator_feedback` 脱敏（`DiagnoseOperator` 优先直接消费内核脱敏传入的 `rollout`，严禁读取 `stage == "grade"` 的 `error`/`failure_facts`/`feedback`/`reason` 或保留 `public_feedback["execution_artifacts"]`）。真实 `EvaluationReport["items"]` 将 `task_prompt`、`answer` 与 `trace` 嵌套在 `calls[].result.output` 下，直接复用 `corsi/orchestration/operator/shared/evidence.py`（已内置 `operator_feedback` 脱敏与重试取末次成功 `execute` 调用）。
4. **检查点 0-based 轮次与分支预算**：`runtime.commit_round(method, index, ...)` 的 `index` 为 **0-based**（见 `corsi/kernel/checkpoint/publish.py`，内核内部生成 `round:{index + 1}`，首轮应产出 `round-1.json`）；分支续跑的 `max_attempts` 须按本次运行增量（`iteration - start_iter`）判定，且末尾延迟状态（如反思教训）须在最后一轮 `commit_round` 之前落盘。

---

## 三、对齐审计清单

实现完成后、进入测试前逐项核对；凡不属于 3 类合法豁免的偏差须先补齐代码再继续：

- [ ] **参考来源与版本锁定**：若参考了官方或外部代码仓库，已在算法入口模块（`__init__.py` 或 `orchestrator.py`）顶部 docstring 与 `README.md` 双处记录仓库地址、具体版本（`commit SHA` / `tag` / `release`）及核心参考文件路径，并以此作为本次对齐审计与未对齐清单的基线。
- [ ] **洁净室实现与版权合规（SCA）**：Python 实现代码按 CO-RSI 风格独立编写（仅对齐算法语义与协议，不逐段照搬上游源码结构与文案，避免触发 openLiBing SCA `copyright` 冲突）；如确需原样复用上游受许可文本/资产，已保留原作者版权并随目录附带上游 `LICENSE`。
- [ ] **超参与开关**：原仓库每个算法超参均有对应配置，且在编排器/算子中被实际消费（无“只校验未使用”的假参数）。
- [ ] **提示词模板**：原仓库核心 Prompt 文件已逐一核对并保真移植（含输出格式、约束与元目标分支），未私自大幅压缩改写。
- [ ] **上下文与状态**：提供给模型的历史、轨迹、祖先补丁链及轮次状态与原实现一致。
- [ ] **控制流与语义**：采样公式、并发执行（非假并发串行）、过滤/准入阈值、停止条件与选版规则与原实现一致。
- [ ] **输出解析、编辑与容错重试**：输出解析方式、编辑动作及解析失败/空改动/报错时的重试或回退语义与原实现一致。
- [ ] **评估口径、聚合与同分裁决**：指标聚合、同分归属、重复评测与失败计分，以及 Train/Val 各自角色与原实现一致。
- [ ] **演进对象与阶段工具面**：演进对象类别、阶段工具依赖与单轮改动上限在 `Scope`、`Filter`、`Optimize` 中准确体现。
- [ ] **其他算法特有机制（通用兜底）**：已逐段复核原论文方法章节与官方入口代码，确认无遗漏上述 7 项之外的特有启发式、去重/缓存规则或边界处理。
- [ ] **豁免项规范登记**：仅保留 3 类合法豁免项，已在 `README.md` 用六列表格写明「未对齐内容、原论文/官方仓库行为、CO-RSI 现状、原因、对算法效果的影响、如果要对齐需要做的事情」（带类型前缀如 `**底座能力补齐**`、`**Benchmark 补齐**`、`**刻意不对齐（隔离契约）**`）；凡涉及 `**底座能力补齐**` 的项目，已同步登记到 `.agents/agent-docs/notes/N-20261212-algorithm-substrate-gaps.md`。
- [ ] **算法简介、前置约束与成本公式**：`README.md` 已写清算法原理、核心演进流程与适用场景，重点阐明 RSI 演进对象及其 `Scope` / `Target` / `Worker` 映射，明确数据切分、Worker 能力与 Scope 三类前置约束，给出 Target/Worker 调用量估算公式，并标明参考代码仓库的版本与核心文件（如有）。

---

## 四、两层验证检查清单

### 第 1 层：离线确定性契约测试（必须先通过）

- [ ] **配置校验**：非法超参、缺失必需字段、不兼容切分在装配期明确报错；实现并发校验时覆盖 `validate_loop(config, loop)` 对 `loop.scheduling`（`quotas.search.frontier` / `quotas.compute.slots`）配额不足与充足的用例。
- [ ] **协议还原**：父本选择、采样顺序、反思输入、编辑约束、过滤与准入分支与算法定义一致。
- [ ] **隔离与权限**：不读取 Test 反馈；越权写路径被 `CandidateWorkspace` / Scope 拦截。
- [ ] **中断恢复**：轮中/阶段间中断后使用 `--resume` 继续，复用已提交调用与计量，不重复扣费。
- [ ] **注册、目录与底座关联回归**：正式内置时同步更新预期内置名单并通过 `tests/unit_tests/kernel/test_registry.py`；新增官方案例 YAML 时同步更新并通过 `tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py`；修改底座文件时同步通过对应底座 UT。
- [ ] **代码静态检查与 CodeCheck**：所有变更 `.py` 文件通过 `ruff check` 与 Stop hook CodeCheck 检查，并核对 `.agents/rules/python-codecheck.md` 中无法静态判定的约束（如 `G.TYP.07`）。

### 第 2 层：真实 Benchmark 对照验证

- [ ] **Benchmark 适配**：已确认仓库存在匹配 Benchmark；若缺失，已先按 `corsi-adapter` 完成 Benchmark 接入与验收。
- [ ] **前置环境与深度连通性探测**：已只读核对 `.venv`、模型凭据、Docker 镜像与 Broker 私有目录，并在用户授权后通过 `corsi doctor --experiment <yaml> --components --deep --image corsi-corsi:latest --probe-model --model-ref target.adapter.config`。
- [ ] **小规模端到端冒烟**：小规模切分（如 Train 4 / Val 2 / 1 轮）跑通 `prepare` → `run` → `report`，无设施故障，产出完整 `README.md` 与 `changes.md`，并已核对 Target 执行记录确认新演化候选资源被实际加载/调用。
- [ ] **公平对照与效果核查**：仅需 `Baseline` 与新算法做公平对照（无需额外跑其他已接入算法的横向对照），使用相同任务、切分、模型与预算，分别列账 Target 推理与 Worker 开发消耗；Test 分数提升且 `changes.md` 改动合理（若无提升，已按“协议还原度 → 候选生效核对 → 实验设定与饱和度”完成排查并记录结论）。
