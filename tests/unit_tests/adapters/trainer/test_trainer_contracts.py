# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated trainer cost-aware RL, LLaMAFactory CLI, resume, and VERL rollout group contracts."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from corsi.adapters.trainer import (
    LLaMAFactoryTrainerAdapter,
    UnsupportedTrainingKnobError,
)
from corsi.adapters.trainer.jev_trainer import JevDecisionTrainerAdapter
from corsi.adapters.trainer.verl_agent_rl import prepare_prefix_faithful_rollout_groups
from corsi.contracts.model_rsi import ModelRef, TrainRecipeConfig
from corsi.kernel.dispatch.worker import RecoverableExecutionError
from corsi.substrate.storage.blob_store import BlobStore
from tests.support.mock_trainer import MockTrainerAdapter


def test_jev_trainer_cost_aware_rl_preserves_reward_margins(tmp_path: Path) -> None:
    blob_dir = tmp_path / "blobs"
    store = BlobStore(blob_dir)
    trainer = JevDecisionTrainerAdapter(blob_store_dir=blob_dir, engine="portable_jev")

    seed_ref = ModelRef(model_id="seed", base_model="portable-jev-seed", format="portable_json_weights")
    base_sample = {
        "sample_id": "s1",
        "category": "jev_before_final",
        "prompt": "Task: verify grounding of multi-hop evidence",
        "candidates": ["accept: verified", "continue: retrieve more"],
        "gold_index": 0,
    }
    cfg = TrainRecipeConfig(
        method="jev_candidate_rl",
        learning_rate=5e-2,
        max_steps=4,
        global_batch_size=1,
        rl_sft_replay_coef=0.0,
        rl_kl_ref_coef=0.0,
    )

    res_low = trainer.train(
        parent_ref=seed_ref,
        records=[{**base_sample, "candidate_rewards": [0.9, 0.0]}],
        recipe_config=cfg,
        output_model_id="m_low",
    )
    res_high = trainer.train(
        parent_ref=seed_ref,
        records=[{**base_sample, "candidate_rewards": [1.5, -0.5]}],
        recipe_config=cfg,
        output_model_id="m_high",
    )
    assert res_low.metrics["executed_steps"] == 4
    assert res_high.metrics["executed_steps"] == 4

    def published_option_bias(ref: ModelRef) -> list[float]:
        model = store.resolve(ref.blob_sha256, verify=True)
        return json.loads((model / "weights.json").read_bytes())["option_bias"]

    w_low = published_option_bias(res_low.model_ref)
    w_high = published_option_bias(res_high.model_ref)
    # Higher reward margin [1.5, -0.5] (delta=2.0) must drive a strictly larger bias update than [0.9, 0.0] (delta=0.9).
    assert (w_high[0] - w_high[1]) > (w_low[0] - w_low[1]) * 1.5


def test_llamafactory_cli_receives_checkpoint_and_publishes_weights(tmp_path):
    launcher = tmp_path / "llamafactory"
    launcher.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, yaml\n"
        "from pathlib import Path\n"
        "assert sys.argv[1] == 'train'\n"
        "config = yaml.safe_load(Path(sys.argv[2]).read_text())\n"
        "assert config['max_steps'] == 12 and config['resume_from_checkpoint'].endswith('checkpoint-10')\n"
        "assert config['per_device_train_batch_size'] == 4\n"
        "assert config['gradient_accumulation_steps'] == 2\n"
        "assert os.environ['CUDA_VISIBLE_DEVICES'] == '2'\n"
        "data = json.loads((Path(config['dataset_dir']) / 'train_clean.json').read_text())\n"
        "assert data == [{'instruction': 'question', 'output': 'answer'}]\n"
        "out = Path(config['output_dir'])\n"
        "(out / 'adapter_model.safetensors').write_bytes(b'test weights')\n"
        "(out / 'trainer_state.json').write_text(json.dumps(dict(global_step=12)))\n"
    )
    launcher.chmod(0o755)
    adapter = LLaMAFactoryTrainerAdapter(
        blob_store_dir=str(tmp_path / "blobs"),
        cli_executable=str(launcher),
        devices=[2],
    )
    parent = ModelRef(model_id="base", base_model="local-model")
    config = TrainRecipeConfig(
        method="causal_sft",
        finetune_type="lora",
        max_steps=12,
        global_batch_size=8,
        extra_knobs={"gradient_accumulation_steps": 2},
    )
    records = [{"instruction": "question", "output": "answer"}]
    dataset = hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    fingerprint = config.job_fingerprint(
        parent_identities=("local-model@main",),
        dataset_sha256=dataset,
    )
    output = adapter.checkpoint_root / fingerprint / "lf_workspace" / "output"
    for step in (9, 10):
        (output / f"checkpoint-{step}").mkdir(parents=True)
    result = adapter.train(
        parent_ref=parent,
        records=records,
        recipe_config=config,
        output_model_id="trained",
    )
    assert result.resumed_from_step == 10 and result.completed_steps == 12
    assert result.compute_usage.train_steps == 2
    assert result.model_ref.format == "peft_lora"
    blob = adapter.blob_store.resolve(result.model_ref.blob_sha256, verify=True)
    assert (blob / "adapter_model.safetensors").read_bytes() == b"test weights"


