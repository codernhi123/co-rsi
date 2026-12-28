# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit and contract tests for PersonaMemBenchmark and PersonaMemTarget."""

import json

import pytest

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.adapters.benchmark.hybrid.benchmark import HybridBenchmark
from corsi.adapters.benchmark.judge.checks import EvaluationPlan, digest
from corsi.adapters.benchmark.judge.reward_batch import freeze_batch, prepare_batch
from corsi.adapters.benchmark.personamem.benchmark import PersonaMemBenchmark
from corsi.adapters.target.personamem import NUDGE_PROMPT, PersonaMemTarget
from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.evaluation.evaluator import _execution_result, _validate_execution_artifacts
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot
from tests.acceptance.hybrid_reward.manifest_helpers import build_auto_resolutions


def _sample_dataset(tmp_path):
    dataset = {
        "source": "synthetic-unit-test",
        "tasks": [
            {
                "id": "pm2-u1",
                "group": "1",
                "split": "train",
                "history": [
                    {
                        "role": "user",
                        "content": "I tried matcha smoothies last spring and loved them.",
                        "secret_tag": "leak",
                    },
                    {"role": "assistant", "content": "Nice! Matcha is great with oat milk."},
                    {"role": "user", "content": "Actually forget matcha, I switched to roasted hojicha tea daily."},
                    {"role": "assistant", "content": "Noted, roasted hojicha has lower caffeine."},
                ],
                "question": "Which tea should I stock up on for my morning routine?",
                "choices": {
                    "A": "Ceremonial matcha powder for smoothies.",
                    "B": "Earl Grey black tea bags.",
                    "C": "Roasted hojicha loose-leaf tea.",
                    "D": "Peppermint herbal infusion.",
                },
                "answer": "C",
            },
            {
                "id": "pm2-u2",
                "group": "2",
                "split": "dev",
                "history": [
                    {"role": "user", "content": "My knees hurt on asphalt so I only swim laps indoors now."},
                    {"role": "assistant", "content": "Indoor lap swimming is very joint-friendly."},
                ],
                "question": "What cardio workout fits my routine best?",
                "choices": {
                    "A": "Road marathon intervals.",
                    "B": "Indoor lap swimming.",
                    "C": "Outdoor trail sprinting.",
                    "D": "Box jump plyometrics.",
                },
                "answer": "B",
            },
        ],
    }
    path = tmp_path / "personamem-unit.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    return path


def test_public_private_isolation_and_zero_answer_leakage(tmp_path):
    ds_path = _sample_dataset(tmp_path)
    cfg = PersonaMemBenchmark.resolve_config({"dataset_path": str(ds_path)}, base_dir=tmp_path)
    prep_ctx = PreparationContext(tmp_path, "pm-run", "prep-1", None)
    prepared = PersonaMemBenchmark.prepare(cfg, prep_ctx)

    assert [t["split"] for t in prepared["tasks"]] == ["train", "val"]
    for t_rec in prepared["tasks"]:
        pub = t_rec["public_input"]
        assert set(pub) == {"task_id", "question", "choices"}
        assert "answer" not in pub

    assert len(prepared["public_artifacts"]) == 1
    assert len(prepared["private_artifacts"]) == 1
    pub_hist_bytes = (tmp_path / prepared["public_artifacts"][0]["path"]).read_bytes()
    assert b"secret_tag" not in pub_hist_bytes
    assert b'"answer"' not in pub_hist_bytes

    scoring_ctx = ScoringContext(prepared, cfg, directory=tmp_path, run_id="pm-run", root_id="root")
    bench = PersonaMemBenchmark.create(prepared, scoring_ctx)
    train_task = Task(**prepared["tasks"][0])
    val_task = Task(**prepared["tasks"][1])

    wrong_res = {
        "task_id": train_task.task_id,
        "content_id": train_task.content_id,
        "repetition": 0,
        "output": {"submitted_choice": "A"},
    }
    graded_wrong = bench.grade(train_task, wrong_res, timeout=10)
    assert graded_wrong["scores"]["reward"] == 0.0
    assert graded_wrong["public_feedback"] == {"submitted_choice": "A", "passed": False}
    assert "C" not in json.dumps(graded_wrong["public_feedback"])

    right_val = {
        "task_id": val_task.task_id,
        "content_id": val_task.content_id,
        "repetition": 0,
        "output": {"submitted_choice": "B"},
    }
    graded_val = bench.grade(val_task, right_val, timeout=10)
    assert graded_val["scores"]["reward"] == 1.0
    assert "public_feedback" not in graded_val

    with pytest.raises(AdapterError, match="identity"):
        bench.grade(val_task, dict(right_val, content_id="tampered"), timeout=10)


