from __future__ import annotations

import json
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from corsi.adapters.target.causal_lm import LocalCausalChatTarget
from corsi.adapters.trainer.verl_agent_rl import (
    VerlAgentRLTrainerAdapter,
    prepare_prefix_faithful_rollout_groups,
)
from corsi.algorithm.model_harness_rsi.model_data import (
    build_verl_rollout_records,
)
from corsi.contracts.model_rsi import ModelRef, TrainRecipeConfig
from corsi.contracts.models import FileState
from corsi.kernel.evaluation.evaluator import Task
from corsi.substrate.sandbox.gateways.chat import Gateway as SharedGateway
from corsi.substrate.sandbox.gateways.chat import handler
from corsi.substrate.storage.blob_store import (
    BlobStore,
)
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.gateway_provider import body
from tests.support.liteagent_http import provider

pytestmark = pytest.mark.replay_e2e


def test_local_causal_target_gateway_capture_and_verl_adapter_bridge(tmp_path: Path):
    blob_dir = tmp_path / "blobs"
    blob_store = BlobStore(blob_dir)
    snap_store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"), create=True)
    seed_ref = ModelRef(
        model_id="qwen-causal-mock-seed",
        base_model="Qwen/Qwen3.5-4B",
        format="hf_full_safetensors",
        inference_protocol="openai_chat",
        lineage_op="seed",
    )
    seed_snap = snap_store.save(build_snapshot({"model/checkpoint_ref.json": FileState(seed_ref.to_bytes())}))

    target = LocalCausalChatTarget.from_runtime(
        dict(
            blob_store_dir=str(blob_dir),
            backend="mock_causal_lm",
            max_tokens=32,
            capture_rl_trajectories=True,
        ),
        dict(directory=str(tmp_path), run_id="unit-smoke"),
    )

    trajs = []
    rewards = {}
    task_ids = {}
    with target.bind_snapshot(seed_snap.snapshot_id, "train"):
        for rep, r_val in ((0, 1.0), (1, 0.0)):  # test-lint: allow-loop (accumulates two repetitions into one GRPO rollout batch)
            task = Task("q1", "addition", "train", {"prompt": "What is 2+2?"}, repetition=rep)
            res = target.execute(seed_snap.snapshot_id, task, timeout=10.0)
            out = res["output"]
            assert out["answer"] == "<answer>mock:qwen-causal-mock-seed</answer>"
            sid = out["session_id"]
            rewards[sid] = r_val
            task_ids[sid] = "q1"
            trajs.extend(out["rl_trajectories"])

    assert len(trajs) == 2
    assert all(row["complete_tokens"] is True and row["prefix_continuity_valid"] is True for row in trajs)

    records = build_verl_rollout_records(
        trajs,
        rewards_by_session=rewards,
        task_ids_by_session=task_ids,
    )
    assert len(records) == 2

    # Mock external verl runner script reading manifest and writing adapter + train_metrics.json
    runner = tmp_path / "fake_verl_runner.py"
    runner.write_text(
        "\n".join(
            [
                "import json, sys",
                "from pathlib import Path",
                "job = json.loads(Path(sys.argv[1]).read_text())",
                "assert job['blob_store_dir']",
                "rows = [json.loads(l) for l in Path(job['rollouts_path']).read_text().splitlines() if l]",
                "assert len(rows) == 2",
                "assert {r['group_id'] for r in rows} == {'q1'}",
                "assert {r['reward'] for r in rows} == {0.0, 1.0}",
                "assert len({r['session_id'] for r in rows}) == 2",
                "assert all(r['prompt_token_ids'] and r['completion_token_ids'] for r in rows)",
                "out = Path(job['output_dir'])",
                "(out / 'adapter_model.safetensors').write_bytes(b'lora-weights')",
                "(out / 'train_metrics.json').write_text(json.dumps("
                "{'completed_steps': 2, 'train_loss': 0.125, 'peak_vram_mb': 1024.0}))",
            ]
        ),
        encoding="utf-8",
    )

    trainer = VerlAgentRLTrainerAdapter(
        blob_store_dir=str(blob_dir),
        runner_command=[sys.executable, str(runner)],
        checkpoint_root=str(tmp_path / "ckpts"),
    )
    result = trainer.train(
        parent_ref=seed_ref,
        records=records,
        recipe_config=TrainRecipeConfig(
            method="agentic_grpo",
            finetune_type="lora",
            max_steps=2,
            early_stop_train_holdout_ratio=0.0,
            extra_knobs={"tis_clip_max": 4.0},
        ),
        output_model_id="qwen-causal-mock-v1",
    )
    assert result.model_ref.format == "peft_lora"
    blob = blob_store.resolve(result.model_ref.blob_sha256, verify=True)
    assert (blob / "adapter_model.safetensors").read_bytes() == b"lora-weights"
    assert result.completed_steps == 2
    assert result.train_loss == pytest.approx(0.125)
    assert result.compute_usage.peak_vram_mb == pytest.approx(1024.0)


