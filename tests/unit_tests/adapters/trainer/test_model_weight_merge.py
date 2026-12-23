from __future__ import annotations

import json
from pathlib import Path

import pytest

from corsi.adapters.trainer import (
    JevDecisionTrainerAdapter,
    linear_merge_tensors,
    ties_merge_tensors,
)
from corsi.contracts.model_rsi import ModelRef, TrainRecipeConfig
from corsi.substrate.storage.blob_store import (
    BlobStore,
)


def test_safetensors_streaming_linear_and_ties_merge_and_zero_base_lora(tmp_path: Path):
    torch = pytest.importorskip("torch")
    safetensors_torch = pytest.importorskip("safetensors.torch")

    blob_dir = tmp_path / "blobs"
    blob_store = BlobStore(blob_dir)
    trainer = JevDecisionTrainerAdapter(blob_store_dir=str(blob_dir), engine="hf_qwen35_jev")

    def _put_safetensors_dir(name: str, tensors: dict, extra_files: dict[str, str] | None = None) -> tuple[str, int]:
        d = tmp_path / name
        d.mkdir(parents=True, exist_ok=True)
        safetensors_torch.save_file(tensors, str(d / "adapter_model.safetensors"))
        for fname, content in (extra_files or {}).items():
            (d / fname).write_text(content, encoding="utf-8")
        return blob_store.put_directory(d)

    # Case 1: Zero-base LoRA merge where parent_refs[0] is hf_full_safetensors seed and sources are peft_lora!
    seed_ref = ModelRef(
        model_id="qwen35-seed",
        base_model="Qwen/Qwen3.5-4B",
        format="hf_full_safetensors",
    )
    sha_a, size_a = _put_safetensors_dir(
        "lora-a",
        {"layer.lora_A.weight": torch.tensor([[1.0, 0.2, 0.0, -0.5]], dtype=torch.bfloat16)},
        {"adapter_config.json": json.dumps({"r": 4, "lora_alpha": 8})},
    )
    sha_b, size_b = _put_safetensors_dir(
        "lora-b",
        {"layer.lora_A.weight": torch.tensor([[0.6, -0.1, 2.0, 0.0]], dtype=torch.bfloat16)},
        {"adapter_config.json": json.dumps({"r": 4, "lora_alpha": 8})},
    )
    ref_a = ModelRef(
        model_id="lora-a",
        base_model="Qwen/Qwen3.5-4B",
        format="peft_lora",
        blob_sha256=sha_a,
        blob_size_bytes=size_a,
    )
    ref_b = ModelRef(
        model_id="lora-b",
        base_model="Qwen/Qwen3.5-4B",
        format="peft_lora",
        blob_sha256=sha_b,
        blob_size_bytes=size_b,
    )

    ties_res = trainer.merge(
        parent_refs=(seed_ref, ref_a, ref_b),
        recipe_config=TrainRecipeConfig(
            method="ties_merge",
            finetune_type="merge_only",
            merge_sources=(("lora-a", 0.5), ("lora-b", 0.5)),
            ties_density=0.5,
        ),
        output_model_id="lora-merged-ties",
    )
    assert ties_res.model_ref.format == "peft_lora"
    assert ties_res.model_ref.blob_sha256 is not None
    out_slot = blob_store.resolve(ties_res.model_ref.blob_sha256, verify=True)
    assert (out_slot / "adapter_config.json").is_file()
    merged_t = safetensors_torch.load_file(str(out_slot / "adapter_model.safetensors"))["layer.lora_A.weight"].float()
    assert merged_t[0, 0].item() > 0.7 and merged_t[0, 2].item() > 0.9

    # Case 2: Negative-alpha linear merge on hf_full_safetensors
    def _put_full(name: str, val: list[float]) -> ModelRef:
        d = tmp_path / name
        d.mkdir(parents=True, exist_ok=True)
        safetensors_torch.save_file({"w": torch.tensor(val, dtype=torch.float32)}, str(d / "model.safetensors"))
        (d / "config.json").write_text('{"model_type": "qwen3_5"}', encoding="utf-8")
        sha, sz = blob_store.put_directory(d)
        return ModelRef(
            model_id=name,
            base_model="Qwen/Qwen3.5-4B",
            format="hf_full_safetensors",
            blob_sha256=sha,
            blob_size_bytes=sz,
        )

    f_base = _put_full("full-base", [1.0, 1.0, 1.0, 1.0])
    f_good = _put_full("full-good", [2.0, 1.0, 1.0, 1.0])
    f_bad = _put_full("full-bad", [1.0, 3.0, 1.0, 1.0])
    lin_res = trainer.merge(
        parent_refs=(f_base, f_good, f_bad),
        recipe_config=TrainRecipeConfig(
            method="linear_merge",
            finetune_type="merge_only",
            merge_sources=((f_good.model_id, 1.0), (f_bad.model_id, -0.5)),
        ),
        output_model_id="full-merged-lin",
    )
    lin_slot = blob_store.resolve(lin_res.model_ref.blob_sha256, verify=True)
    lin_w = safetensors_torch.load_file(str(lin_slot / "model.safetensors"))["w"].tolist()
    assert lin_w == pytest.approx([2.0, 0.0, 1.0, 1.0], abs=1e-5)


def test_portable_linear_merge_subtracts_degraded_direction():
    base = {"w": [1.0, 1.0, 1.0, 1.0]}
    good = {"w": [2.0, 1.0, 1.0, 1.0]}
    degraded = {"w": [1.0, 3.0, 1.0, 1.0]}
    merged = linear_merge_tensors(base, [(good, 1.0), (degraded, -0.5)])
    assert merged["w"] == [2.0, 0.0, 1.0, 1.0]


def test_portable_ties_merge_keeps_top_deltas_per_branch():
    base = {"w": [1.0, 1.0, 1.0, 1.0]}
    branch_a = {"w": [1.8, 1.02, 1.0, 0.2]}
    branch_b = {"w": [1.6, 0.99, 2.2, 1.0]}
    merged = ties_merge_tensors(base, [(branch_a, 0.5), (branch_b, 0.5)], density=0.5)
    assert merged["w"] == pytest.approx([1.7, 1.0, 2.2, 0.2])