def test_llamafactory_rejects_unsupported_recipe_before_training(tmp_path: Path):
    lf_trainer = LLaMAFactoryTrainerAdapter(blob_store_dir=str(tmp_path / "blobs"))
    with pytest.raises(UnsupportedTrainingKnobError, match="does not support method"):
        lf_trainer.validate_recipe_capabilities(TrainRecipeConfig(method="jev_candidate_rl"))
    with pytest.raises(UnsupportedTrainingKnobError, match="rl_group_size"):
        lf_trainer.validate_recipe_capabilities(TrainRecipeConfig(method="causal_sft", rl_group_size=16))
    with pytest.raises(UnsupportedTrainingKnobError, match="extra_knobs"):
        lf_trainer.validate_recipe_capabilities(
            TrainRecipeConfig(method="causal_sft", extra_knobs={"silent_tinker_knob": 123})
        )


def test_mock_trainer_resumes_at_last_committed_checkpoint(tmp_path: Path):
    mock_trainer = MockTrainerAdapter(
        blob_store_dir=str(tmp_path / "blobs"),
        checkpoint_root=str(tmp_path / "ckpts"),
        save_every_steps=2,
        default_total_steps=6,
    )
    seed_ref = ModelRef(
        model_id="seed",
        base_model="Qwen/Qwen3.5-4B",
        format="portable_json_weights",
    )
    records = [{"sample_id": "s1", "prompt": "alpha", "gold_index": 1}]
    crash_cfg = TrainRecipeConfig(
        method="jev_ce_sft",
        max_steps=6,
        save_every_steps=2,
        extra_knobs={"simulate_crash_at_step": 3},
    )
    with pytest.raises(RecoverableExecutionError, match="step 3"):
        mock_trainer.train(
            parent_ref=seed_ref,
            records=records,
            recipe_config=crash_cfg,
            output_model_id="gen-1",
        )
    # Second invocation with identical job fingerprint resumes from step 2 and finishes step 6!
    resumed = mock_trainer.train(
        parent_ref=seed_ref,
        records=records,
        recipe_config=crash_cfg,
        output_model_id="gen-1",
    )
    assert resumed.resumed_from_step == 2
    assert resumed.completed_steps == 6
    assert resumed.compute_usage.train_steps == 4


def test_agent_lightning_rollout_level_grouping_and_loss_weights():
    # q1 has two rollouts: r1 split into 2 segments (total len 6), r2 has 1 segment (len 2).
    # Rollout-level baseline must average r1 and r2 equally: (1.0 + 0.0) / 2 = 0.5 (not (1+1+0)/3 = 0.667)!
    records = [
        dict(
            sample_id="r1-s0",
            task_id="q1",
            rollout_id="r1",
            session_id="r1",
            prompt_token_ids=[1, 2, 3],
            completion_token_ids=[10, 11],
            completion_logprobs=[-0.1, -0.2],
            prefix_continuity_valid=True,
            reward=1.0,
        ),
        dict(
            sample_id="r1-s1",
            task_id="q1",
            rollout_id="r1",
            session_id="r1",
            prompt_token_ids=[1, 2, 3, 10, 11, 4],
            completion_token_ids=[12, 13, 14, 15],
            completion_logprobs=[-0.1, -0.1, -0.2, -0.3],
            prefix_continuity_valid=True,
            reward=1.0,
        ),
        dict(
            sample_id="r2-s0",
            task_id="q1",
            rollout_id="r2",
            session_id="r2",
            prompt_token_ids=[1, 2, 3],
            completion_token_ids=[20, 21],
            completion_logprobs=[-0.4, -0.5],
            prefix_continuity_valid=True,
            reward=0.0,
        ),
    ]
    prepared = prepare_prefix_faithful_rollout_groups(records)
    assert len(prepared) == 3
    # Under the rollout-level baseline, both rewards are one standard deviation from the mean.
    assert prepared[0]["advantage"] == pytest.approx(1.0, rel=1e-5)
    assert prepared[0]["advantage"] == pytest.approx(-prepared[2]["advantage"], rel=1e-5)
    assert prepared[0]["advantage"] == pytest.approx(prepared[1]["advantage"], rel=1e-5)
    # Rollout-level token-mean weight sums to 1.0 across each rollout's segments:
    assert prepared[0]["per_token_loss_weight"] == pytest.approx(1.0 / 6.0)
    assert prepared[1]["per_token_loss_weight"] == pytest.approx(1.0 / 6.0)
    assert prepared[2]["per_token_loss_weight"] == pytest.approx(1.0 / 2.0)
