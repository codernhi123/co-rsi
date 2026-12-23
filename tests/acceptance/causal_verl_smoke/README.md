# Causal LM 与 verl 验收

脚本在同一个工作目录记录基准模型的 Validation、采样 Train 轨迹、运行 verl Worker 并注册 LoRA 权重，然后从新快照加载权重再次执行 Validation。启动器从自身所在目录定位 [Worker 脚本](run_verl_worker.py)，并通过指定的 Python 启动它。

## 使用模型替身

在仓库根目录执行。将 `VERL_PYTHON` 设为已安装本项目、PyTorch 和兼容 verl 的 Python 绝对路径。此模式使用 Causal LM 替身和合成权重，verl 的 `DataProto` 与 PPO 损失仍实际执行。 CPU 环境已验证 Python 3.11、PyTorch 2.6.0 和 verl 0.4.1。该版 verl 使用 `pkg_resources`，验收环境使用 setuptools 80.9.0。

```sh
CORSI_VERL_WORKER_MODE=mock "$VERL_PYTHON" -m tests.acceptance.causal_verl_smoke.run_verl_e2e_smoke \
  --backend mock_causal_lm --base-model Qwen/Qwen3.5-4B --verl-python "$VERL_PYTHON" \
  --max-steps 2 --work-dir local_runs/causal_verl_mock
```

可用同一环境运行 [pytest 系统用例](../../system_tests/adapters/trainer/test_causal_verl_smoke.py)。该用例检查前缀连续、两步训练回执、LoRA 格式及结果文件。

## 使用真实权重

在配置了 CUDA、PyTorch、Transformers、PEFT 和兼容 verl 的训练机执行。将 `MODEL_DIR` 设为本机可加载的基础模型权重目录，例如 Qwen3.5-4B；`VERL_PYTHON` 指向已安装上述依赖和本项目的 Python。

```sh
env -u CORSI_VERL_WORKER_MODE "$VERL_PYTHON" -m tests.acceptance.causal_verl_smoke.run_verl_e2e_smoke \
  --backend hf_causal_lm --base-model "$MODEL_DIR" --verl-python "$VERL_PYTHON" \
  --max-steps 3 --work-dir local_runs/causal_verl_real
```

每次执行选择新的工作目录。在 `verl_e2e_smoke_summary.json` 核对 `prefix_all_valid`、`completed_steps`、`output_model_ref` 及训练前后的 Validation 结果。这里的少量题目用于验证训练和权重加载链路。