def test_target_bm25_read_gate_nudge_and_omitted_default_temperature(tmp_path, monkeypatch):
    ds_path = _sample_dataset(tmp_path)
    cfg = PersonaMemBenchmark.resolve_config({"dataset_path": str(ds_path)}, base_dir=tmp_path)
    prepared = PersonaMemBenchmark.prepare(cfg, PreparationContext(tmp_path, "pm-run", "prep-1", None))
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "pm-test"))
    snap = store.save(build_snapshot({"policy.md": FileState(b"Search all options, read turns, then submit.")}))

    monkeypatch.setenv("PM_TEST_BASE", "http://127.0.0.1:19999/v1")
    monkeypatch.setenv("PM_TEST_KEY", "unit-key")

    sent_payloads = []
    # Scripted 5-turn rollout exercising:
    # 1) search_history -> BM25 hits
    # 2) submit_answer BEFORE reading -> rejected with tool error (episode continues!)
    # 3) read_history with out-of-bounds turn -> tool error (episode continues!)
    # 4) prose-only assistant turn -> triggers NUDGE_PROMPT
    # 5) read_history valid turn 2 + neighbors=1, then submit_answer("C", [2]) -> succeeds!
    scripted_replies = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc1",
                    "type": "function",
                    "function": {
                        "name": "search_history",
                        "arguments": json.dumps({"queries": ["matcha", "hojicha tea"]}),
                    },
                }
            ],
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc2",
                    "type": "function",
                    "function": {
                        "name": "submit_answer",
                        "arguments": json.dumps({"choice": "C", "evidence_turn_ids": [2], "reason": "unread attempt"}),
                    },
                }
            ],
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc3",
                    "type": "function",
                    "function": {"name": "read_history", "arguments": json.dumps({"turn_ids": [99], "neighbors": 0})},
                }
            ],
        },
        {"content": "Let me think without calling a tool."},
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc4",
                    "type": "function",
                    "function": {"name": "read_history", "arguments": json.dumps({"turn_ids": [2], "neighbors": 1})},
                }
            ],
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc5",
                    "type": "function",
                    "function": {
                        "name": "submit_answer",
                        "arguments": json.dumps(
                            {"choice": "C", "evidence_turn_ids": [2], "reason": "Switched to hojicha."}
                        ),
                    },
                }
            ],
        },
    ]

    def fake_post(base_url, api_key, body_bytes, req_timeout):
        _ = (base_url, api_key, req_timeout)
        body = json.loads(body_bytes.decode("utf-8"))
        sent_payloads.append(body)
        reply = scripted_replies[len(sent_payloads) - 1]
        return {
            "choices": [{"message": reply, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 25, "prompt_tokens_details": {"cached_tokens": 20}},
        }

    runtime = {
        "directory": str(tmp_path),
        "run_id": "pm-run",
        "conditions": prepared["conditions"]["execution"],
    }
    t_cfg = PersonaMemTarget.normalize_config(
        {
            "model": "gemini-3.8-flash",
            "base_url_env": "PM_TEST_BASE",
            "api_key_env": "PM_TEST_KEY",
            "temperature": None,
        },
        base_dir=tmp_path,
    )
    target = PersonaMemTarget(t_cfg, runtime, post_fn=fake_post)
    train_task = Task(**prepared["tasks"][0])
    result = target.execute(snap.snapshot_id, train_task, timeout=60)

    assert len(sent_payloads) == 6
    assert all("temperature" not in p for p in sent_payloads)
    assert any(m.get("role") == "user" and m.get("content") == NUDGE_PROMPT for m in sent_payloads[4]["messages"])
    assert result["output"]["termination"] == "completed"
    assert result["output"]["submitted_choice"] == "C"
    assert result["output"]["calls"] == 6
    assert result["output"]["read_turns_count"] == 3  # turns 1, 2, 3 from center=2, neighbors=1
    assert result["token_usage"]["complete"] is True
    assert result["token_usage"]["call_count"] == 6
    assert result["token_usage"]["usage"]["input_tokens"] == 600
    assert result["token_usage"]["usage"]["output_tokens"] == 150
    assert result["token_usage"]["usage"]["cache_read_tokens"] == 120

    error_events = [e for e in result["trace"] if e.get("is_error")]
    assert len(error_events) == 2
    assert "Read the cited evidence" in error_events[0]["content"]
    assert "Unread turn IDs: [2]" in error_events[0]["content"]
    assert "outside this history" in error_events[1]["content"]
    read_tool_evs = [
        json.loads(e["content"])
        for e in result["trace"]
        if e.get("role") == "tool" and e.get("tool") == "read_history" and not e.get("is_error")
    ]
    assert read_tool_evs[0]["read_turn_ids"] == [1, 2, 3]
    assert read_tool_evs[0]["omitted_turn_ids"] == []


def test_configured_and_hybrid_benchmark_composition_with_personamem(tmp_path, monkeypatch):
    ds_path = _sample_dataset(tmp_path)
    native_ref = {
        "module": "corsi.adapters.benchmark.personamem.benchmark",
        "name": "PersonaMemBenchmark",
        "config": {"dataset_path": str(ds_path)},
    }
    prep_native = PersonaMemBenchmark.prepare(
        PersonaMemBenchmark.resolve_config(native_ref["config"], base_dir=tmp_path),
        PreparationContext(tmp_path / "nat_prep", "r0", "p0", None),
    )

    tasks_arg, matches_arg = [], {}
    ev_sources = [
        {
            "id": "pm_events",
            "source": "artifact",
            "name": "pm_events",
            "format": "json",
            "selector": {"path": [0, "content"]},
            "public": True,
        }
    ]
    for t in prep_native["tasks"]:
        tid, sp = t["task_id"], t["split"]
        p_cfg = EvaluationPlan.create(
            {
                "task_id": tid,
                "requirements": "Must inspect question.",
                "checks": [
                    {
                        "id": "has_q",
                        "source": "Must inspect question.",
                        "method": "contains",
                        "evidence": ["pm_events"],
                        "required": True,
                        "weight": 1,
                        "params": {"text": "question"},
                        "feedback": sp == "train",
                    }
                ],
            }
        ).config
        tasks_arg.append({"task_id": tid, "split": sp})
        matches_arg[tid] = {
            "row": {"plan": p_cfg, "split": sp, "evidence": ev_sources, "references": {}},
            "cards": {"c": digest("v")},
        }

    batch = prepare_batch(tasks_arg, matches_arg)
    confirmed = freeze_batch(
        batch, expected_id=batch["batch_id"], reviewer="unit", resolutions=build_auto_resolutions(batch["draft"])
    )
    manifest_path = tmp_path / "pm_manifest.json"
    manifest_path.write_text(json.dumps(confirmed), encoding="utf-8")

    # 1) ConfiguredBenchmark(native_input=PersonaMemBenchmark)
    self_dir = tmp_path / "self_run"
    self_cfg = ConfiguredBenchmark.resolve_config(
        {"manifest": str(manifest_path), "native_input": native_ref},
        base_dir=tmp_path,
    )
    self_prep = ConfiguredBenchmark.prepare(self_cfg, PreparationContext(self_dir, "r-self", "p-self", None))
    assert "histories" in self_prep["conditions"]["execution"]

    # 2) HybridBenchmark(native=PersonaMemBenchmark, checks=manifest)
    hyb_dir = tmp_path / "hyb_run"
    hyb_cfg = HybridBenchmark.resolve_config(
        {
            "native": native_ref,
            "checks": {"manifest": str(manifest_path)},
            "native_requirements": {"reward": 1.0},
            "preserve_native_input": True,
        },
        base_dir=tmp_path,
    )
    hyb_prep = HybridBenchmark.prepare(hyb_cfg, PreparationContext(hyb_dir, "r-hyb", "p-hyb", None))
    store = SnapshotStore(hyb_dir, FileRules(lambda _: True, "hyb-pm"))
    snap = store.save(build_snapshot({"policy.md": FileState(b"Read turn 0 and submit B.")}))

    monkeypatch.setenv("PM_HYB_BASE", "http://127.0.0.1:19999/v1")
    monkeypatch.setenv("PM_HYB_KEY", "k")
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-hyb-1")

    replies = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {"name": "read_history", "arguments": '{"turn_ids":[0],"neighbors":0}'},
                }
            ],
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "2",
                    "type": "function",
                    "function": {
                        "name": "submit_answer",
                        "arguments": '{"choice":"B","evidence_turn_ids":[0],"reason":"swim"}',
                    },
                }
            ],
        },
    ]
    idx_box = {"i": 0}

    def post_stub(*_a):
        r = replies[idx_box["i"]]
        idx_box["i"] += 1
        return {
            "choices": [{"message": r, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        }

    t_cfg = PersonaMemTarget.normalize_config(
        {"base_url_env": "PM_HYB_BASE", "api_key_env": "PM_HYB_KEY"}, base_dir=tmp_path
    )
    target = PersonaMemTarget(
        t_cfg,
        {"directory": str(hyb_dir), "run_id": "r-hyb", "conditions": hyb_prep["conditions"]["execution"]},
        post_fn=post_stub,
    )
    val_task = Task(**hyb_prep["tasks"][1])
    exec_res = target.execute(snap.snapshot_id, val_task, timeout=30)
    assert exec_res["elapsed"] >= 0.0
    assert "answer" not in exec_res
    scoring = _execution_result(exec_res, val_task, snap.snapshot_id, target)
    assert scoring["payload"]["submitted_choice"] == "B"
    _validate_execution_artifacts(hyb_dir, scoring["artifacts"])
    hyb_scorer = HybridBenchmark.create(
        hyb_prep,
        ScoringContext(hyb_prep, hyb_cfg, directory=hyb_dir, run_id="r-hyb", root_id=snap.snapshot_id),
    )
    graded = hyb_scorer.grade(val_task, scoring, timeout=30)
    assert graded["scores"]["native.reward"] == 1.0
    assert graded["scores"]["checks.quality_lower_bound"] == 1.0
    assert graded["scores"]["effective_hybrid_progress"] == 1.0


def test_light_policy_filter_enforces_size_cap_leak_guard_and_task_function_binding():
    from corsi.contracts.models import ScopeView
    from corsi.orchestration.operator.filter.task_function import TaskFunctionFilter
    from corsi.substrate.storage.snapshot_store import actual_diff
    from tests.acceptance.hybrid_reward.policy_filter import light_policy_filter, normalize_light_policy_filter

    cfg = TaskFunctionFilter.normalize_config(
        {
            "function": {
                "module": "tests.acceptance.hybrid_reward.policy_filter",
                "name": "light_policy_filter",
                "normalize_parameters": "normalize_light_policy_filter",
            },
            "parameters": {"max_chars": 300},
        },
        base_dir=None,
    )
    filt = TaskFunctionFilter(**cfg)
    assert normalize_light_policy_filter({"max_chars": 300}, base_dir=None)["max_chars"] == 300

    p_snap = build_snapshot({"policy.md": FileState(b"Seed policy.")})
    ok_snap = build_snapshot({"policy.md": FileState(b"Concise BM25 and read_turn_ids checklist.")}, parent=p_snap)
    bloat_snap = build_snapshot({"policy.md": FileState(b"x" * 301)}, parent=p_snap)
    leak_snap = build_snapshot({"policy.md": FileState(b"Special rule for pm2-3714.")}, parent=p_snap)

    class _DummyCtx:
        history = ()

    rollout = {"conditions": {"grader": "test"}}
    p_view = ScopeView(p_snap.snapshot_id, {"policy.md": p_snap.files["policy.md"].content})
    ok_view = ScopeView(ok_snap.snapshot_id, {"policy.md": ok_snap.files["policy.md"].content})
    bloat_view = ScopeView(bloat_snap.snapshot_id, {"policy.md": bloat_snap.files["policy.md"].content})
    leak_view = ScopeView(leak_snap.snapshot_id, {"policy.md": leak_snap.files["policy.md"].content})

    d_ok = filt.check(p_view, ok_view, actual_diff(p_snap.files, ok_snap.files), rollout, _DummyCtx())
    assert d_ok.accepted is True

    d_bloat = filt.check(p_view, bloat_view, actual_diff(p_snap.files, bloat_snap.files), rollout, _DummyCtx())
    assert d_bloat.accepted is False and "exceeds light-harness cap" in d_bloat.reason

    d_leak = filt.check(p_view, leak_view, actual_diff(p_snap.files, leak_snap.files), rollout, _DummyCtx())
    assert d_leak.accepted is False and "leaked task identifier" in d_leak.reason
    assert light_policy_filter is not None


@pytest.mark.parametrize("unsafe_path", ["/etc/hosts", "../secret.md", "../../.env", "sub/../escape.md"])
def test_personamem_policy_normalize_rejects_traversal_paths(tmp_path, unsafe_path):
    with pytest.raises(ValueError, match="Invalid relative file path"):
        PersonaMemTarget.normalize_config({"policy_file": unsafe_path}, base_dir=tmp_path)


@pytest.mark.parametrize("unsafe_path", ["/etc/hosts", "../../secret.md"])
def test_personamem_policy_read_rejects_traversal_paths(tmp_path, unsafe_path):
    store = SnapshotStore(tmp_path / "run_sec", FileRules(lambda _: True, "sec"))
    snap = store.save(build_snapshot({"policy.md": FileState(b"Safe policy.")}))
    valid_cfg = PersonaMemTarget.normalize_config({}, base_dir=tmp_path)
    bypassed_target = PersonaMemTarget(
        dict(valid_cfg, policy_file=unsafe_path),
        {"directory": str(tmp_path / "run_sec"), "run_id": "r-sec", "conditions": {}},
    )
    with pytest.raises(AdapterError, match="Invalid PersonaMem policy file"):
        bypassed_target._read_policy(snap.snapshot_id)


def test_personamem_policy_path_traversal_guard_and_single_prepare_threads(tmp_path, monkeypatch):
    from tests.acceptance.hybrid_reward.prepare_personamem_ablation import write_mock_personamem_dataset
    from tests.acceptance.hybrid_reward.run_personamem_ablation import (
        EvalResources,
        SplitEvalSpec,
        evaluate_repeated_split,
    )

    ds_path = write_mock_personamem_dataset(tmp_path / "study/assets/mock.json")
    yard_dir = tmp_path / "study/eval_3x/yardstick"
    yard_dir.mkdir(parents=True, exist_ok=True)
    yard_store = SnapshotStore(yard_dir, FileRules(lambda _: True, "pm2-yard"))
    root_snap = yard_store.save(build_snapshot({"policy.md": FileState(b"Read turn 0 and submit A.")}))

    prep_calls = []
    orig_prepare = PersonaMemBenchmark.prepare

    def counted_prepare(cfg, ctx):
        prep_calls.append(ctx.execution_id)
        return orig_prepare(cfg, ctx)

    def stub_execute(self, snapshot_id, task, *, timeout):
        _ = (self, snapshot_id, task, timeout)
        return {
            "status": "completed",
            "output": {"submitted_choice": "A", "calls": 2},
            "trace": [],
            "artifacts": [],
            "result_artifacts": {},
            "token_usage": {
                "provider": "openai_compat",
                "model": "m",
                "granularity": "aggregate",
                "usage": {"input_tokens": 10, "output_tokens": 5, "cache_write_tokens": 0},
                "complete": True,
                "call_count": 1,
            },
            "elapsed": 0.01,
        }

    monkeypatch.setattr(PersonaMemBenchmark, "prepare", counted_prepare)
    monkeypatch.setattr(PersonaMemTarget, "execute", stub_execute)

    res = EvalResources(
        work_dir=tmp_path / "study",
        dataset_path=ds_path,
        dataset_sha="0" * 64,
        manifest_sha="0" * 64,
        manifest_rows={},
        root_id=root_snap.snapshot_id,
        student_cfg={"base_url_env": "OPENAI_BASE_URL", "api_key_env": "OPENAI_API_KEY"},
        judge_client=None,
        judge_model="none",
        parallelism=4,
    )
    spec = SplitEvalSpec(
        snapshot_id=root_snap.snapshot_id,
        policy_sha="a" * 64,
        split_label="test_4",
        task_ids=("pm2-13", "pm2-14"),
        repetitions=3,
        need_judge=False,
    )
    summary = evaluate_repeated_split(spec, res)
    assert summary["total_trials"] == 6 and summary["total_passes"] == 6
    assert len(prep_calls) == 1
