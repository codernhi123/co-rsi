# CO-RSI 算法接入：能力评估与内置集成速查

## 一、仓库能力四维评估表

接入前逐项核对目标算法需求与当前仓库能力；存在缺口时标明“补齐底座”还是“算法私有实现”。

| 评估维度 | 核对问题 | 仓库现有能力入口 |
| --- | --- | --- |
| **演进对象与 Scope** | 改 Prompt / Skill / Playbook / Harness 源码 / 产物代码 / 模型权重？读写边界能否用 Scope 表达？ | `src/corsi/substrate/storage/scope_guard.py`、`src/corsi/agents/registry.py` |
| **编排与调度原语** | 串行轮次、同父多候选、树/图搜索、按完成顺序推进、群体协同或跨层交替？ | `src/corsi/orchestration/runtime.py`、`search.py`、`library/common/orchestrators/` |
| **信息流与反馈隔离** | 需要逐题分数、轨迹、淘汰分支 `history_query` 还是阶段工具 `benchmark_tools`？是否严守隔离边界（模型诊断仅用 Train 公开反馈、绝不读 Test；`Select`/`Gate` 允许按需消费 Val 汇总标量分）？ | `src/corsi/contracts/interfaces.py`、`src/corsi/contracts/benchmark_tools.py`、`library/common/operators/_shared/evidence.py` |
| **执行、计量与恢复** | 使用单次模型调用、Agentic Worker、连续会话 Worker 还是外部 Trainer？状态与随机种子能否随轮次/决策流持久化并支持 `--resume`？ | `src/corsi/orchestration/native_worker.py`、`src/corsi/substrate/metering/` |

---

## 二、仓库内置集成点

仅做 Recipe 接入时，可在 YAML 中直接使用 `module` / `name` / `config`，无需修改下列框架注册点。正式内置进仓库时，按需同步：

| 集成点 | 文件路径 | 说明 |
| --- | --- | --- |
| Operator 短名注册 | `src/corsi/kernel/registry.py` | 在 `builtin_registry()` 登记阶段短名 |
| Orchestrator 短名注册 | `library/common/orchestrators/__init__.py` | 在 `BUILTINS` 登记编排器短名 |
| 算法默认配方 | `library/algorithms/<algo>/recipe.yaml` | 顶层保留 `scope_limit`、`orchestrator` 与 `loop`（`method_recipe()`、`src/corsi/orchestration/scope_limit.py` 与 `agent_lint` 严格校验；完整用户配置中禁止写顶层 `scope_limit`）；须声明 `scope_limit`（`editable` / `readonly` 取 `"any"` 或闭合类别子集），`loop` 使用 `max_attempts` 与 `run_seed`（不写 `orchestrator.config.seed` 或旧轮数别名），所绑定算子的 `config` 须能直接通过各自 `normalize_config()`（不缺必填参数，算子支持时同步写明 `optimization_object` 等目标信息） |
| Experiment 方法与组件约束 | `src/corsi/run/native_methods.py`、`src/corsi/run/evolution.py`、`src/corsi/run/evolution_policy.py` | 正式内置时，编排器声明 `RETIRES_ORCHESTRATOR_SEED = True` 并读取 `ctx.runtime.run_seed`；`evolution_policy.py` 统一消费 `recipe.yaml` 的 `scope_limit`（不再按算法硬编码类别）；在 `native_methods.py` 登记 `METHOD_FLOWS`、`NORMAL_ENDINGS` 与 `harness_adaptations()`，并在 `evolution.py` 的 `compile_policy()` 同步算子编译映射，补充对应契约 UT |
| 断点分支 / 热更新 / 视图 | `library/algorithms/<algo>/checkpoint.py`、`src/corsi/checkpoint/binding.py`、`src/corsi/checkpoint/branch.py`、`src/corsi/views/evolution_details.py` | 算法通过 `commit_round` 持久化含分数或成本的 `archive` 状态时，在 `library/algorithms/<algo>/checkpoint.py` 实现 `CHECKPOINT` 并在 `src/corsi/checkpoint/binding.py` 的 `_MODULES` 注册，声明评测 ID 及 `plan_import` 在评分条件变化后能否继承，同步补齐 `tests/unit_tests/checkpoint/test_algorithm_checkpoint.py` 与 `scripts/ut_selection.json`；需报告详情或热更新时同步适配 |
| 对照实验配方 | `examples/<case>/variants/`（如 `examples/searchqa_harness/variants/liteagent-sampled/`） | 遵循统一 Schema（必填 `target.kind: agent` 或 `workspace`，禁止 `schema_version` / `agent` / `evolution` / `benchmark` 等已移除顶层键，通过 `agent_lint` 零告警校验），并在算法 UT 中校验加载；如需纳入 RSI Lab 官方目录则同步登记 `config/official_cases.json` |
| 选测规则 | `scripts/ut_selection.json`、`scripts/st_selection.json` | 新增 `checkpoint.py`（登记至 `algorithm-checkpoint-modules`）、动态注册入口、独立 UT 组或新增算法 ST 文件时同步更新，并跑 `uv run --no-sync python scripts/select_ut.py --preview` 与 `scripts/check_pr_st.py --check-rules --light` 核对命中 |

---

## 三、高频内核契约与测试防呆清单

1. **编排器装配签名**：`prepare(config, *, operators, tasks, **requirements)` 须返回 `(normalized_config, identity_dict, True)` 三元组。
2. **尝试终态与 Validation 依赖**：`runtime.finish_attempt(attempt, "no_change", ..., parent=p)` 要求 `p` 已有 Validation 报告；`rejected_filter` / `rejected_gate` 必须同时提供 `parent` 与 `candidate`。对未做 Validation 的被拒绝候选执行延迟反思或辅助控制尝试时，应优先锚定在已验证父本快照（或省略非法的无 `candidate` 裁决），并在 ST 中覆盖该路径。
3. **Train 嵌套轨迹读取**：真实 `EvaluationReport["items"]` 将 `task_prompt`、`answer` 与 `trace` 嵌套在 `calls[].result.output` 下（而非顶层 `item["trace"]`）；直接复用 `library/common/operators/_shared/evidence.py`（`public_task_evidence`、`extract_train_item_evidence`、`format_train_report_evidence`），避免各算法重复手写或离线桩用扁平字段掩盖真实 Schema。
