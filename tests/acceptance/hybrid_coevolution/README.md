# LiteAgent 与 JEV 联合演进消融

研究比较只演进 Harness、只演进 JEV 模型和联合演进时的 Test 成绩及执行成本。先用 [便携联合演进案例](../../../examples/jev_model_rsi/README.md#liteagent-与-jev-联合演进) 检查阶段如何交接，再用本研究的配方控制初始资源、数据和搜索条件。 [案例配方](../../../examples/jev_model_rsi/harness_model_hybrid.yaml)

## 研究条件

每组使用同一 Benchmark 的 Train、Val、Test 计划。Train 产生诊断反馈，Val 决定候选是否晋升，Test 用于统计选中版本的成绩。准备脚本按组分配独立的训练权重存储。

| 实验组 | 演进对象与编排 |
| --- | --- |
| G0 | 评估初始 Harness 和 4B JEV，搜索次数为 0。 |
| G1 | 演进 Harness 和 JEV Rail 设置，固定 JEV 权重。 |
| G2 | 固定 Harness，使用轨迹生成 JEV 训练记录并演进权重和训练配方。 |
| G3 | 用 `composite` 的 `sequence` 交替演进 Harness 和模型。 |
| G4 | 用 `composite` 的 `dag` 根据停滞轮数、JEV 校准误差和工具意图错配率切换阶段。 |

`G0_NO_JEV` 提供不启用 JEV Rail 的基线，`G3_SMOKE` 保留 H→M→H 三次尝试，`G4_ROUTER` 使用故障归因和切换阈值选择阶段。当前脚本可显式选择 SearchQA、本地语料 HotpotQA 或 BFCL-v3 Multi-Turn。默认题量为 Train 32、Val 16、Test 32，`p2` 默认将 Val 调为 32。每批配对需保留实际配方、题目成员与顺序、初始权重、答题模型和训练预算。 [配方生成](prepare_hybrid_workspace.py)

## 准备和运行

在仓库根目录运行以下命令。替身数据准备只验证资源布局和配方装配，命令会为每个成功加载的条件输出 `[VALIDATED]`。

```sh
uv run python -m tests.acceptance.hybrid_coevolution.prepare_hybrid_workspace \
  --work-dir ./local_runs/hybrid-validate --benchmark bfcl_v3_multi_turn \
  --strategy p2 --mock-datasets-for-validation --offline --validate-recipes
```

正式运行需要基础权重、JEV 训练池、目标 Benchmark 材料、兼容的 GPU 推理及训练环境，以及 Target 和 Worker 可访问的 OpenAI 兼容模型服务。将 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME` 和 `WORKER_MODEL_NAME` 配置在 `CORSI_MODEL_ENV_FILE` 指向的本地文件中。激活装好上述依赖和 CO-RSI 的 Python 环境，再从仓库根执行命令。下面以本地语料 HotpotQA 为例。 [题池准备](../../../examples/jev_model_rsi/README.md#4b-jev-模型演进)

```sh
python -m tests.acceptance.hybrid_coevolution.prepare_hybrid_workspace \
  --work-dir ./local_runs/hybrid-study --benchmark local_corpus_hotpotqa \
  --base-model "$JEV_BASE_MODEL" --pool-path "$JEV_TRAIN_POOL" \
  --cache-root "$CORSI_DATASET_CACHE" --validate-recipes
python -m tests.acceptance.hybrid_coevolution.run_ablation \
  --work-dir ./local_runs/hybrid-study --groups G0 G1 G2 G3 G4
```

`ablation_manifest.json` 记录各组 Recipe、数据清单和权重存储。对照 `ablation_summary.json`、`ablation_summary.md` 和各组归档中的 Test 完成状态。扩展 Test 时可通过 [冻结快照重评脚本](eval_snapshots_on_test.py) 评估同一批快照，并保留扩展题目清单。

## 历史实测

归档的 P0 本地语料 HotpotQA 批次使用旧 MiniAgent Harness，同一 Test 包含 32 题。表中 EM 为正确题数，GPU 小时指训练消耗。 [历史汇总与原始表](https://gitcode.com/Agent_RSI/CO-RSI/blob/9286314358a0e5c60f788bbc72f62052c6d6e9a1/experiments/RESULTS_SUMMARY.md)

| P0 实验组 | EM / 32 | F1 | 平均 Token | 训练 GPU 小时 |
| --- | ---: | ---: | ---: | ---: |
| G0_NO_JEV | 12 | 0.5501 | 31,388.3 | 0 |
| G0 | 12 | 0.4951 | 35,721.1 | 0 |
| G1 | 21 | 0.7691 | 35,700.2 | 0 |
| G2 | 14 | 0.5903 | 23,585.6 | 0.3991 |
| G3 | 21 | 0.7831 | 40,485.2 | 0.2662 |
| G4 | 21 | 0.7821 | 28,758.0 | 0.1421 |

同一历史汇总还记录了 Local-Corpus HotpotQA 的 Test=100 快照重评，以及 BFCL-v3 Multi-Turn 的 Test=32 和 Test=100 批次。这些批次使用各自的策略预设、快照和题目成员。引用实测时按汇总中的批次与代码版本说明条件。当前 LiteAgent 迁移验证使用本地替身和便携 JEV，涵盖阶段交接、训练与 Test；真实模型及 GPU 消融效果以历史批次的归档为据。 [旧版研究脚本](https://gitcode.com/Agent_RSI/CO-RSI/tree/9286314358a0e5c60f788bbc72f62052c6d6e9a1/experiments/hybrid_coevolution)
