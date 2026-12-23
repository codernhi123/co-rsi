"""Exercise live JEV serving and concurrent LiteAgent Target execution."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import pytest

from corsi.adapters.target.harness.hybrid_jev import HybridJevAgentTarget
from corsi.contracts.model_rsi import ModelRef
from corsi.kernel.evaluation.evaluator import Task
from corsi.substrate.storage.blob_store import BlobStore
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from examples.jev_model_rsi.prepare_hybrid import prepare_seed
from tests.support.jev_hybrid import hybrid_broker_options, hybrid_liteagent_llm_server


@pytest.mark.parametrize(
    "transport",
    [
        pytest.param("host", marks=pytest.mark.replay_e2e),
        pytest.param("broker", marks=pytest.mark.live_env),
    ],
)
def test_hybrid_jev_agent_target_mounts_live_jev_endpoint_into_liteagent(
    tmp_path: Path, monkeypatch, transport,
):
    image = os.environ.get("CORSI_TASK_IMAGE") if transport == "broker" else None
    if transport == "broker" and not image:
        pytest.skip("Requires a current LiteAgent Broker Task image")
    ws, blob_dir = prepare_seed(tmp_path)
    seed_ref_bytes = (ws / "model" / "checkpoint_ref.json").read_bytes()
    # Create a JEV checkpoint biased toward index 1 (continue) so before_final triggers a second turn!
    blob_store = BlobStore(blob_dir)
    cont_dir = tmp_path / "cont_weights"
    cont_dir.mkdir()
    (cont_dir / "weights.json").write_text(
        json.dumps(
            dict(
                schema_version=1,
                engine="portable_jev",
                feature_dim=512,
                w=[0.0] * 512,
                option_bias=[-2.5, 2.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            )
        ),
        encoding="utf-8",
    )
    cont_sha, cont_bytes = blob_store.put_directory(cont_dir)
    cont_ref = ModelRef(
        model_id="qwen3.5-4b-jev-continue",
        base_model="Qwen/Qwen3.5-4B",
        format="portable_json_weights",
        blob_sha256=cont_sha,
        blob_size_bytes=cont_bytes,
        lineage_op="sft",
    )
    (ws / "model" / "checkpoint_ref.json").write_bytes(cont_ref.to_bytes())
    # Ensure prompt has VERIFY_ENTITIES so turn 2 returns verified gold
    sys_md = (ws / "prompts" / "system.md").read_text(encoding="utf-8")
    (ws / "prompts" / "system.md").write_text(sys_md + "\nVERIFY_ENTITIES\n", encoding="utf-8")

    run_dir = tmp_path / "run_store"
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "all"), create=True)
    paths = sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file())
    snap = store.capture(ws, paths)

    (ws / "model" / "checkpoint_ref.json").write_bytes(seed_ref_bytes)
    seed = store.capture(ws, paths)
    answers = {"MultiHop-Q1": "Paris"}
    with ExitStack() as stack:
        llm_cfg, reqs = stack.enter_context(hybrid_liteagent_llm_server(
            answer_map=answers, host="0.0.0.0" if image else "127.0.0.1",
        ))
        container_options = hybrid_broker_options(stack, tmp_path, monkeypatch, image, llm_cfg)
        monkeypatch.setenv("TEST_HYBRID_API_KEY", llm_cfg["api_key"])
        monkeypatch.setenv("TEST_HYBRID_BASE_URL", llm_cfg["base_url"])
        monkeypatch.setenv("TEST_HYBRID_MODEL", llm_cfg["model_name"])

        target = HybridJevAgentTarget(
            run_dir,
            "run-hybrid-direct",
            dict(
                backend="liteagent",
                api_key_env="TEST_HYBRID_API_KEY",
                base_url_env="TEST_HYBRID_BASE_URL",
                model_env="TEST_HYBRID_MODEL",
                provider="openai",
                max_tokens=128,
                max_turns=4,
                timeout=20,
                failure_policy="score",
                jev_backend="portable_jev",
                blob_store_dir=str(blob_dir),
                **container_options,
            ),
        )
        task = Task("t-mh-1", "cid-mh-1", "val", {"prompt": "MultiHop-Q1: Who owns Acme?"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(target.execute, snap.snapshot_id, task, timeout=20.0)
            second = pool.submit(target.execute, seed.snapshot_id, task, timeout=20.0)
            facts, seed_facts = first.result(), second.result()
        assert seed_facts["status"] == "completed", seed_facts["output"]["error"]
        assert seed_facts["output"]["answer"] == "<answer>unverified_draft_guess</answer>"
        for result, expected in ((facts, cont_ref), (seed_facts, ModelRef.from_bytes(seed_ref_bytes))):
            assert {row["record"]["model_id"] for row in result["output"]["trace"]
                    if row.get("record", {}).get("kind") == "jev_gate_decision"} == {expected.model_id}
        if image:
            from tests.support.container_resources import assert_owned_removed

            assert_owned_removed(facts["output"]["trace"])
            assert_owned_removed(seed_facts["output"]["trace"])

        assert facts["status"] == "completed"
        assert facts["output"]["answer"] == "<answer>Paris</answer>"
        assert facts["output"]["jev_telemetry"]["gate_calls"] >= 1
        assert facts["output"]["jev_telemetry"]["interface_valid"] == 1.0
        # LiteAgent executed >1 LLM turns because jev_gate triggered continue on turn 1!
        assert len(reqs) >= 2
        assert any(
            "System-1 verification gate" in str(m.get("content", ""))
            for request in reqs for m in request["messages"]
        )
