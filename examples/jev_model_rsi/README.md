# JEV 模型演进

## 4B JEV 模型演进

[4B 配方](jev_4b_model_rsi.yaml) 使用三层去污染 JEV 题池训练 Qwen3.5-4B 决策模型，并在独立的 DataJevBench 和 HarnessJevBench 上比较基础模型与选中快照。

### 准备题池和运行盲评

需要可用的 Qwen3.5-4B 权重、CUDA GPU、PyTorch、Transformers、PEFT、Datasets，以及独立的 HarnessJevBench、DataJevBench 和 Piccolo 源码及其运行依赖。题池第一层从 When2Call、RAGTruth 和 UltraFeedback 构造锚点，后两层由脚本用固定种子生成决策任务，保留数据源版本、样本清单和 `pool_audit.json`（含对 Val 和官方 Test 的 13-gram 去污染结果）。[题池构造](prepare_pool.py)

激活装好 CO-RSI 和上述依赖的 Python 环境，在仓库根目录准备题池、执行单 GPU 子集验收后运行官方盲评。盲评脚本从本次 BlobStore 解析选中模型，在两个官方评估器中使用同一个[推理引擎附件](official_eval/official_eval_engine.py)。

```sh
study=./local_runs/jev-blind-study
python -m examples.jev_model_rsi.prepare_pool \
  --scale subset --output-dir "$study/datasets" --hjb-root "$HJB_ROOT" --djb-root "$DJB_ROOT"
python -m tests.acceptance.jev_4b_smoke.run_subset_kernel_loop \
  --base-model "$JEV_BASE_MODEL" --dataset-dir "$study/datasets" \
  --hjb-root "$HJB_ROOT" --djb-root "$DJB_ROOT" --work-dir "$study/kernel" --max-attempts 3
python -m examples.jev_model_rsi.official_eval.run_official_blind_eval \
  --base-model "$JEV_BASE_MODEL" --kernel-summary "$study/kernel/kernel_summary.json" \
  --blob-store "$study/kernel/shared_blobs" --hjb-root "$HJB_ROOT" --djb-root "$DJB_ROOT" \
  --piccolo-root "$PICCOLO_ROOT" --results-dir "$study/official_eval"
```

核对 `official_blind_eval_summary.json` 和两套评估器各自的评分记录。

### 历史实测参考

历史批次使用 3,228 条去污染题池记录，训练累计抽样 958 条并执行 240 步，训练消耗为 0.181 GPU 小时。[历史实测汇总](https://gitcode.com/Agent_RSI/CO-RSI/blob/9286314358a0e5c60f788bbc72f62052c6d6e9a1/experiments/RESULTS_SUMMARY.md) · [历史复现脚本](https://gitcode.com/Agent_RSI/CO-RSI/tree/9286314358a0e5c60f788bbc72f62052c6d6e9a1/experiments/jev_model_rsi)

| 权重 | DataJevBench 准确率 | DataJevBench ECE | HarnessJevBench Hard | HarnessJevBench Soft TV |
| --- | ---: | ---: | ---: | ---: |
| Qwen3.5-4B 基础模型 | 57.80%（289/500） | 0.1740 | 53.81% | 0.3918 |
| 选中快照 | 61.60%（308/500） | 0.1362 | 53.56% | 0.3796 |

历史结果对应原权重、题池构建、运行预算和评估器版本。需要复测时按归档确认这些输入。

## LiteAgent 与 JEV 联合演进

联合案例按 Harness → Model → Harness 运行三次尝试。准备入口生成 LiteAgent 种子、便携 JEV 权重、题目与 `harness_model_hybrid.yaml`，配方来自 [联合演进模板](harness_model_hybrid.yaml)。准备时将 `task/` 下的八道题按原切分复制到运行目录的 `datasets/`。请使用新的工作目录。Model 阶段从上一阶段的反馈轨迹构造训练数据，候选权重通过快照中的模型引用交给下一阶段评估。

在已安装 CO-RSI 且可以访问 Docker 的宿主机上，使用当前 CO-RSI LiteAgent Task 镜像。若从源码构建，可在仓库根目录执行以下命令。

```sh
docker build --target liteagent -f corsi/substrate/container/runtime/Dockerfile -t corsi-hybrid-liteagent:local .
```

准备可用的模型服务，并在环境中设置 `CORSI_EXAMPLE_API_KEY`、`CORSI_EXAMPLE_BASE_URL` 和 `CORSI_EXAMPLE_MODEL`。Broker 需允许所选 Task 镜像及模型，并启用 `liteagent_jev_service`。将 `CORSI_BROKER_JEV_HOST` 设为容器能访问的模型宿主地址，使用已有 Broker 时设置 `CORSI_BROKER_URL` 和 `CORSI_BROKER_SECRET_FILE`。[运行环境说明](../../docs/zh/how-to/operations/manage-runs.md)

```sh
python -m examples.jev_model_rsi.prepare_hybrid ./hybrid-demo --task-image corsi-hybrid-liteagent:local
corsi run --recipe ./hybrid-demo/harness_model_hybrid.yaml --output ./hybrid-demo/run --audit-final
corsi report --output ./hybrid-demo/run --format json
```

从报告读取三个阶段的准入结果、最终选中快照和 Test 得分。实际表现取决于模型回答和训练结果。

## 专项验收入口

[G0–G4 联合消融专项验收](../../tests/acceptance/hybrid_coevolution/README.md)维护多组消融条件及历史结果。[单 GPU 4B 子集专项验收](../../tests/acceptance/jev_4b_smoke/README.md)维护 4B 子集训练与选优步骤。[Causal LM 与 verl 专项验收](../../tests/acceptance/causal_verl_smoke/README.md)提供本地替身和外部训练环境的验证入口。
