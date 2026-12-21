# Configure and run model-parameter evolution (Model RSI)

This guide explains how to configure lightweight `ModelRef` pointers and a shared `BlobStore`, wire a model `Target` and `TrainerPort`, and run standalone or joint Harness-and-model evolution.

## Applicable scenarios and non-goals

- Applicable: evolving local model weights (portable JEV path or CausalLM) or alternating Harness and model optimization.
- Not applicable: evolving only prompts, skills, or tools uses standard Harness recipes (see [Evaluate and evolve your first agent](../../tutorial/01-first-evolution.md)).

## Prerequisites

- Use `target.kind: workspace` and provision a shared `blob_store_dir`.
- For a CPU-only verification path, see the [JEV model evolution example](../../../../examples/jev_model_rsi/README.md). Real weight fine-tuning and merging require matching GPUs, base weights, and trainer runtimes.

## Steps

### 1. Configure `workspace` Target and weight exclusions

Exclude raw weight files in `target.exclude` so weight bytes never enter the snapshot object store. Built-in Targets include `JevBatchServingTarget` (`corsi.adapters.targets.jev_model`), `HybridJevAgentTarget` (`corsi.adapters.targets.harness`), and `LocalCausalChatTarget` (`corsi.adapters.targets.causal_lm`):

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

Set `trainer` to a module and class implementing `TrainerPort` (`train` / `merge`), such as `corsi.adapters.trainers.jev_trainer:JevDecisionTrainerAdapter`. See [jev_4b_model_rsi.yaml](../../../../examples/jev_model_rsi/jev_4b_model_rsi.yaml) and [harness_model_hybrid.yaml](../../../../examples/jev_model_rsi/harness_model_hybrid.yaml).

### 2. Configure shared `BlobStore` and retention pool

- Each training/merge call returns `TrainResult` with a new `ModelRef`, `job_fingerprint`, `TrainingComputeUsage`, and `DecontaminationReceipt` (13-gram decontamination proof).
- `model_catalog.json` coordinates with `PinRegistry` to retain promoted models plus recent rejected checkpoints for `linear_merge` / `ties_merge`.
- Candidate snapshots store only `model/checkpoint_ref.json`, loaded via `load_model_ref`.

### 3. Preflight and run

```sh
uv run corsi doctor --config my-model-rsi.yaml --components
uv run corsi run --config my-model-rsi.yaml --output runs/model-rsi --audit-final
```

### 4. Optional: integrate an RSI Lab local model runner

Implement the `LocalModelRunner` protocol (`catalog`, `configuration`, `start`, `read_projection`, `overview_config`, `phase`) in `apps/rsi_lab/tools/rsi_lab_local_model.py` to expose host/accelerator model runners inside RSI Lab.

## Verify success

```sh
uv run corsi report --output runs/model-rsi --format json
```

Success indicators:

- Exit code `0` for `doctor`, `run`, and `report`, with snapshots holding only lightweight `model/checkpoint_ref.json` pointers.
- Lineage records include `DecontaminationReceipt` and `TrainingComputeUsage`.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Snapshots grow unexpectedly large | `target.exclude` misses `.safetensors`, `.bin`, or `.gguf` | Add raw weight globs and write weights to `blob_store_dir` |
| `TrainerPort` fails to load | Module/class is unimportable or missing `train`/`merge` | Verify environment dependencies and `module:ClassName` reference |
| Historical weights unreadable | `blob_store_dir` moved or unpinned | Keep `blob_store_dir` stable and check `model_catalog.json` |

## Related references

- [Adapters, evaluation, and model RSI contracts API](../../reference/api/adapters-and-harnesses.md)
- [Built-in orchestrators and algorithms](../../reference/orchestrator-catalog.md)
