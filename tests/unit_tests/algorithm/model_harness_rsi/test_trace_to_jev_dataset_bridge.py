from __future__ import annotations

from corsi.algorithm.model_harness_rsi.model_data import (
    TraceToJevDatasetBridge,
    extract_decision_records_from_rollout,
    mix_trace_and_anchor_pool,
)
from corsi.substrate.storage.decontaminate import DecontaminationGuard


def test_trace_to_jev_dataset_bridge_mixes_70_30_and_decontaminates():
    rollout = {
        "snapshot_id": "snap-h1-abcdef123456",
        "items": [
            {
                "task_id": "train-0",
                "status": "graded",
                "scores": {"correct": 0.0, "f1": 0.0},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {
                                "task_prompt": "Who founded the parent company of Acme Labs?",
                                "answer": "unverified_draft_guess",
                                "trace": [
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "event": "jev_gate_decision",
                                            "hook": "before_final",
                                            "prompt": (
                                                "[Hook: before_final]\n"
                                                "Question: Who founded the parent company of Acme Labs?"
                                            ),
                                            "candidates": ["accept: grounded", "continue: unverified"],
                                            "predicted_index": 0,
                                        },
                                    }
                                ],
                            }
                        },
                    }
                ],
            },
            {
                "task_id": "train-1",
                "status": "graded",
                "scores": {"correct": 1.0, "f1": 1.0},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {
                                "task_prompt": "What is the capital of France?",
                                "answer": "<answer>Paris</answer>",
                                "trace": [
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "event": "jev_gate_decision",
                                            "hook": "before_final",
                                            "prompt": "[Hook: before_final]\nQuestion: What is the capital of France?",
                                            "candidates": ["accept: grounded", "continue: unverified"],
                                            "predicted_index": 0,
                                        },
                                    }
                                ],
                            }
                        },
                    }
                ],
            },
            {
                "task_id": "train-leak",
                "status": "graded",
                "scores": {"correct": 0.0},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {
                                "task_prompt": (
                                    "Sealed test question copied verbatim from val split to test 13-gram blocking"
                                ),
                                "answer": "wrong",
                                "trace": [],
                            }
                        },
                    }
                ],
            },
        ],
    }

    extracted = extract_decision_records_from_rollout(rollout)
    assert len(extracted) == 3
    # Failing item where JEV predicted 0 (accept) is counterfactually inverted to 1 (continue)!
    assert extracted[0]["gold_index"] == 1
    assert extracted[0]["label_type"] == "soft"
    # Passing item where JEV predicted 0 (accept) is reinforced as 0!
    assert extracted[1]["gold_index"] == 0
    assert extracted[1]["label_type"] == "hard"

    anchors = [
        {
            "sample_id": f"anchor-{i}",
            "category": "tier1_anchor",
            "prompt": f"Anchor calibration example {i}: verify tool call grounding.",
            "candidates": ["accept: grounded", "continue: unverified"],
            "gold_index": i % 2,
        }
        for i in range(10)
    ]

    guard = DecontaminationGuard.from_texts(
        ["Sealed test question copied verbatim from val split to test 13-gram blocking"],
        ngram_size=6,
    )
    bridge = TraceToJevDatasetBridge(fresh_ratio=0.70, decontamination_guard=guard)
    dataset, stats = bridge.build_dataset(
        rollout_report=rollout,
        anchor_records=anchors,
        max_total=10,
        seed_key="m2-bridge-test",
    )
    assert stats["decontaminated_dropped"] == 1
    assert stats["fresh_selected"] == 2
    assert stats["anchor_selected"] == 1
    assert 0.60 <= stats["actual_fresh_ratio"] <= 0.75
    assert all("Sealed test question" not in row["prompt"] for row in dataset)


def test_trace_bridge_disagreement_weighting_and_trajectory_after_tool_labels():
    rollout = {
        "snapshot_id": "snap-p1-0001",
        "items": [
            {
                "task_id": "train-ok",
                "status": "graded",
                "scores": {"exact_match": 1.0, "f1": 1.0},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {
                                "task_prompt": "Who founded X?",
                                "answer": "<answer>Alice</answer>",
                                "trace": [
                                    {"type": "tool_call", "args": {"command": "grep Alice"}, "result": "doc1"},
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "kind": "jev_gate_decision",
                                            "hook": "after_tool",
                                            "prompt": "After hop 1",
                                            "candidates": ["sufficient", "need_more_hops"],
                                            "predicted_index": 1,
                                        },
                                    },
                                    {"type": "tool_call", "args": {"command": "cat doc2"}, "result": "Alice founded X"},
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "kind": "jev_gate_decision",
                                            "hook": "after_tool",
                                            "prompt": "After hop 2",
                                            "candidates": ["sufficient", "need_more_hops"],
                                            "predicted_index": 1,
                                        },
                                    },
                                ],
                            }
                        },
                    }
                ],
            },
            {
                "task_id": "train-disagree",
                "status": "graded",
                "scores": {"exact_match": 0.0, "f1": 0.67},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {
                                "task_prompt": "Is X a game?",
                                "answer": "<answer>Yes, X is a game.</answer>",
                                "trace": [
                                    {"type": "tool_call", "args": {"command": "grep X"}, "result": "X is a game"},
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "kind": "jev_gate_decision",
                                            "hook": "after_tool",
                                            "prompt": "After disagreement hop",
                                            "candidates": ["sufficient", "need_more_hops"],
                                            "predicted_index": 1,
                                        },
                                    },
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "kind": "jev_gate_decision",
                                            "hook": "before_final",
                                            "prompt": "Before final disagreement",
                                            "candidates": ["accept", "continue"],
                                            "predicted_index": 1,
                                        },
                                    },
                                ],
                            }
                        },
                    }
                ],
            },
        ],
    }

    extracted = extract_decision_records_from_rollout(
        rollout, no_jev_solved_ids={"train-disagree"}, disagreement_weight=3
    )
    assert len(extracted) == 4
    # First hop on train-ok needed another tool call -> 1; final hop -> 0 (sufficient!)
    assert extracted[0]["gold_index"] == 1
    assert extracted[1]["gold_index"] == 0
    # Disagreement near-miss task: after_tool need_more_hops -> 0, before_final continue -> 0, weight=3
    assert extracted[2]["gold_index"] == 0
    assert extracted[3]["gold_index"] == 0
    assert extracted[2]["disagreement"] is True
    assert extracted[2]["sample_weight"] == 3

    mixed, stats = mix_trace_and_anchor_pool(fresh_records=extracted, anchor_records=[], fresh_ratio=1.0, max_total=64)
    assert stats["disagreement_fresh_count"] == 2
    prio_copies = [r for r in mixed if r.get("origin_task_id") == "train-disagree"]
    assert len(prio_copies) == 6  # 2 disagreement decisions * weight 3
