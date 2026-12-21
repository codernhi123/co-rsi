---
title: 模型参数演进规约
type: S
id: S-37-model-rsi
author: null
author_email: null
author_note: 归档规约未记录作者
modules:
- recipe-assembly
- metering
- snapshot-storage
files:
- src/corsi/contracts/model_rsi.py
- src/corsi/contracts/storage.py
- src/corsi/substrate/storage/hashing.py
- src/corsi/substrate/storage/pin_store.py
- src/corsi/substrate/storage/blob_store.py
- src/corsi/substrate/storage/decontaminate.py
- src/corsi/kernel/execution/worker_model.py
- src/corsi/substrate/sandbox/gateways/chat.py
- src/corsi/adapters/trainers/base.py
---

# 模型参数演进规约

Optimize 通过受管 Trainer 生成权重。候选快照保存权重引用及训练配方，评估器根据快照定位对应的权重，Gate 按 Val 评分决定准入。

## 权重与训练回执

`model/checkpoint_ref.json` 记录 `ModelRef`，包括基础模型、权重摘要、格式与父模型。`ModelRef.format`、`ModelRef.inference_protocol` 与 `TrainRecipeConfig.method`、`TrainRecipeConfig.finetune_type` 在契约层校验小写蛇形标识（`^[a-z][a-z0-9_]{1,63}$`）并保留内置集合常量，具体方法、微调方式与超参组合能力由各 `TrainerAdapter.validate_recipe_capabilities()` 与目标适配器执行准入校验。`BlobStore` 采用 V1 共享叶子对象池与视图布局：内部元数据与对象收敛于 `<shared_blobs>/.corsi-store/`（`leaves/sha256/<ab>/<sha>`、V1 `manifests/sha256/<ab>/<digest>.json`（`schema_version: 1`、`layout: "manifest_leaves_v1"`）、`view-markers/<digest>.ready`、`staging/` 及跨运行 `pins.json`），对外通过 `views/sha256/<ab>/<digest>/` 暴露仅含纯净模型文件的只读视图，不再写入 `.blob-manifest.json`。`put_directory` 与 `resolve(..., verify=True)` 均以 4 MiB 分块流式计算与校验摘要，`resolve` 默认校验完整叶子与清单身份并在异常时抛出 `BlobIntegrityError`。`ModelCatalog` 记录模型、候选快照、准入状态及评分，并与内核 Pin 生命周期联动；`prune_unreferenced` 合并 `.corsi-store/pins.json` 中全部 `run_id` 的活跃 Pin 记录与调用方传入的引用集合后再回收未引用视图、清单与叶子，避免多运行并发时误删共享权重。

受管 Trainer 按逻辑 Optimize 调用与训练序号记录派发，并绑定输入摘要。派发记录先于后端调用落盘。内置 Trainer 在返回结果前发布完成回执。候选目录尚未提交时，恢复校验回执对应的权重，并使用同一计量身份补记用量。只有派发记录时，当前调用以结果不确定终止，保留检查点和派发记录供核对，避免再次派发同一训练。

## 数据、轨迹与计量

装配从 Val 和 Test 任务建立去污染索引。受管 Trainer 拒绝密封任务标识，过滤与索引内容相匹配的样本，再调用训练后端。支持早停的后端从清洗后的 Train 中切分监控样本。

开启 `capture_rl_trajectories` 的 Chat Gateway 请求模型端返回 token IDs 和 logprobs。网关按会话登记前缀连续性并从公开响应删除引擎私有 token IDs。verl 输入装配拒绝前缀失配轨迹。任务使用所属评估会话绑定的模型。

训练计量分别记录 GPU 秒数、训练步数及显存峰值，LLM 用量继续记录 Token 与费用。`loop.budget.gpu_hours_limit` 约束已记录的 GPU 时间，CPU 便携 JEV 的 GPU 时间为零。

验证入口见[模型闭环](../../../tests/system_tests/library/algorithms/model_harness_rsi/test_model_rsi_closed_loop.py)、[训练回执回放](../../../tests/unit_tests/kernel/test_bound_trainer_receipt_replay.py)及[后端协议测试](../../../tests/system_tests/adapters/trainers/test_causal_verl_bridge.py)。

算法的 JEV 策略由 `library/algorithms/model_harness_rsi/` 维护。联合消融与单模型研究说明见[联合消融验收](../../../tests/acceptance/hybrid_coevolution/README.md)。Causal LM 与 verl 的执行链路由专项验收验证。 [专项验收](../../../tests/acceptance/causal_verl_smoke/README.md) · [公开联合案例](../../../examples/jev_model_rsi/README.md)
