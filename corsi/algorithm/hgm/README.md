# Huxley–Gödel Machine（HGM）

本目录实现 HGM 在 CO-RSI 中的受管树搜索。行为对照以上游源码提交 `013872d95da978483f5b540e531db063d23890da` 中的 `hgm.py`、`tree.py` 和 `hgm_utils.py` 为准；[论文](https://arxiv.org/abs/2510.21614)用于解释设计，不作为源码未执行行为的验收依据。

## 使用

将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，通过 `orchestrator.use: hgm` 启用。当前没有独立的 Experiment 策略或 RSI Lab 模板。

- Target 必须能执行候选快照，Scope 至少要允许修改一个文件，并配置受管 Worker。
- Benchmark 必须提供非空 Train 切分，主指标方向为 `maximize`，有效逐题分数只能为 0 或 1；`evaluation.repetitions` 设为 `1`。SearchQA 可使用 `correct`。Validation 不参与搜索或选版；若启用 `--audit-final`，需提供 Test 切分。
- 配方默认绑定 `raw_passthrough` → `direct_llm_patch` → `resource_guard`。按目标任务设置 `direct_llm_patch` 的 `objective`，按候选应保留的资源设置 `resource_guard` 的 `required_entries`。

用 `corsi run --recipe` 启动，用 `corsi report --format json` 读取归档。正常结束时，`reason` 为 `hgm_evaluation_budget`（用完评测额度）或 `hgm_frontier_exhausted`（无可继续派发的工作），`selected_version` 为选中的候选或根版本。候选胜出时，`selected_search` 指向一条属于该候选的 Train 评测证据，并非该候选的汇总分。可直接运行下文的 [SearchQA 冒烟](#searchqa-冒烟验证) 查看完整示例。

搜索结束时若没有任何有效 Train 评分，运行以 `hgm_no_valid_train_scores` 结束，CLI 返回非零且不启动最终 Test 审计。有效的零分仍参与选版。

## 核心机制

1. **扩展父本采样**：至少获得一次有效正分的节点才可扩展。用该节点和其后代的 Train 证据构造 Beta 后验，再做 Thompson 采样。`n_pseudo_descendant_evals` 只限制被采样节点自身的证据权重，后代仍按原始观测贡献证据。通过 Filter 的候选在入树时按快照 ID 去重，重复尝试记为 `rejected_filter`，不派发 Train 评测。
2. **单题评测采样**：仅用节点自身的 Train 证据做 Thompson 采样，每次派发该节点尚未预留的一题。有效零分计入后验；未取得有效评分的请求消耗提交额度，但不按零分计入后验。
3. **渐进扩宽与异步调度**：当「非根节点数 + 在途扩展数」不超过「已提交评测数的 `alpha` 次幂」且预算允许时，可以继续扩展。扩展与评测共用在途请求上限，并为新节点预留初评额度。框架以稳定的调用键记录搜索状态和已提交工作。
4. **反馈和选版**：Diagnose、Optimize、Filter 使用父本的 Train 反馈；不使用 Validation 或 Test 反馈。最终按自身 Train Beta 后验均值排序，同分优先有效观察数更多的节点，再优先根节点或编号较早的候选。Test 只在选版后独立审计。

## 与原论文 / 源码仓库的未完全对齐项

| 未对齐内容 | CO-RSI 首版及原因 | 若需进一步对齐 |
| --- | --- | --- |
| 父 Agent 自己诊断并修改自身，使用任务类型与历史日志构造诊断上下文 | 固定受管 Worker 从父快照修改 Scope 内文件；配方以最近一次有效的父本 Train 报告驱动诊断，不移植上游提示词或 Docker 执行逻辑 | 支持从父快照实例化 Worker，并独立隔离与归因计量；由 Benchmark 提供允许公开的 Train 诊断信息，不引入私有评分材料 |
| 缓存根评测、预热扩展，根评测不计入主循环预算 | 根节点通过受管搜索逐题评测，并计入统一预算；候选扩展和评测以完成事件推进，不设独立预热批次 | 若需对照上游预算，需单独实现根证据准备、额度分账与扩展预热 |
| 可选降温；使用 SWE-bench Verified 或 Polyglot | 首版使用上游配置默认的无降温路径；SearchQA 只验证接入，不复刻上游数据切分或实验条件 | 分别实现降温配置和匹配上游条件的 Benchmark 对照 |
| 源码主循环未发布论文所述的后验分位数终选 | CO-RSI 为归档和审计按 Train 后验均值选版；这是本地规则 | 对照源码时单独报告 CO-RSI 选版规则，不把它当作上游行为 |

## 关键配置项

下表为 [配方片段](recipe.yaml) 的值。未注明路径的参数位于 `orchestrator.config`。

| 参数 | 配方值 | 说明 |
| --- | --- | --- |
| `alpha` | `0.6` | 渐进扩宽指数，取值 `(0, 1]` |
| `max_task_evals` | `40` | 单题 Train 提交上限，含根节点和未获有效评分的请求，不含最终 Test |
| `max_pending` | `2` | 扩展和评测共用的在途请求上限，不替代运行时并发配额 |
| `n_pseudo_descendant_evals` | `10000` | 扩展采样时，被采样节点自身的证据权重上限 |
| `eval_random_level` | `1.0` | 根节点首题固定用种子随机抽取；后续按此概率随机选未预留题，`0` 表示按任务顺序取题 |
| `loop.max_attempts` | `10` | 最大扩展尝试数；达到上限后仍可继续评测已有节点 |
| `loop.run_seed` | `42` | 搜索采样的随机种子 |

## SearchQA 冒烟验证

在已准备好项目 Python 环境的仓库根目录运行。`.cache` 父目录需存在，`.cache/hgm-smoke` 需尚不存在。冒烟使用本地 SearchQA 数据、真实文本评分器及确定性的 Target、Worker 替身，不调用外部模型。

```powershell
uv run --no-sync python -m tests.fixtures.hgm_searchqa_smoke .cache/hgm-smoke
```

```powershell
uv run --no-sync corsi run --recipe .cache/hgm-smoke/recipe.yaml --output .cache/hgm-smoke/run --offline --audit-final
```

```powershell
uv run --no-sync corsi report --output .cache/hgm-smoke/run --format json
```

预期看到一次候选扩展和四次单题 Train 评测（根版本 `0, 1`，候选 `1, 1`）。运行以 `hgm_evaluation_budget` 正常结束，选中候选后单独完成两道 Test 题的审计。另已验证只允许一次评测时回退到根版本，以及 `--resume` 重开已完成运行时复用结果；未验证运行中途的恢复。冒烟只验证快照修改、评分和选版链路，不代表算法效果。
