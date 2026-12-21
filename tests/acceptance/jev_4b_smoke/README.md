# 4B JEV 单 GPU 子集专项验收

在单张 CUDA GPU 上复用 [4B JEV 公开配方](../../../examples/jev_model_rsi/jev_4b_model_rsi.yaml) 执行子集训练与选优验收，再对选中快照执行官方盲评。题池准备与历史基准见 [JEV 模型演进案例](../../../examples/jev_model_rsi/README.md)。

## 前置依赖

需要可用的 Qwen3.5-4B 权重、CUDA GPU、PyTorch、Transformers、PEFT、Datasets，以及独立的 HarnessJevBench、DataJevBench 和 Piccolo 源码及其运行依赖。

## 运行步骤

激活装好 CO-RSI 和上述依赖的 Python 环境，在仓库根目录执行以下命令。使用新的 `study` 目录保存本批次输入和结果。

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

## 核对结果

单 GPU 子集运行按 Val 选出 `kernel_summary.json` 中的 `selected_model_ref`。历史汇总包含四次尝试 `A0/A1 SFT + A2/A3 TIES`，对应将 `--max-attempts` 设为 4 的配置。盲评脚本从本次 BlobStore 解析选中模型，核对 `official_blind_eval_summary.json` 和两套评估器各自的评分记录。
