import json
import os
import sys
from pathlib import Path

import yaml


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: render-configs.py <stage_dir>")
    stage = Path(sys.argv[1]).resolve()
    automationbench_python = os.environ.get("AUTOMATIONBENCH_PYTHON", "").strip()
    if not automationbench_python or not Path(automationbench_python).is_file():
        raise SystemExit(f"AUTOMATIONBENCH_PYTHON does not point to an executable file: {automationbench_python!r}")

    splits = json.loads((stage / "splits.json").read_text(encoding="utf-8"))
    members = splits["members"]

    solver_reasoning = os.environ.get("SOLVER_REASONING_EFFORT", "high").strip()
    improver_reasoning = os.environ.get("IMPROVER_REASONING_EFFORT", "max").strip()
    target_max_tokens = env_int("TARGET_MAX_TOKENS", 65536)
    target_max_retry_tokens = env_int("TARGET_MAX_RETRY_TOKENS", 131072)
    target_timeout = env_int("TARGET_TIMEOUT", 900)
    target_max_turns = env_int("TARGET_MAX_TURNS", 100)
    target_max_calls = env_int("TARGET_MAX_CALLS", 100)
    worker_max_tokens = env_int("WORKER_MAX_TOKENS", 131072)
    worker_timeout = env_int("WORKER_TIMEOUT", 1800)
    stage_timeout = env_int("STAGE_TIMEOUT", 2400)
    execution_timeout = env_int("EXECUTION_TIMEOUT", target_timeout + 20)
    token_limit = env_int("LOOP_TOKEN_LIMIT", 4_000_000_000)
    max_attempts = env_int("MAX_ATTEMPTS", 56)
    proposal_concurrency = env_int("PROPOSAL_CONCURRENCY", 12)
    digester_concurrency = env_int("DIGESTER_CONCURRENCY", 16)
    frontier_quota = env_int("FRONTIER_QUOTA", 30)
    compute_slots = env_int("COMPUTE_SLOTS", 30)
    target_limit = env_int("TARGET_LIMIT", 30)
    worker_limit = env_int("WORKER_LIMIT", 30)
    task_episodes = env_int("TASK_EPISODES", 4)
    blank_root_net_passes = env_int("BLANK_ROOT_NET_PASSES", 2)
    held_out_top_k = env_int("HELD_OUT_TOP_K", 5)
    held_out_episodes = env_int("HELD_OUT_EPISODES", 4)
    window_size = env_int("WINDOW_SIZE", compute_slots)
    frozen_test_reps = env_int("FROZEN_TEST_REPS", 4)
    proposer_max_iterations = env_int("PROPOSER_MAX_ITERATIONS", 60)
    proposer_warning_turns = env_int("PROPOSER_WARNING_TURNS", 5)
    max_research_calls = env_int("MAX_RESEARCH_CALLS", 12)
    research_max_iterations = env_int("RESEARCH_MAX_ITERATIONS", 20)
    research_warning_turns = env_int("RESEARCH_WARNING_TURNS", 3)
    max_transport_retries = env_int("MAX_TRANSPORT_RETRIES", 4)
    research_max_report_chars = env_int("RESEARCH_MAX_REPORT_CHARS", 64000)
    research_max_briefing_chars = env_int("RESEARCH_MAX_BRIEFING_CHARS", 1_500_000)

    runtime_cfg = {
        "model_api": "chat_completions",
        "max_tokens": target_max_tokens,
        "max_turns": target_max_turns,
        "max_calls": target_max_calls,
        "timeout": target_timeout,
        "failure_policy": "score",
        "llm_max_retries": 2,
        "upstream_stream": False,
        "reasoning_effort": solver_reasoning,
        "max_retry_tokens": target_max_retry_tokens,
    }
    quotas = {
        "search": {"frontier": frontier_quota},
        "compute": {"slots": compute_slots},
        "model": {"target_limit": target_limit, "worker_limit": worker_limit},
    }

    experiment = {
        "name": "automationbench-wallace-28-12-30-full-cluster",
        "target": {
            "kind": "agent",
            "backend": "liteagent",
            "resources": "resources-full",
            "system_prompt": "Complete the requested workflow through the AutomationBench simulator tools.",
            "runtime": runtime_cfg,
        },
        "orchestrator": {
            "use": "wallace",
            "config": {
                "gap": {
                    "task_episodes": task_episodes,
                    "strictness": 0.8,
                    "first_checkpoint": 0.25,
                    "triage_tolerance": 0.5,
                },
                "sampling": {
                    "promise": 0.0,
                    "climb": 0.5,
                    "focus_split": 3.0,
                    "max_focus_tasks": 5,
                },
                "placement": {
                    "require_gain": False,
                    "blank_root_net_passes": blank_root_net_passes,
                    "blank_root_loss_budget": None,
                },
                "proposal_concurrency": proposal_concurrency,
                "digester_concurrency": digester_concurrency,
                "episode_budget": 0,
                "stall_draw_limit": 0,
                "window_size": window_size,
                "held_out_top_k": held_out_top_k,
                "held_out_episodes": held_out_episodes,
                "held_out_training_weight": 0.25,
                "search_tree_chars": 72000,
                "surface_history_nodes": None,
            },
            "operators": {
                "select": {
                    "use": "wallace_wrs_selector",
                    "config": {},
                },
                "diagnose": {
                    "use": "wallace_digester",
                    "config": {
                        "layout": "auto",
                        "log_rules": [],
                        "digester_concurrency": digester_concurrency,
                        "digester_summary_chars": 36000,
                        "max_transport_retries": max_transport_retries,
                    },
                },
                "optimize": {
                    "use": "wallace_agent_proposer",
                    "config": {
                        "history_enabled": True,
                        "history_max_queries": 3072,
                        "history_max_chars": 1_500_000,
                        "surfaces": ["prompt_section", "skill", "tool", "rail"],
                        "layout": "auto",
                        "resource_policy": "code",
                        "max_iterations": proposer_max_iterations,
                        "warning_turns": proposer_warning_turns,
                        "max_research_calls": max_research_calls,
                        "max_item_chars": 72000,
                        "max_skill_chars": 240000,
                        "max_prompt_chars": 3_000_000,
                        "random_seed": 0,
                        "research_max_iterations": research_max_iterations,
                        "research_warning_turns": research_warning_turns,
                        "research_max_report_chars": research_max_report_chars,
                        "research_max_briefing_chars": research_max_briefing_chars,
                        "max_transport_retries": max_transport_retries,
                    },
                },
                "filter": {
                    "use": "wallace_package_guard",
                    "config": {
                        "layout": "auto",
                        "resource_policy": "code",
                    },
                },
            },
        },
        "loop": {
            "max_attempts": max_attempts,
            "run_seed": 42,
            "stage_timeout": stage_timeout,
            "max_retries": 2,
            "budget": {"token_limit": token_limit},
            "total_timeout": 172800,
            "scheduling": {"quotas": quotas},
        },
        "evaluation": {
            "benchmark": {
                "use": "automationbench",
                "config": {
                    "automationbench_python": automationbench_python,
                    "members": members,
                },
            },
            "repetitions": 1,
            "execution_timeout": execution_timeout,
            "grading_timeout": 120,
            "recovery": {"max_retries": 2},
            "total_timeout": 21600,
        },
        "worker": {
            "backend": "liteagent",
            "model_env": "WORKER_MODEL_NAME",
            "max_turns": 1,
            "max_tokens": worker_max_tokens,
            "timeout": worker_timeout,
            "model_api": "chat_completions",
            "llm_max_retries": 2,
            "upstream_stream": False,
            "reasoning_effort": improver_reasoning,
        },
        "scope": {
            "editable": ["prompt", "skill", "tool", "code", "config"],
            "no_access": [
                "runtime/**",
                "sub_agents/**",
                "tools/files.py",
                "tools/shell.py",
                "tools/web.py",
                "rails/skills.py",
                "rails/subagents.py",
                "rails/jev_gate.py",
                "middleware/**",
            ],
        },
    }

    (stage / "experiment-final.yaml").write_text(
        yaml.safe_dump(experiment, sort_keys=False), encoding="utf-8"
    )

    test_base = {
        "name": "automationbench-cluster-test-shard",
        "target": {
            "kind": "agent",
            "backend": "liteagent",
            "resources": "resources-full",
            "system_prompt": "Complete the requested workflow through the AutomationBench simulator tools.",
            "runtime": runtime_cfg,
        },
        "orchestrator": {"use": "evaluation", "operators": {}},
        "loop": {
            "max_attempts": 0,
            "run_seed": 42,
            "stage_timeout": stage_timeout,
            "max_retries": 2,
            "budget": {"token_limit": token_limit},
            "total_timeout": 172800,
            "scheduling": {"quotas": quotas},
        },
        "evaluation": {
            "benchmark": {
                "use": "automationbench",
                "config": {
                    "automationbench_python": automationbench_python,
                    "members": {"test": sorted(members["test"])},
                },
            },
            "repetitions": 1,
            "execution_timeout": execution_timeout,
            "grading_timeout": 120,
            "recovery": {"max_retries": 2},
            "total_timeout": 21600,
        },
    }
    (stage / "test-base.yaml").write_text(
        yaml.safe_dump(test_base, sort_keys=False), encoding="utf-8"
    )

    print(
        f"Rendered experiment-final.yaml and test-base.yaml in {stage} "
        f"(attempts={max_attempts}, window={window_size}, task_episodes={task_episodes}, "
        f"blank_root_net_passes={blank_root_net_passes}, held_out_top_k={held_out_top_k}, "
        f"held_out_episodes={held_out_episodes}, frozen_test_reps={frozen_test_reps}, "
        f"proposer_iters={proposer_max_iterations}, research_calls={max_research_calls}, "
        f"research_iters={research_max_iterations}, proposals={proposal_concurrency}, "
        f"digesters={digester_concurrency}, slots={compute_slots}, "
        f"target_max_tokens={target_max_tokens}, worker_max_tokens={worker_max_tokens}, "
        f"target_timeout={target_timeout}, worker_timeout={worker_timeout}, stage_timeout={stage_timeout}, "
        f"max_turns={target_max_turns}, token_limit={token_limit}, "
        f"solver_reasoning={solver_reasoning}, improver_reasoning={improver_reasoning})"
    )


if __name__ == "__main__":
    main()
