# 配置与运行模型参数演进（Model RSI）

本指南说明如何配置轻量权重指针 `ModelRef` 与共享 `BlobStore`，装配模型 `Target` / `TrainerPort` 并运行单模型或「Harness ⇄ 模型」联合演进。

## 适用场景与非目标

- 适用：需要演进本地模型权重（含 JEV 便携路径或 CausalLM）或执行 Harness 与模型交替联合演进。
- 不适用：仅优化 Prompt、Skill 或工具等外围资源时，直接使用 Harness 配方（见[第一次评测并演进一个 Agent](../../tutorial/01-first-evolution.md)）。

## 前置条件

- 使用 `target.kind: workspace` 配置，并准备好共享 `blob_store_dir`。
- CPU 便携路径可参考 [JEV 模型演进案例](../../../../examples/jev_model_rsi/README.md)；真实权重训练与合并需匹配 GPU、基础权重和训练器环境。

## 操作步骤

### 1. 配置 `workspace` Target 与权重排除规则

在 `target.exclude` 中排除大体积权重文件，避免权重字节写入快照对象池。内置支持三类模型 Target：`JevBatchServingTarget`（`corsi.adapters.targets.jev_model`）、`HybridJevAgentTarget`（`corsi.adapters.targets.harness`）与 `LocalCausalChatTarget`（`corsi.adapters.targets.causal_lm`）：

```yaml
target:
  kind: workspace
  source: ./workspace_seed
  exclude:
    - "**/*.safetensors"
    - "**/*.bin"
    - "**/*.gguf"
  adapter:
    module: corsi.adapters.targets.causal_lm
    name: LocalCausalChatTarget
    config:
      blob_store_dir: ./shared_blobs
      backend: hf_causal_lm
      devices: [0]
      dtype: bfloat16
```

在 `trainer` 字段指定实现了 `TrainerPort`（`train` / `merge`）的模块与类名（例如 `corsi.adapters.trainers.jev_trainer:JevDecisionTrainerAdapter`）。完整示例见 [jev_4b_model_rsi.yaml](../../../../examples/jev_model_rsi/jev_4b_model_rsi.yaml) 与 [harness_model_hybrid.yaml](../../../../examples/jev_model_rsi/harness_model_hybrid.yaml)。

### 2. 配置共享 `BlobStore` 与权重保留池

- 每次训练返回 `TrainResult`，包含新 `ModelRef`、`job_fingerprint`、`TrainingComputeUsage` 与 `DecontaminationReceipt`（13-gram 去污染证明）。
- `model_catalog.json` 与 `PinRegistry` 联动保留已晋升模型及最近淘汰的若干模型（用于 `linear_merge` / `ties_merge` 融合），防止活跃权重被误删。
- 候选快照仅保存轻量 `model/checkpoint_ref.json`，经 `load_model_ref` 读取。

### 3. 预检并启动运行

```sh
uv run corsi doctor --config my-model-rsi.yaml --components
uv run corsi run --config my-model-rsi.yaml --output runs/model-rsi --audit-final
```

### 4. 可选：接入 RSI Lab 本地模型运行器

如需将宿主或加速器本地模型接入 RSI Lab 工作台，实现 `apps/rsi_lab/tools/rsi_lab_local_model.py` 定义的 `LocalModelRunner` 协议（`catalog`、`configuration`、`start`、`read_projection`、`overview_config`、`phase`）。

## 验证成功

```sh
uv run corsi report --output runs/model-rsi --format json
```

满足以下条件表示成功：

- `doctor` 与 `run` 退出码均为 `0`，候选快照仅含轻量 `model/checkpoint_ref.json` 而未复制大体积权重文件。
- `TrainResult` 对应的去污染证明、算力用量与模型谱系记录完整可读。

## 常见问题排查

| 现象 | 原因 | 处理方式 |
| --- | --- | --- |
| 快照体积异常膨胀 | `target.exclude` 漏排 `.safetensors`/`.bin`/`.gguf` | 补齐排除 glob 并确保权重写入共享 `blob_store_dir` |
| 训练前报 `TrainerPort` 加载失败 | `trainer` 模块或类名不可导入或未实现 `train`/`merge` | 检查 Python 环境依赖与 `module:ClassName` 引用 |
| 历史权重无法读取 | 共享 `blob_store_dir` 被移动或未受 `PinRegistry` 保护 | 保持 `blob_store_dir` 路径稳定并核对 `model_catalog.json` |

## 相关参考

- [适配器、评测与模型演进契约 API](../../reference/api/adapters-and-harnesses.md)
- [内置编排器与算法目录](../../reference/orchestrator-catalog.md)
