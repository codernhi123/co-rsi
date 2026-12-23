"""Prepare the wheel-installed LiteAgent and portable JEV joint evolution example."""

import argparse
import json
import shutil
from pathlib import Path

import yaml

from corsi.harness.liteagent import RESOURCES as LITEAGENT_RESOURCES
from corsi.harness.liteagent import materialize as materialize_liteagent
from corsi.contracts.model_rsi import ModelRef
from corsi.substrate.storage.blob_store import BlobStore


def prepare_seed(root: Path) -> tuple[Path, Path]:
    ws = root / "workspace_seed"
    materialize_liteagent(ws, LITEAGENT_RESOURCES)

    # Enable jev_gate middleware & config
    agent_cfg = yaml.safe_load((ws / "agent.yaml").read_text(encoding="utf-8"))
    agent_cfg["rails"] = ["jev_gate"]
    (ws / "agent.yaml").write_text(yaml.safe_dump(agent_cfg, sort_keys=False), encoding="utf-8")
    (ws / "middleware" / "jev_gate_config.yaml").write_text(
        "confidence_threshold: 0.50\nmax_continues: 2\ntimeout_s: 1.0\n",
        encoding="utf-8",
    )

    # Create portable JEV seed weights initially biased toward index 0 (accept early)
    blob_dir = root / "shared_blobs"
    blob_store = BlobStore(blob_dir)
    init_dir = root / "init_jev_weights"
    init_dir.mkdir(parents=True, exist_ok=True)
    (init_dir / "weights.json").write_text(
        json.dumps(
            dict(
                schema_version=1,
                engine="portable_jev",
                feature_dim=512,
                w=[0.0] * 512,
                option_bias=[0.4, -0.4, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            )
        ),
        encoding="utf-8",
    )
    seed_sha, seed_bytes = blob_store.put_directory(init_dir)
    seed_ref = ModelRef(
        model_id="qwen3.5-4b-jev-seed",
        base_model="Qwen/Qwen3.5-4B",
        format="portable_json_weights",
        blob_sha256=seed_sha,
        blob_size_bytes=seed_bytes,
        lineage_op="seed",
    )
    (ws / "model").mkdir(parents=True, exist_ok=True)
    (ws / "recipe").mkdir(parents=True, exist_ok=True)
    (ws / "data_pool").mkdir(parents=True, exist_ok=True)

    (ws / "model" / "checkpoint_ref.json").write_bytes(seed_ref.to_bytes())
    (ws / "recipe" / "data_mixture.yaml").write_text(
        yaml.safe_dump({"weights": {"jev_before_final": 4.0, "tier1_anchor": 0.5}}),
        encoding="utf-8",
    )
    (ws / "recipe" / "synthesis_requests.yaml").write_text("requests: []\n", encoding="utf-8")
    (ws / "recipe" / "train_stage.yaml").write_text(
        yaml.safe_dump(
            dict(
                method="jev_ce_sft",
                finetune_type="full",
                learning_rate=2.0,
                global_batch_size=2,
                num_epochs=8.0,
                save_every_steps=2,
                early_stop_train_holdout_ratio=0.1,
                extra_knobs={"feature_dim": 512},
            )
        ),
        encoding="utf-8",
    )
    (ws / "recipe" / "inference_layout.yaml").write_text(
        "temperature: 1.0\nlayout_mode: standard\n", encoding="utf-8"
    )
    anchor_pool = [
        dict(
            sample_id=f"anchor-{i}",
            category="tier1_anchor",
            prompt=(
                f"Anchor verified factual record #{i}: answer confirmed."
                if i % 2 == 0
                else f"Anchor draft #{i}: unverified_draft_guess requires verification."
            ),
            candidates=[
                "accept: answer is verified and grounded in retrieved evidence",
                "continue: evidence is incomplete or unverified, run another retrieval/check step",
            ],
            gold_index=0 if i % 2 == 0 else 1,
        )
        for i in range(6)
    ]
    (ws / "data_pool" / "train_pool.jsonl").write_text(
        "\n".join(json.dumps(r) for r in anchor_pool) + "\n", encoding="utf-8"
    )
    return ws, blob_dir


def prepare_example(directory: Path, *, container_options=None):
    """Prepare the joint evolution inputs and return the generated Recipe path."""
    directory = directory.resolve()
    container_options = dict(container_options or {})
    prepare_seed(directory)
    shutil.copytree(Path(__file__).with_name("task"), directory / "datasets")
    template = Path(__file__).with_name("harness_model_hybrid.yaml")
    recipe_dict = yaml.safe_load(template.read_text(encoding="utf-8"))
    target = recipe_dict["target"]["adapter"]
    target["config"] = dict(**target["config"], **container_options)
    recipe_path = directory / "harness_model_hybrid.yaml"
    recipe_path.write_text(yaml.safe_dump(recipe_dict, sort_keys=False), encoding="utf-8")

    return recipe_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--task-image", required=True)
    parser.add_argument("--jev-bind-host", default="0.0.0.0")
    options = parser.parse_args()
    path = prepare_example(options.directory, container_options=dict(
        container_image=options.task_image, model_only_network=True, trusted_model_gateway=True,
        reasoning_effort="high", jev_bind_host=options.jev_bind_host,
    ))
    print(path)