def test_gateway_tracks_each_session_prefix_and_verl_rejects_prefix_drift(tmp_path: Path):
    turn_counter = {"n": 0}

    def transform(response):
        turn_counter["n"] += 1
        if turn_counter["n"] == 1:
            response["prompt_token_ids"] = [10, 11, 12]
            response["choices"][0]["token_ids"] = [20, 21]
            response["choices"][0]["logprobs"] = {"content": [{"logprob": -0.1}, {"logprob": -0.2}]}
        elif turn_counter["n"] == 2:
            # Valid extension of [10, 11, 12, 20, 21]:
            response["prompt_token_ids"] = [10, 11, 12, 20, 21, 30]
            response["choices"][0]["token_ids"] = [40]
        elif turn_counter["n"] == 3:
            # Tampered / re-tokenized prefix drift!
            response["prompt_token_ids"] = [99, 98, 97]
            response["choices"][0]["token_ids"] = [50]
        else:
            response["prompt_token_ids"] = [70, 71]
            response["choices"][0]["token_ids"] = [80]

    def post_json(url: str, payload: dict, headers: dict | None = None) -> dict:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    with provider(transform=transform) as (llm, requests):
        audit_file = tmp_path / "gw-audit.json"
        gw = SharedGateway(
            dict(
                llm=dict(llm, model_name="qwen3.5-4b-lora-v2"),
                max_calls=5,
                timeout=5,
                capture_rl_trajectories=True,
            ),
            audit_file,
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), handler(gw)) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                base = f"http://127.0.0.1:{httpd.server_port}"
                alpha = f"{base}/sessions/sess-alpha/v1/chat/completions"
                beta = f"{base}/sessions/sess-beta/v1/chat/completions"
                r1 = post_json(alpha, body())
                assert "prompt_token_ids" not in r1 and "token_ids" not in r1["choices"][0]
                assert requests[0]["model"] == "qwen3.5-4b-lora-v2"
                assert requests[0]["return_token_ids"] is True and requests[0]["logprobs"] is True
                post_json(alpha, body())
                post_json(alpha, body())
                post_json(beta, body())
            finally:
                httpd.shutdown()
                thread.join()

    trajs = json.loads(audit_file.read_text(encoding="utf-8"))["rl_trajectories"]
    assert [(row["session_id"], row["turn_index"], row["prefix_continuity_valid"]) for row in trajs] == [
        ("sess-alpha", 0, True),
        ("sess-alpha", 1, True),
        ("sess-alpha", 2, False),
        ("sess-beta", 0, True),
    ]
    assert trajs[0]["completion_logprobs"] == [-0.1, -0.2]

    valid_groups = prepare_prefix_faithful_rollout_groups(
        [dict(trajs[0], task_id="q1", reward=1.0), dict(trajs[1], task_id="q1", reward=0.0)]
    )
    assert len(valid_groups) == 2 and valid_groups[0]["advantage"] > 0

    with pytest.raises(ValueError, match="tok_prefix continuity"):
        prepare_prefix_faithful_rollout_groups([dict(trajs[2], task_id="q1", reward=1.0)])
