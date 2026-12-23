"""Prepare unified Hybrid Harness + 4B JEV workspace and G0_NO_JEV / G0-G4 ablation recipes.

Usage:
    # 1. Dry-run offline validation of all recipes (no network/API required):
    uv run python -m tests.acceptance.hybrid_coevolution.prepare_hybrid_workspace \
        --work-dir /tmp/hybrid_m4_validate --mock-datasets-for-validation --validate-recipes

    # 2. Full preparation on WSL/GPU with Local-Corpus HotpotQA + 3-tier anchor pool:
    uv run python -m tests.acceptance.hybrid_coevolution.prepare_hybrid_workspace \
        --work-dir ./local_runs/hybrid_coevolution_m4 \
        --benchmark local_corpus_hotpotqa \
        --base-model ./models/Qwen3.5-4B \
        --pool-path ./datasets/train_pool.jsonl \
        --validate-recipes
"""

from __future__ import annotations

import argparse
import json
from copy import deepcopy
from pathlib import Path

import yaml

from corsi.adapters.benchmark.registration import registration
from corsi.contracts.model_rsi import ModelRef
from corsi.harness.liteagent import materialize_benchmark
from corsi.kernel.recipe import load_recipe
from corsi.substrate.storage.blob_store import BlobStore
from examples.jev_model_rsi.src.bfcl_v3_benchmark import (
    prepare_bfcl_v3_multi_turn,
)
from examples.jev_model_rsi.src.local_corpus_benchmark import (
    prepare_local_corpus_hotpotqa,
)
from tests.support.hybrid_datasets import prepare_mock_bfcl, prepare_mock_hotpotqa


def _build_workspace_seed(
    ws_seed: Path,
    *,
    base_model: str,
    pool_path: Path,
    pool_sample_count: int,
    max_steps_per_round: int,
    confidence_threshold: float,
    enable_tool_gate: bool,
    benchmark_name: str,
) -> None:
    if not ws_seed.exists():
        materialize_benchmark(ws_seed, profile="benchmark-evolution")

    agent_yaml = ws_seed / "agent.yaml"
    agent_cfg = yaml.safe_load(agent_yaml.read_text(encoding="utf-8"))
    rails = list(agent_cfg.get("rails") or [])
    if "jev_gate" not in rails:
        rails.append("jev_gate")
    agent_cfg["rails"] = rails
    agent_cfg.pop("middlewares", None)
    agent_yaml.write_text(yaml.safe_dump(agent_cfg, sort_keys=False), encoding="utf-8")

    if benchmark_name == "local_corpus_hotpotqa":
        (ws_seed / "prompts" / "system.md").write_text(
            "You are a careful multi-hop retrieval assistant.\n"
            "Use the `shell` tool to search the local Wikipedia corpus in `$CORSI_CORPUS_DIR` "
            "(for example with `grep -rin` or `rg -i` and `head`/`cat`).\n"
            "Verify every hop from retrieved documents before answering, and put ONLY the concise "
            "final answer inside <answer>...</answer>.\n",
            encoding="utf-8",
        )
    elif benchmark_name == "bfcl_v3_multi_turn":
        (ws_seed / "prompts" / "system.md").write_text(
            "You are a precise stateful tool-calling assistant.\n"
            "Use the `shell` tool to inspect tool schemas (`python \"$CORSI_CORPUS_DIR/bfcl_cli.py\" --task <id> --tools`) "
            "and execute each turn's function calls against the live stateful environment "
            "(`python \"$CORSI_CORPUS_DIR/bfcl_cli.py\" --task <id> --call \"func(arg=val)\"`).\n"
            "Verify that every requested action succeeded without errors and all read/write turns are completed, "
            "then output ONLY the verified executed call list as JSON inside <answer>...</answer>.\n",
            encoding="utf-8",
        )

    (ws_seed / "middleware").mkdir(parents=True, exist_ok=True)
    (ws_seed / "middleware" / "jev_gate_config.yaml").write_text(
        yaml.safe_dump(
            {
                "confidence_threshold": float(confidence_threshold),
                "tool_skip_threshold": 0.72,
                "after_tool_threshold": 0.65,
                "max_continues": 2,
                "timeout_s": 5.0,
                "enable_tool_gate": bool(enable_tool_gate),
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    from corsi.harness.components import rules

    decl = rules(
        {
            "code": ["middleware/**", "rails/**", "runtime/**", "sub_agents/**"],
            "skill": ["skills/**"],
            "prompt": ["prompts/**"],
            "tool": ["tools/**", "tool_descriptions/**"],
            "config": ["agent.yaml"],
        }
    )
    (ws_seed / "components.yaml").write_text(
        yaml.safe_dump(decl, sort_keys=True),
        encoding="utf-8",
    )

    (ws_seed / "model").mkdir(parents=True, exist_ok=True)
    (ws_seed / "recipe").mkdir(parents=True, exist_ok=True)
    (ws_seed / "data_pool").mkdir(parents=True, exist_ok=True)

    seed_ref = ModelRef(
        model_id="qwen35-4b-seed",
        base_model=base_model,
        format="hf_full_safetensors",
        blob_sha256=None,
        lineage_op="seed",
    )
    (ws_seed / "model" / "checkpoint_ref.json").write_bytes(seed_ref.to_bytes())
    (ws_seed / "recipe" / "data_mixture.yaml").write_text(
        yaml.safe_dump(
            {
                "weights": {
                    "jev_before_final": 2.5,
                    "jev_before_tool": 1.5,
                    "jev_after_tool": 2.0,
                    "when2call": 1.0,
                    "ragtruth": 1.0,
                    "tier1_anchor": 1.0,
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (ws_seed / "recipe" / "synthesis_requests.yaml").write_text("requests: []\n", encoding="utf-8")
    (ws_seed / "recipe" / "train_stage.yaml").write_text(
        yaml.safe_dump(
            {
                "method": "jev_ce_sft",
                "finetune_type": "lora",
                "learning_rate": 1.5e-4,
                "global_batch_size": 4,
                "max_steps": int(max_steps_per_round),
                "max_seq_len": 4096,
                "save_every_steps": max(20, int(max_steps_per_round) // 2),
                "early_stop_train_holdout_ratio": 0.15,
                "lora_rank": 16,
                "lora_alpha": 32,
                "rl_sft_replay_coef": 0.25,
                "rl_kl_ref_coef": 0.05,
                "ties_density": 0.5,
                "bidirectional_full_attn": True,
                "layout_mode": "flex_twice",
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (ws_seed / "recipe" / "inference_layout.yaml").write_text(
        "temperature: 1.0\nlayout_mode: flex_twice\nmax_seq_len: 8192\n",
        encoding="utf-8",
    )
    (ws_seed / "data_pool" / "pool_index_summary.json").write_text(
        json.dumps(
            {
                "external_pool_path": str(pool_path),
                "total_samples": int(pool_sample_count),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _prepare_mock_searchqa(work_dir: Path) -> Path:
    sub = work_dir / "datasets" / "searchqa"
    sub.mkdir(parents=True, exist_ok=True)
    for split in ("train", "val", "test"):
        row = {
            "task_id": f"searchqa-{split}-0",
            "group": f"searchqa-{split}-g0",
            "prompt": f"Context:\nSample.\n\nQuestion:\nSample {split}?",
            "expected": json.dumps(["Sample"]),
            "grading": "skillopt_hard_f1",
        }
        (sub / f"{split}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    manifest = sub / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "dataset": "searchqa",
                "scoring": "skillopt_hard_f1",
                "counts": {"train": 1, "val": 1, "test": 1},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return manifest


def _prepare_real_searchqa(
    work_dir: Path,
    *,
    cache_root: Path,
    offline: bool,
    seed: int,
    counts: dict[str, int],
) -> Path:
    sqa_dir = work_dir / "datasets" / "searchqa"
    if not (sqa_dir / "manifest.json").is_file():
        registration("searchqa", "skillopt-hard-f1").dataset_provider().prepare(
            sqa_dir,
            cache_root / "searchqa",
            {"counts": counts, "seed": seed, "scoring": "skillopt_hard_f1"},
            offline=offline,
            cancelled=lambda: False,
        )
    return sqa_dir / "manifest.json"


def _harness_operator_configs(
    *,
    edit_budget: int = 20,
    compact_trace_evidence: bool = False,
    no_jev_baseline_path: str | None = None,
    enable_m_to_h_pareto_tie: bool = False,
    pareto_tie_token_ratio: float = 0.85,
    allow_recovered_incomplete_usage: bool = False,
    gain_token_ratio_cap: float | None = None,
    require_all_hooks_enabled: bool = False,
) -> dict:
    objective = (
        "Improve multi-hop local-corpus retrieval and System-1 JEV gate coordination "
        "using grounded Train diagnosis. Optimize prompts, skills, and middleware/jev_gate "
        "thresholds/prompts while keeping System-2 answers concise inside <answer>...</answer>. "
        "Never hardcode answers or disable retrieval tools."
    )
    policy = {
        "strategy": "component_rca",
        "edit_budget": edit_budget,
        "max_evidence_chars": 80000 if compact_trace_evidence else 120000,
        "compact_trace_evidence": bool(compact_trace_evidence),
        "no_jev_baseline_path": no_jev_baseline_path,
        "objective": objective,
        "modules": {
            "instructions": ["prompts/system.md", "skills/main.md"],
            "middleware": ["middleware/jev_gate.py", "middleware/jev_gate_config.yaml"],
            "resource_selection": ["agent.yaml"],
        },
        "editable": ["prompt", "skill", "code", "config"],
        "readonly": ["tool"],
    }
    declarations = {
        "code": ["middleware/**"],
        "skill": ["skills/**"],
        "prompt": ["prompts/**"],
        "tool": ["tools/**", "tool_descriptions/**"],
        "config": ["agent.yaml"],
    }
    return {
        "diagnose": {
            "module": "corsi.algorithm.model_harness_rsi.operators.diagnose.component_rca",
            "name": "ComponentDiagnose",
            "config": {"policy": deepcopy(policy), "declarations": deepcopy(declarations)},
        },
        "optimize": {
            "module": "corsi.algorithm.model_harness_rsi.operators.optimize.component_rca",
            "name": "ComponentOptimize",
            "config": {
                "policy": deepcopy(policy),
                "declarations": deepcopy(declarations),
                "resource_validator": "corsi.harness.components:validate_agent",
            },
        },
        "filter": {
            "use": "jev_hook_live_guard",
            "config": {
                "require_jev_gate": True,
                "require_all_hooks_enabled": bool(require_all_hooks_enabled),
                "max_interface_mismatch_rate": 0.05,
                "max_mean_jev_latency_ms": 1500.0,
            },
        },
        "gate": {
            "module": "corsi.algorithm.model_harness_rsi.operators.gate.agent_gate",
            "name": "AgentGate",
            "config": {
                "require_strict_improvement": True,
                "minimum_retention": 0.95,
                "maximum_token_ratio": 1.5,
                "allow_recovered_incomplete_usage": bool(allow_recovered_incomplete_usage),
                **(
                    {
                        "gain_token_ratio_cap": float(gain_token_ratio_cap),
                        "gain_token_ratio_min_delta": 0.025 if gain_token_ratio_cap is not None else 0.05,
                        "leap_retention_min_gain": 0.15,
                    }
                    if gain_token_ratio_cap is not None
                    else {}
                ),
                **(
                    {
                        "pareto_tie_token_ratio": float(pareto_tie_token_ratio),
                        "pareto_tie_minimum_retention": 1.0,
                        "pareto_tie_only_after_model_promotion": True,
                    }
                    if enable_m_to_h_pareto_tie
                    else {}
                ),
            },
        },
    }


def _model_operator_configs(
    *,
    max_samples_per_round: int = 256,
    no_jev_baseline_path: str | None = None,
    disagreement_weight: int = 3,
    hard_failure_weight: int = 2,
    enable_cost_aware_rewards: bool = False,
    efficiency_reward_coef: float = 0.35,
    allow_recovered_incomplete_usage: bool = False,
    gain_token_ratio_cap: float | None = None,
    gain_token_ratio_min_delta: float = 0.05,
    maximum_token_ratio: float = 1.35,
) -> dict:
    return {
        "diagnose": {
            "use": "jev_slice_diagnoser",
            "config": {
                "enable_trace_bridge": True,
                "max_trace_bridge_samples": 160,
                "detect_overfit_warning": True,
                "min_slice_support": 2,
                "history_enabled": False,
                "merge_after_promoted_count": 2,
                "prefer_merge_method": "ties_merge",
                "no_jev_baseline_path": no_jev_baseline_path,
                "disagreement_weight": int(disagreement_weight),
                "hard_failure_weight": int(hard_failure_weight),
                "enable_cost_aware_rewards": bool(enable_cost_aware_rewards),
                "efficiency_reward_coef": float(efficiency_reward_coef),
            },
        },
        "optimize": {
            "use": "model_recipe_optimizer",
            "config": {
                "allow_weight_space_merge": True,
                "trace_bridge_fresh_ratio": 0.70,
                "max_synthesized_samples_per_round": 32,
                "max_samples_per_train_run": int(max_samples_per_round),
            },
        },
        "filter": {
            "use": "jev_prob_guard",
            "config": {
                "probe_task_count": 4,
                "prob_sum_tolerance": 0.005,
                "max_p95_latency_ms": 2000.0,
            },
        },
        "gate": {
            "module": "corsi.algorithm.model_harness_rsi.operators.gate.agent_gate",
            "name": "AgentGate",
            "config": {
                "require_strict_improvement": False,
                "minimum_retention": 0.95,
                "maximum_token_ratio": float(maximum_token_ratio),
                "allow_recovered_incomplete_usage": bool(allow_recovered_incomplete_usage),
                **(
                    {
                        "gain_token_ratio_cap": float(gain_token_ratio_cap),
                        "gain_token_ratio_min_delta": float(gain_token_ratio_min_delta),
                        "leap_retention_min_gain": 0.15,
                    }
                    if gain_token_ratio_cap is not None
                    else {}
                ),
            },
        },
    }


def build_recipes(
    work_dir: Path,
    *,
    benchmark_name: str,
    primary_manifest: Path,
    ood_manifest: Path | None,
    pool_dir: Path,
    jev_backend: str,
    trainer_engine: str,
    use_mock_benchmark: bool = False,
    seed: int = 42,
    max_samples_per_round: int = 256,
    strategy: str = "p1",
) -> dict[str, Path]:
    recipes_dir = work_dir / "recipes"
    recipes_dir.mkdir(parents=True, exist_ok=True)
    blob_dir = (work_dir / "shared_blobs").resolve()
    BlobStore(blob_dir)

    include = [
        "agent.yaml",
        "components.yaml",
        "prompts/**",
        "skills/**",
        "tools/**",
        "tool_descriptions/**",
        "runtime/**",
        "rails/**",
        "middleware/**",
        "model/checkpoint_ref.json",
        "recipe/data_mixture.yaml",
        "recipe/synthesis_requests.yaml",
        "recipe/train_stage.yaml",
        "recipe/inference_layout.yaml",
        "data_pool/pool_index_summary.json",
    ]

    target_block = {
        "source": str((work_dir / "workspace_seed").resolve()),
        "include": include,
        "exclude": ["**/*.safetensors", "**/*.bin", "**/__pycache__/**"],
        "adapter": {
            "module": "corsi.adapters.target.harness",
            "name": "HybridJevAgentTarget",
            "config": {
                "backend": "liteagent",
                "api_key_env": "OPENAI_API_KEY",
                "base_url_env": "OPENAI_BASE_URL",
                "model_env": "MODEL_NAME",
                "model_api": "chat_completions",
                "max_tokens": 16384,
                "max_turns": 12,
                "timeout": 300,
                "failure_policy": "score",
                "reasoning_effort": "high",
                "llm_max_retries": 2 if strategy == "p2" else 1,
                "enable_file_tools": True,
                "model_only_network": False,
                "trusted_model_gateway": False,
                "upstream_stream": False,
                "jev_backend": jev_backend,
                "blob_store_dir": str(blob_dir),
                "devices": [0],
                "dtype": "bfloat16",
                "release_vram_on_exit": True,
                "jev_timeout": 15.0,
            },
        },
    }

    trainer_block = {
        "module": "corsi.adapters.trainer.jev_trainer",
        "name": "JevDecisionTrainerAdapter",
        "config": {
            "blob_store_dir": str(blob_dir),
            "engine": trainer_engine,
            "data_pool_dir": str(pool_dir),
            "devices": [0],
            "precision": "bf16",
            "save_every_steps": 40,
            "keep_rejected_blobs_for_merge": 3,
        },
    }

    worker_block = {
        "client": {
            "module": "corsi.adapters.worker.client",
            "name": "AgentClient",
            "config": {
                "backend": "liteagent",
                "api_key_env": "OPENAI_API_KEY",
                "base_url_env": "OPENAI_BASE_URL",
                "model_env": "WORKER_MODEL_NAME",
                "model_api": "chat_completions",
                "max_tokens": 65536 if strategy in ("p1", "p2") else 32768,
                "max_turns": 1,
                "timeout": 600,
                "reasoning_effort": "medium" if strategy in ("p1", "p2") else "high",
                "llm_max_retries": 2 if strategy == "p2" else 1,
                "upstream_stream": False,
            },
        },
        "provider": "openai-compatible",
        "model_name": "environment-selected-agent",
    }

    if benchmark_name == "local_corpus_hotpotqa":
        eval_primary = {
            "primary_metric": "f1",
            "repetitions": 1,
            "execution_timeout": 420,
            "grading_timeout": 10,
            "total_timeout": 14400,
            "benchmark": {
                "module": "examples.jev_model_rsi.src.local_corpus_benchmark",
                "name": "LocalCorpusHotpotQA",
                "config": {"manifest": str(primary_manifest.resolve())},
            },
        }
    elif benchmark_name == "bfcl_v3_multi_turn":
        eval_primary = {
            "primary_metric": "f1",
            "repetitions": 1,
            "execution_timeout": 600,
            "grading_timeout": 15,
            "total_timeout": 14400,
            "benchmark": {
                "module": "examples.jev_model_rsi.src.bfcl_v3_benchmark",
                "name": "BfclV3MultiTurnBenchmark",
                "config": {"manifest": str(primary_manifest.resolve())},
            },
        }
    elif use_mock_benchmark:
        eval_primary = {
            "primary_metric": "f1",
            "repetitions": 1,
            "execution_timeout": 420,
            "grading_timeout": 10,
            "total_timeout": 7200,
            "benchmark": {
                "module": "examples.jev_model_rsi.src.offline_searchqa",
                "name": "OfflineSearchQABenchmark",
                "config": {
                    "train": str((primary_manifest.parent / "train.jsonl").resolve()),
                    "val": str((primary_manifest.parent / "val.jsonl").resolve()),
                    "test": str((primary_manifest.parent / "test.jsonl").resolve()),
                },
            },
        }
    else:
        eval_primary = {
            "primary_metric": "f1",
            "repetitions": 1,
            "execution_timeout": 420,
            "grading_timeout": 10,
            "total_timeout": 7200,
            "benchmark": {
                "module": "corsi.adapters.benchmark.searchqa.benchmark",
                "name": "SearchQA",
                "config": {"manifest": str(primary_manifest.resolve())},
            },
        }

    no_jev_train_baseline = (
        str((work_dir / "no_jev_train_baseline.json").resolve())
        if strategy in ("p1", "p2")
        else None
    )
    h_ops = _harness_operator_configs(
        compact_trace_evidence=(strategy in ("p1", "p2")),
        no_jev_baseline_path=no_jev_train_baseline,
        enable_m_to_h_pareto_tie=(strategy in ("p1", "p2")),
        pareto_tie_token_ratio=0.92 if strategy == "p2" else 0.85,
        allow_recovered_incomplete_usage=(strategy == "p2"),
        gain_token_ratio_cap=3.5 if strategy == "p2" else None,
        require_all_hooks_enabled=(strategy == "p2"),
    )
    m_ops = _model_operator_configs(
        max_samples_per_round=max_samples_per_round,
        no_jev_baseline_path=no_jev_train_baseline,
        enable_cost_aware_rewards=(strategy == "p2"),
        efficiency_reward_coef=0.15 if strategy == "p2" else 0.35,
        allow_recovered_incomplete_usage=(strategy == "p2"),
        gain_token_ratio_cap=3.5 if strategy == "p2" else None,
        gain_token_ratio_min_delta=0.025 if strategy == "p2" else 0.05,
        maximum_token_ratio=1.50 if strategy == "p2" else 1.35,
    )

    full_harness_editable = [
        "agent.yaml",
        "prompts/**",
        "skills/**",
        "middleware/**",
        "tools/**",
        "tool_descriptions/**",
    ]
    full_model_editable = [
        "model/checkpoint_ref.json",
        "recipe/data_mixture.yaml",
        "recipe/train_stage.yaml",
        "recipe/synthesis_requests.yaml",
        "recipe/inference_layout.yaml",
    ]
    base_readonly = ["components.yaml", "runtime/**", "rails/**", "data_pool/pool_index_summary.json"]
    base_no_access = ["datasets/**", "shared_blobs/**", "blobs/**", "**/.env"]

    common_loop = {
        "run_seed": seed,
        "stage_timeout": 3600,
        "stage_overrides": {"optimize": {"timeout": 3600}},
        "max_retries": 0,
        "total_timeout": 28800,
        "budget": {"gpu_hours_limit": 2.0},
    }

    # G0_NO_JEV: Naked LiteAgent without System-1 JEV gate
    g0_no_jev = {
        "name": "g0-no-jev-baseline",
        "target": deepcopy(target_block),
        "scope": {
            "editable": [],
            "readonly": full_harness_editable + full_model_editable + base_readonly,
            "no_access": base_no_access,
        },
        "orchestrator": {"use": "evaluation", "config": {}, "operators": {}},
        "evaluation": deepcopy(eval_primary),
        "loop": {**deepcopy(common_loop), "max_attempts": 0},
    }
    g0_no_jev["target"]["adapter"]["config"]["jev_backend"] = "none"

    # G0: Base 4B JEV + Seed Harness evaluation only
    g0 = {
        "name": "g0-seed-baseline",
        "target": deepcopy(target_block),
        "scope": {
            "editable": [],
            "readonly": full_harness_editable + full_model_editable + base_readonly,
            "no_access": base_no_access,
        },
        "orchestrator": {"use": "evaluation", "config": {}, "operators": {}},
        "evaluation": deepcopy(eval_primary),
        "loop": {**deepcopy(common_loop), "max_attempts": 0},
    }

    # G1: Only-H (Harness editable, Model frozen)
    g1 = {
        "name": "g1-only-h",
        "target": deepcopy(target_block),
        "worker": deepcopy(worker_block),
        "scope": {
            "editable": full_harness_editable,
            "readonly": full_model_editable + base_readonly,
            "no_access": base_no_access,
        },
        "orchestrator": {
            "use": "default",
            "config": {},
            "operators": {
                "select": {"use": "greedy_best"},
                "rollout": {
                    "module": "corsi.orchestration.operator.rollout.epoch_batch",
                    "name": "EpochBatchSampler",
                    "config": {"num_epochs": 1, "batch_size": 8, "seed": seed},
                },
                **deepcopy(h_ops),
            },
        },
        "evaluation": deepcopy(eval_primary),
        "loop": {**deepcopy(common_loop), "max_attempts": 6},
    }

    # G2: Only-M (Model editable, Harness frozen)
    g2 = {
        "name": "g2-only-m",
        "target": deepcopy(target_block),
        "trainer": deepcopy(trainer_block),
        "scope": {
            "editable": full_model_editable,
            "readonly": full_harness_editable + base_readonly,
            "no_access": base_no_access,
        },
        "orchestrator": {
            "use": "default",
            "config": {},
            "operators": {
                "select": {"use": "pareto_selector", "config": {"cost_metric": "tokens"}},
                "rollout": {"use": "full_or_random_sampler", "config": {}},
                **deepcopy(m_ops),
            },
        },
        "evaluation": deepcopy(eval_primary),
        "loop": {**deepcopy(common_loop), "max_attempts": 6},
    }

    stages_shared = [
        {
            "id": "stage_harness",
            "phase": "harness",
            "sub_orchestrator": "default",
            "loop": {"max_attempts": 2, "early_stop_stall": 2},
            "scope": {"editable": full_harness_editable},
            "operators": deepcopy(h_ops),
        },
        {
            "id": "stage_model",
            "phase": "model",
            "sub_orchestrator": "default",
            "loop": {"max_attempts": 1},
            "scope": {"editable": full_model_editable},
            "operators": deepcopy(m_ops),
        },
    ]

    # G3: Co-RSI Sequence (2H -> 1M x 2 rounds = 6 attempts)
    g3 = {
        "name": "g3-co-sequence",
        "target": deepcopy(target_block),
        "trainer": deepcopy(trainer_block),
        "worker": deepcopy(worker_block),
        "scope": {
            "editable": full_harness_editable + full_model_editable,
            "readonly": base_readonly,
            "no_access": base_no_access,
        },
        "orchestrator": {
            "use": "composite",
            "config": {
                "mode": "sequence",
                "outer_rounds": 2,
                "stages": deepcopy(stages_shared),
            },
            "operators": {
                "select": {"use": "greedy_best"},
                "rollout": {"use": "full_or_random_sampler", "config": {}},
                **deepcopy(h_ops),
            },
        },
        "evaluation": deepcopy(eval_primary),
        "loop": {**deepcopy(common_loop), "max_attempts": 6},
    }

    # G4: Co-RSI DAG (adaptive stall/ECE/TIMR transitions + M->H reverse pruning rounds)
    g4 = deepcopy(g3)
    g4["name"] = "g4-co-dag"
    if strategy in ("p1", "p2"):
        g4["loop"]["max_attempts"] = 8
    g4["orchestrator"]["config"] = {
        "mode": "dag",
        "outer_rounds": 4 if strategy in ("p1", "p2") else 3,
        "stages": deepcopy(stages_shared),
        "transitions": [
            {
                "from": "stage_harness",
                "to": "stage_model",
                "when": "stall_rounds >= 2 or jev_ece > 0.12 or timr_rate > 0.05 or completed",
            },
            {
                "from": "stage_model",
                "to": "stage_harness",
                "when": "completed",
            },
        ],
    }

    # G4_ROUTER: AdaptiveStageRouter driven by objective failure-attribution shares & hysteresis
    g4_router = deepcopy(g3)
    g4_router["name"] = "g4-agent-router"
    g4_router["loop"]["max_attempts"] = 12 if strategy == "p2" else 8
    g4_router["orchestrator"]["config"] = {
        "mode": "agent_router",
        "outer_rounds": 6 if strategy == "p2" else 4,
        "router": {
            "cooldown_steps": 1,
            "hysteresis_margin": 0.08,
            "min_model_visits": 1,
        },
        "stages": deepcopy(stages_shared),
    }

    # G3_SMOKE: 3-attempt fast verification (1H -> 1M -> 1H)
    g3_smoke = deepcopy(g3)
    g3_smoke["name"] = "g3-smoke-co-sequence"
    g3_smoke["loop"]["max_attempts"] = 3
    g3_smoke["orchestrator"]["config"] = {
        "mode": "sequence",
        "outer_rounds": 2,
        "stages": [
            {
                "id": "stage_harness",
                "phase": "harness",
                "sub_orchestrator": "default",
                "loop": {"max_attempts": 1},
                "scope": {"editable": full_harness_editable},
                "operators": deepcopy(h_ops),
            },
            {
                "id": "stage_model",
                "phase": "model",
                "sub_orchestrator": "default",
                "loop": {"max_attempts": 1},
                "scope": {"editable": full_model_editable},
                "operators": deepcopy(m_ops),
            },
        ],
    }

    out: dict[str, Path] = {}
    blob_stores: dict[str, str] = {}
    for key, data in (
        ("G0_NO_JEV", g0_no_jev),
        ("G0", g0),
        ("G1", g1),
        ("G2", g2),
        ("G3", g3),
        ("G3_SMOKE", g3_smoke),
        ("G4", g4),
        ("G4_ROUTER", g4_router),
    ):
        group_blob_dir = (work_dir / "blobs" / key.lower()).resolve()
        BlobStore(group_blob_dir)
        data["target"]["adapter"]["config"]["blob_store_dir"] = str(group_blob_dir)
        if isinstance(data.get("trainer"), dict) and isinstance(data["trainer"].get("config"), dict):
            data["trainer"]["config"]["blob_store_dir"] = str(group_blob_dir)
        blob_stores[key] = str(group_blob_dir)
        p = recipes_dir / f"{key.lower()}_{data['name']}.yaml"
        p.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        out[key] = p

    meta = {
        "strategy": strategy,
        "benchmark": benchmark_name,
        "primary_manifest": str(primary_manifest.resolve()),
        "hotpotqa_manifest": str(ood_manifest.resolve()) if ood_manifest else None,
        "workspace_seed": str((work_dir / "workspace_seed").resolve()),
        "blob_store_dir": str(blob_dir),
        "blob_stores": blob_stores,
        "jev_backend": jev_backend,
        "no_jev_train_baseline": no_jev_train_baseline,
        "recipes": {k: str(v.resolve()) for k, v in out.items()},
    }
    (work_dir / "ablation_manifest.json").write_text(
        json.dumps(meta, indent=2), encoding="utf-8"
    )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare M4 hybrid H<->M ablation workspace & recipes")
    parser.add_argument("--work-dir", default="./local_runs/hybrid_coevolution_m4")
    parser.add_argument(
        "--benchmark",
        default="local_corpus_hotpotqa",
        choices=("local_corpus_hotpotqa", "bfcl_v3_multi_turn", "searchqa"),
    )
    parser.add_argument("--base-model", default="./models/Qwen3.5-4B")
    parser.add_argument(
        "--pool-path",
        default="./datasets/train_pool.jsonl",
    )
    parser.add_argument(
        "--hotpotqa-splits-dir", type=Path,
        help="Directory containing the selected HotpotQA train.jsonl, val.jsonl and test.jsonl "
             "(default: <cache-root>/hotpotqa).",
    )
    parser.add_argument("--cache-root", default="./.cache/corsi")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--mock-datasets-for-validation", action="store_true")
    parser.add_argument("--validate-recipes", action="store_true")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-steps-per-round", type=int, default=40)
    parser.add_argument("--max-samples-per-round", type=int, default=256)
    parser.add_argument("--confidence-threshold", type=float, default=0.55)
    parser.add_argument("--disable-tool-gate", action="store_true")
    parser.add_argument(
        "--strategy",
        default="p1",
        choices=("p0", "p1", "p2"),
        help="Co-evolution strategy preset: p1 adds disagreement weighting & M->H pruning; p2 adds Cost-Aware RL & Val=32.",
    )
    parser.add_argument(
        "--val-count",
        type=int,
        default=None,
        help="Validation split size (defaults to 32 for p2, 16 for p0/p1).",
    )
    parser.add_argument(
        "--test-count",
        type=int,
        default=32,
        help="Test split size (defaults to 32; set 100 for high-confidence evaluation).",
    )
    parser.add_argument(
        "--jev-backend",
        default=None,
        help="Defaults to portable_jev when --mock-datasets-for-validation else piccolo_reference_engine",
    )
    parser.add_argument(
        "--trainer-engine",
        default=None,
        help="Defaults to portable_jev when --mock-datasets-for-validation else hf_qwen35_jev",
    )
    args = parser.parse_args()

    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    pool_path = Path(args.pool_path).resolve()
    if not pool_path.is_file() and args.mock_datasets_for_validation:
        pool_dir = work_dir / "mock_pool"
        pool_dir.mkdir(parents=True, exist_ok=True)
        pool_path = pool_dir / "train_pool.jsonl"
        rows = [
            {
                "sample_id": f"anchor-{i}",
                "category": "tier1_anchor",
                "prompt": f"Anchor calibration sample {i}: verify grounding.",
                "candidates": [
                    "accept: answer is verified and grounded in retrieved evidence",
                    "continue: evidence is incomplete or unverified, run another retrieval/check step",
                ],
                "gold_index": i % 2,
            }
            for i in range(12)
        ]
        pool_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        sample_count = len(rows)
    else:
        sample_count = (
            sum(1 for _ in pool_path.open("r", encoding="utf-8"))
            if pool_path.is_file()
            else 0
        )
        pool_dir = pool_path.parent

    enable_tool_gate = (
        False
        if args.disable_tool_gate
        else (args.benchmark in ("local_corpus_hotpotqa", "bfcl_v3_multi_turn"))
    )

    _build_workspace_seed(
        work_dir / "workspace_seed",
        base_model=args.base_model,
        pool_path=pool_path,
        pool_sample_count=sample_count,
        max_steps_per_round=args.max_steps_per_round,
        confidence_threshold=args.confidence_threshold,
        enable_tool_gate=enable_tool_gate,
        benchmark_name=args.benchmark,
    )

    val_count = int(args.val_count) if args.val_count is not None else (32 if args.strategy == "p2" else 16)
    test_count = int(args.test_count)
    cache_root = Path(args.cache_root).resolve()
    ood_manifest: Path | None = None
    if args.benchmark == "local_corpus_hotpotqa":
        dataset_dir = work_dir / "datasets" / "local_corpus_hotpotqa"
        if args.mock_datasets_for_validation:
            primary_manifest = prepare_mock_hotpotqa(dataset_dir)
        else:
            primary_manifest = prepare_local_corpus_hotpotqa(
                dataset_dir,
                splits_dir=args.hotpotqa_splits_dir,
                cache_root=cache_root,
                counts={"train": 32, "val": val_count, "test": test_count},
                seed=args.seed,
                offline=args.offline,
            )
    elif args.benchmark == "bfcl_v3_multi_turn":
        dataset_dir = work_dir / "datasets" / "bfcl_v3_multi_turn"
        if args.mock_datasets_for_validation:
            primary_manifest = prepare_mock_bfcl(dataset_dir)
        else:
            primary_manifest = prepare_bfcl_v3_multi_turn(
                dataset_dir,
                cache_root=cache_root,
                counts={"train": 32, "val": val_count, "test": test_count},
                seed=args.seed,
                offline=args.offline,
            )
    else:
        primary_manifest = (
            _prepare_mock_searchqa(work_dir)
            if args.mock_datasets_for_validation
            else _prepare_real_searchqa(
                work_dir,
                cache_root=cache_root,
                offline=args.offline,
                seed=args.seed,
                counts={"train": 32, "val": val_count, "test": test_count},
            )
        )

    jev_backend = args.jev_backend or (
        "portable_jev" if args.mock_datasets_for_validation else "piccolo_reference_engine"
    )
    trainer_engine = args.trainer_engine or (
        "portable_jev" if args.mock_datasets_for_validation else "hf_qwen35_jev"
    )

    recipes = build_recipes(
        work_dir,
        benchmark_name=args.benchmark,
        primary_manifest=primary_manifest,
        ood_manifest=ood_manifest,
        pool_dir=pool_dir,
        jev_backend=jev_backend,
        trainer_engine=trainer_engine,
        use_mock_benchmark=args.mock_datasets_for_validation,
        seed=args.seed,
        max_samples_per_round=args.max_samples_per_round,
        strategy=args.strategy,
    )

    if args.validate_recipes:
        for group, recipe_path in recipes.items():
            resolved = load_recipe(recipe_path, validation_timeout=60)
            print(f"[VALIDATED] {group}: {recipe_path} (name={resolved.config['name']})")
    else:
        for group, recipe_path in recipes.items():
            print(f"[GENERATED] {group}: {recipe_path}")


if __name__ == "__main__":
    main()
