# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Harness^2 configuration, surface validation, library store, operators, and recipe."""

from __future__ import annotations

import json
from concurrent.futures import CancelledError
from types import MappingProxyType, SimpleNamespace

import pytest
import yaml

from corsi.checkpoint.contracts import IncompatibleCheckpoint
from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.recipe import normalize_recipe
from corsi.run.experiment import plan_experiment
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.process.supervision import ExecutionUncertain
from library.algorithms.harness2 import orchestrator as h2_orchestrator
from library.algorithms.harness2 import prompt_templates
from library.algorithms.harness2.checkpoint import CHECKPOINT
from library.algorithms.harness2.config import normalize_config, prepare, validate_loop
from library.algorithms.harness2.library_store import (
    add_library_entry,
    assign_anonymous_ids,
    build_task_stream,
    create_initial_state,
    extract_label_free_rollout,
    has_valid_experience,
    render_library_context,
    render_library_index,
)
from library.algorithms.harness2.operators.diagnose.harness2_improver import (
    Harness2Improver,
    _parse_edit_response,
    _parse_reflect_response,
    _parse_select_response,
)
from library.algorithms.harness2.operators.optimize.harness2_editor import Harness2Editor
from library.algorithms.harness2.sessions import (
    _drain_pending,
    _materialize_and_validate,
    finish_no_change,
    run_blind_selection,
    run_edit_stage_batch,
    run_rollout_batch,
)
from library.algorithms.harness2.surface import (
    _path_is_editable,
    autotrigger_missing_skills,
    build_unified_diff,
    check_text_for_grader_verdicts,
    component_inventory,
    normalize_rel_path,
    tree_diversity,
    validate_candidate_tree,
)
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def _task(task_id: str, split: str = "train", domain: str | None = None):
    public_input = {"question": f"Solve {task_id}"}
    if domain is not None:
        public_input["domain"] = domain
    return SimpleNamespace(task_id=task_id, split=split, public_input=public_input)


def test_normalize_config_aliases_defaults_and_rejections():
    cfg = normalize_config({"recursion_mode": "agg", "k": 3, "mode": "online"})
    assert cfg["recursion_mode"] == "parallel"
    assert cfg["k"] == 3
    assert cfg["mode"] == "online"

    cfg_seq = normalize_config({"recursion_mode": "seq"})
    assert cfg_seq["recursion_mode"] == "sequential"

    with pytest.raises(ValueError, match="recursion_mode"):
        normalize_config({"recursion_mode": "invalid"})
    with pytest.raises(ValueError, match="mode must be one of"):
        normalize_config({"mode": "batch"})
    with pytest.raises(ValueError, match="k"):
        normalize_config({"k": 0})
    with pytest.raises(ValueError, match="enable_library"):
        normalize_config({"enable_library": "yes"})
    with pytest.raises(ValueError, match="stage_attempts"):
        normalize_config({"stage_attempts": 0})


def test_validate_loop_checks_parallel_worker_quotas():
    validate_loop({"propose_workers": 1, "rollout_workers": 1}, {})
    with pytest.raises(ValueError, match="loop.scheduling capacity"):
        validate_loop(
            {"propose_workers": 3, "rollout_workers": 1},
            {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}},
        )
    with pytest.raises(ValueError, match="loop.scheduling capacity"):
        validate_loop(
            {"propose_workers": 2, "rollout_workers": 4},
            {"scheduling": {"quotas": {"search": {"frontier": 4}, "compute": {"slots": 2}}}},
        )
    validate_loop(
        {"propose_workers": 2, "rollout_workers": 3},
        {"scheduling": {"quotas": {"search": {"frontier": 4}, "compute": {"slots": 3}}}},
    )


def test_prepare_checks_required_splits_for_offline_and_online():
    train_only = [_task("t1", "train"), _task("t2", "train")]
    both = [*train_only, _task("v1", "val")]

    with pytest.raises(ValueError, match="Train"):
        prepare({}, operators={}, tasks=[_task("v1", "val")])
    with pytest.raises(ValueError, match="Validation"):
        prepare({"mode": "offline"}, operators={}, tasks=train_only)

    norm_online, ident_online, ok_online = prepare({"mode": "online"}, operators={}, tasks=train_only)
    assert ok_online is True and norm_online["mode"] == "online" and "search" in ident_online

    norm_off, _, ok_off = prepare({"mode": "offline"}, operators={}, tasks=both)
    assert ok_off is True and norm_off["mode"] == "offline"


def test_surface_validation_autotrigger_diff_diversity_and_grader_tripwire():
    base = {
        "prompts/system.md": "Base instructions.\n",
        "tools/helper.py": "def run():\n    return 1\n",
    }
    with_skill = dict(
        base,
        **{
            "skills/reconcile/SKILL.md": "---\nname: reconcile\ndescription: Reconcile tabular sources.\n---\nSteps.\n"
        },
    )
    # Without trigger line, validation fails
    errs = validate_candidate_tree(base, with_skill, normalize_config({}))
    assert any("not named in always-on instructions" in err for err in errs)

    # Autotrigger repairs missing trigger line
    extra, repaired = autotrigger_missing_skills(with_skill, list(with_skill.keys()))
    assert repaired == ["reconcile"]
    repaired_tree = dict(with_skill, **extra)
    assert validate_candidate_tree(base, repaired_tree, normalize_config({})) == []

    # Broken Python syntax rejected
    bad_py = dict(base, **{"tools/helper.py": "def broken(:\n    pass\n"})
    py_errs = validate_candidate_tree(base, bad_py, normalize_config({}))
    assert any("does not compile" in err for err in py_errs)

    # Missing referenced script rejected (both scripts/ and tools/)
    bad_ref = dict(base, **{"prompts/system.md": "Run python scripts/missing_check.py first.\n"})
    ref_errs = validate_candidate_tree(base, bad_ref, normalize_config({}))
    assert any("missing_check.py" in err for err in ref_errs)

    bad_tool_ref = dict(base, **{"prompts/system.md": "Run python3 tools/missing_tool.py first.\n"})
    tool_ref_errs = validate_candidate_tree(base, bad_tool_ref, normalize_config({}))
    assert any("missing_tool.py" in err for err in tool_ref_errs)

    # Removing an existing skill trigger from always-on prose rejected even if SKILL.md is untouched
    dropped_trigger = dict(repaired_tree, **{"prompts/system.md": "Base instructions without trigger.\n"})
    drop_errs = validate_candidate_tree(repaired_tree, dropped_trigger, normalize_config({}))
    assert any("removed always-on trigger" in err and "reconcile" in err for err in drop_errs)

    # Bad hooks.json rejected (unknown event AND missing top-level 'hooks' key)
    bad_hooks = dict(base, **{"hook.json": json.dumps({"hooks": {"UnknownEvent": []}})})
    hook_errs = validate_candidate_tree(base, bad_hooks, normalize_config({}))
    assert any("unknown hook event" in err for err in hook_errs)

    missing_hooks_key = dict(base, **{"hook.json": json.dumps({"events": []})})
    missing_hooks_errs = validate_candidate_tree(base, missing_hooks_key, normalize_config({}))
    assert any("missing required top-level 'hooks'" in err for err in missing_hooks_errs)

    # Grader verdict marker rejected
    leak_tree = dict(base, **{"prompts/system.md": 'Check "pass_rate" from grader.\n'})
    leak_errs = validate_candidate_tree(base, leak_tree, normalize_config({}))
    assert any("grader-verdict marker" in err for err in leak_errs)

    # Optional Jinja brace check
    brace_tree = dict(base, **{"prompts/system.md": "Use {{ variable }} here.\n"})
    assert validate_candidate_tree(base, brace_tree, normalize_config({"forbid_template_braces": False})) == []
    brace_errs = validate_candidate_tree(base, brace_tree, normalize_config({"forbid_template_braces": True}))
    assert any("Jinja brace" in err for err in brace_errs)

    # Unified diff, inventory, and diversity
    diff_text = build_unified_diff(base, repaired_tree, from_label="base", to_label="cand1")
    assert "reconcile" in diff_text
    assert "1 skills" in component_inventory(repaired_tree)
    div = tree_diversity({"a": base, "b": repaired_tree})
    assert div["n"] == 2 and div["n_distinct"] == 2 and 0.0 < div["mean_line_jaccard"] < 1.0


def test_library_store_stream_order_anonymization_and_label_free_sanitization():
    tasks = [
        _task("t1", "train", "code"),
        _task("t2", "train", "code"),
        _task("t3", "train", "web"),
        _task("v1", "val", "code"),
    ]
    s1 = build_task_stream(tasks, domain_field="domain", seed=42, shuffle=True)
    s2 = build_task_stream(tasks, domain_field="domain", seed=42, shuffle=True)
    assert s1 == s2
    assert len(s1) == 3

    anon1 = assign_anonymous_ids(["agg1", "agg2", "agg3"], task_id="t1", k=3, recursion_mode="parallel")
    anon2 = assign_anonymous_ids(["agg1", "agg2", "agg3"], task_id="t1", k=3, recursion_mode="parallel")
    assert anon1 == anon2
    assert set(anon1.keys()) == {"A", "B", "C"}
    assert set(anon1.values()) == {"agg1", "agg2", "agg3"}

    # Strict label-free & S-05 sanitization: grade calls, scores, public_feedback, and execution_artifacts stripped
    report = {
        "split": "train",
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "scores": {"f1": 0.1234, "exact_match": 0.0},
                "public_feedback": {"verdict": "WRONG_SECRET_ANSWER", "execution_artifacts": {"x": "LEAK"}},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {
                                "task_prompt": "What is 2+2?",
                                "answer": "4",
                                "trace": [{"type": "message", "message": {"role": "assistant", "content": "4"}}],
                            }
                        },
                    },
                    {
                        "stage": "grade",
                        "error": "GRADE_PRIVATE_DIAGNOSTIC_LEAK",
                        "failure_facts": {"expected": "SECRET_GOLD"},
                    },
                ],
            }
        ],
    }
    view = extract_label_free_rollout(report, label="base1", task_id="t1")
    serialized = json.dumps(view)
    assert view["delivered"] is True
    assert view["deliverable"] == "4"
    assert "0.1234" not in serialized
    assert "WRONG_SECRET_ANSWER" not in serialized
    assert "GRADE_PRIVATE_DIAGNOSTIC_LEAK" not in serialized
    assert "SECRET_GOLD" not in serialized
    assert "LEAK" not in serialized

    # Library add requires non-empty cue, lesson, evidence
    state = create_initial_state(root_snapshot_id="s0")
    assert has_valid_experience({}) is False
    assert add_library_entry(state, "code", task_id="t1", snapshot_id="s1", label="agg1", why="ok", experience={}, inventory="inv") is False
    added = add_library_entry(
        state,
        "code",
        task_id="t1",
        snapshot_id="s1",
        label="agg1",
        why="clearer output",
        experience={"cue": "parsing CSV", "lesson": "add validation script", "evidence": "inv1 fixed format", "confidence": "high"},
        inventory="1 scripts; 20 always-on chars",
    )
    assert added is True
    idx_md = render_library_index(state["libraries"]["code"], "code")
    assert "parsing CSV" in idx_md
    ctx_md = render_library_context(
        state["libraries"]["code"],
        domain="code",
        snapshot_reader=lambda _sid: {"prompts/system.md": b"Improved prompt.\n"},
        editable_paths=["prompts/system.md"],
    )
    assert "Improved prompt." in ctx_md
    saved = CHECKPOINT.dump(state)
    assert "s0" in saved.snapshots and "s1" in saved.snapshots


def test_improver_parsers_and_editor_apply_and_autotrigger():
    edit_res = _parse_edit_response(
        "<notes>Fixed tool error in base1.</notes>\n"
        '```json\n{"keep_base": false, "summary": "Add skill", "writes": {"skills/s1/SKILL.md": "---\\nname: s1\\ndescription: demo\\n---\\nbody"}, "deletes": []}\n```'
    )
    assert edit_res["keep_base"] is False
    assert "skills/s1/SKILL.md" in edit_res["writes"]

    keep_res = _parse_edit_response("<notes>KEEP_BASE — no consistent defect.</notes>")
    assert keep_res["keep_base"] is True

    sel_ok = _parse_select_response("<why>A matches schema.</why>\n```choice\nA\n```", {"A", "B"})
    assert sel_ok["ok"] is True and sel_ok["chosen_id"] == "A"
    sel_bad = _parse_select_response("<why>C</why>\n```choice\nC\n```", {"A", "B"})
    assert sel_bad["ok"] is False

    ref_ok = _parse_reflect_response(
        "<edits>\ncomponent: prompts/system.md\ncandidates: inv1\nverdict: helped\n</edits>\n"
        "<experience>\ncue: multi-file reconciliation\nlesson: verify totals in guardrails.md\nevidence: inv1 fixed mismatch\nconfidence: high\n</experience>"
    )
    assert ref_ok["no_entry"] is False
    assert ref_ok["experience"]["cue"] == "multi-file reconciliation"

    ref_none = _parse_reflect_response("<edits>component: a\nverdict: confounded</edits>\nNO_ENTRY")
    assert ref_none["no_entry"] is True and ref_none["experience"] == {}

    # Harness2Editor applies structured writes + autotrigger without calling model
    written: dict[str, str] = {}
    recorded: list[tuple[str, dict]] = []

    class _FakeCandidate:
        _files = {"prompts/system.md": b"Base prompt.\n"}

        @classmethod
        def list_paths(cls) -> tuple[str, ...]:
            return tuple(sorted(cls._files))

        @classmethod
        def read_bytes(cls, path: str) -> bytes:
            return cls._files[path]

        @staticmethod
        def write_bytes(path: str, content: bytes) -> None:
            written[path] = content.decode("utf-8")

        @staticmethod
        def delete(path: str) -> None:
            written.pop(path, None)

    editor = Harness2Editor(objective="test")
    diag = DiagnosisReport(parent_snapshot_id="s0", summary="add skill", plan=json.dumps(edit_res))
    ctx = SimpleNamespace(
        model=None,
        record=lambda name, payload: recorded.append((name, payload)),
        inputs={
            "harness2_editor": {
                "autotrigger_skills": True,
                "editable_paths": ["prompts/system.md", "skills/s1/SKILL.md"],
                "always_on_max_chars": 24000,
            }
        },
    )
    editor.optimize(_FakeCandidate(), diag, ctx)
    assert "skills/s1/SKILL.md" in written
    assert "prompts/system.md" in written and "`s1`" in written["prompts/system.md"]

    # Improver rejects grader verdict markers in context
    improver = Harness2Improver(max_evidence_chars=12000)
    bad_ctx = SimpleNamespace(
        model=None,
        ask=lambda _p: "",
        record=lambda _n, _p: None,
        inputs={
            "harness2_session": {
                "mode": "propose",
                "task_id": "t1",
                "task_prompt": 'Do not leak "pass_rate" here.',
                "forbid_grader_verdicts": True,
            }
        },
    )
    with pytest.raises(ValueError, match="grader-verdict marker"):
        improver.diagnose(SimpleNamespace(files={}), {}, bad_ctx)


def test_searchqa_harness2_example_loads_and_normalizes(tmp_path):
    example_path = PROJECT / "examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-harness2.yaml"
    assert example_path.is_file()
    raw = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    assert "scope_limit" not in raw
    planned = plan_experiment(example_path, tmp_path / "plan")
    assert "seed" not in planned["recipe"]["orchestrator"]["config"]
    resolved = normalize_recipe(planned["recipe"], base_dir=tmp_path / "plan", components=False)
    assert resolved.config["orchestrator"]["use"] == "harness2"


def test_review_regressions_library_new_files_scope_rules_fallback_and_no_change():
    # 1. path_filter preserves newly created editable skills while excluding readonly files
    state = create_initial_state(root_snapshot_id="s0")
    add_library_entry(
        state,
        "office",
        task_id="t1",
        snapshot_id="s1",
        label="agg1",
        why="reconcile skill helped",
        experience={"cue": "table check", "lesson": "use reconcile skill", "evidence": "agg1 verified"},
        inventory="1 skills; 40 always-on chars",
    )
    ctx_md = render_library_context(
        state["libraries"]["office"],
        domain="office",
        snapshot_reader=lambda _sid: {
            "prompts/system.md": b"Prompt.\n",
            "skills/reconcile/SKILL.md": b"---\nname: reconcile\ndescription: demo\n---\nNew skill body.\n",
            "readonly/spec.md": b"READONLY_SHOULD_NOT_SHOW\n",
        },
        path_filter=lambda rel: rel.startswith(("prompts/", "skills/")),
    )
    assert "skills/reconcile/SKILL.md" in ctx_md
    assert "New skill body." in ctx_md
    assert "READONLY_SHOULD_NOT_SHOW" not in ctx_md

    # 2. Prompt exposes Editable Scope Rules and sequential parent_label diff heading
    sys_p, user_p = prompt_templates.build_propose_prompt(
        {
            "dim": "DOM",
            "task_id": "t2",
            "task_prompt": "Solve task",
            "harness_files": {"prompts/system.md": "Base.\n"},
            "editable_paths": ["prompts/system.md"],
            "editable_patterns": ["prompts/**", "skills/**"],
            "history_pool": [{"label": "inv2", "dim": "INV", "parent_label": "c1", "diff": "+line"}],
        }
    )
    assert "create new files matching the Editable Scope Rules" in sys_p
    assert "Editable Scope Rules" in user_p and "`skills/**`" in user_p
    assert "**Diff vs `c1`:**" in user_p

    # 3. Final attempt with natural-language plan (mode='llm_edit') reaches optimize fallback
    called: list[str] = []
    finished: list[tuple[str, str]] = []

    class _FakeRuntime:
        operators = SimpleNamespace(optimize="opt_op", filter="flt_op")

        @staticmethod
        def record_candidate(*_args, **_kwargs):
            return None

        @staticmethod
        def terminal(_att):
            return None

        @staticmethod
        def parent(_att):
            return None

        @staticmethod
        def register_parent(att, parent):
            called.append(f"register:{att}:{parent}")

        @staticmethod
        def validation_report(_snap):
            return {"evaluation_id": "baseline"}

        @staticmethod
        def finish_attempt(att, status, _reason, **_kw):
            finished.append((att, status))

        @staticmethod
        def fail(att, _reason, **_kw):
            finished.append((att, "failed"))

        @staticmethod
        def call(op, **_kw):
            called.append(f"call:{op}")
            return {"snapshot_id": None}

    rt = _FakeRuntime()
    nl_plan = _parse_edit_response("Improve prompts/system.md to check arithmetic totals before answering.")
    assert nl_plan["mode"] == "llm_edit" and nl_plan["parse_error"]
    diag = DiagnosisReport(parent_snapshot_id="s0", summary="nl plan", plan=json.dumps(nl_plan))
    entry = {
        "attempt": "attempt-0-inv1-a1",
        "label": "inv1",
        "dim": "INV",
        "parent_label": "base",
        "parent_snap": "s0",
        "before_files": {"prompts/system.md": "Base.\n"},
        "ctx": SimpleNamespace(),
    }
    # Attempt 1 of 2 retries parse_error cleanly with no_change
    out1, err1 = _materialize_and_validate(
        rt,
        entry=entry,
        diagnosis=diag,
        config=normalize_config({}),
        base_report={},
        base_eval_id=None,
        reference_eval_ids=(),
        attempt_idx=1,
        max_attempts=2,
    )
    assert out1 is None and err1
    assert finished[-1] == ("attempt-0-inv1-a1", "no_change")

    # Attempt 2 of 2 delegates natural-language plan to optimize (LLMPatchMutator fallback)
    entry2 = dict(entry, attempt="attempt-0-inv1-a2")
    out2, err2 = _materialize_and_validate(
        rt,
        entry=entry2,
        diagnosis=diag,
        config=normalize_config({}),
        base_report={},
        base_eval_id=None,
        reference_eval_ids=(),
        attempt_idx=2,
        max_attempts=2,
    )
    assert err2 is None and out2 is not None
    assert "call:opt_op" in called

    # 4. Control attempt closes cleanly with no_change when parent has validation report
    finish_no_change(rt, "attempt-0-reflect", "s0", "Harness2 experience reflection")
    assert finished[-1] == ("attempt-0-reflect", "no_change")

    # 5. Operator implementation_dependencies include surface helpers
    assert check_text_for_grader_verdicts in Harness2Improver.implementation_dependencies
    assert autotrigger_missing_skills in Harness2Editor.implementation_dependencies


def test_alignment_audit_regressions_p0_p1_p2():
    # P0 #1: Empty delivered pool in blind selection must NOT adopt final_labels[0]
    empty_sel = run_blind_selection(
        runtime=SimpleNamespace(),
        step=0,
        task_id="t1",
        task_prompt="Solve",
        recursion_mode="parallel",
        k=2,
        final_labels=["agg1", "agg2"],
        rollouts={
            "agg1": {"view": {"delivered": False, "deliverable": "", "ok": False, "trace": ""}},
            "agg2": {"view": {"delivered": False, "deliverable": "", "ok": False, "trace": ""}},
        },
        config=normalize_config({}),
        anchor_snapshot="s0",
        anchor_report={},
        anchor_eval_id=None,
    )
    assert empty_sel["ok"] is False
    assert empty_sel["chosen_label"] == ""
    assert empty_sel["fallback"] is False

    # P0 #2: Multi-<edits> reflector output merges all blocks without silent truncation
    multi_edits = _parse_reflect_response(
        "<edits>\ncomponent: prompts/system.md\ncandidates: dom1\nverdict: confounded\n</edits>\n\n"
        "<edits>\ncomponent: skills/main/SKILL.md\ncandidates: dom1, agg1\nverdict: helped\n</edits>\n\n"
        "<experience>\ncue: short answer tasks\nlesson: tighten skills/main/SKILL.md\nevidence: dom1 fixed gloss\nconfidence: high\n</experience>"
    )
    assert multi_edits["no_entry"] is False
    assert "prompts/system.md" in multi_edits["edits"]
    assert "skills/main/SKILL.md" in multi_edits["edits"]

    # P0 #3 & P1 #5: Prompt fidelity for Propose, Compose (checkpoint snapshots), Select, and Reflect (base/adopted files)
    sys_prop, _ = prompt_templates.build_propose_prompt(
        {
            "dim": "INV",
            "k": 3,
            "index": 1,
            "task_id": "t1",
            "task_prompt": "Solve",
            "forbid_template_braces": True,
            "has_library": True,
        }
    )
    assert "Claude-Code hook schema" in sys_prop
    assert "NO TEMPLATE BRACES IN ALWAYS-ON TEXT" in sys_prop
    assert "Deliverable Shape Belongs to the Request" in sys_prop
    assert "workspace fact:" in sys_prop

    sys_comp, user_comp = prompt_templates.build_compose_prompt(
        {
            "recursion_mode": "sequential",
            "k": 3,
            "index": 2,
            "round_t": 2,
            "task_id": "t1",
            "task_prompt": "Solve",
            "checkpoint_snapshots": [{"label": "c1", "files": {"prompts/system.md": "Checkpoint 1 prompt.\n"}}],
        }
    )
    assert "1/3" in sys_comp and "2/3 base rollouts" in sys_comp
    assert "Prior Checkpoint Files" in user_comp and "Checkpoint 1 prompt." in user_comp

    sys_sel, _ = prompt_templates.build_select_prompt({"task_id": "t1", "task_prompt": "Solve", "candidates": {"A": {"artifact": "x"}, "B": {"artifact": "y"}}})
    assert "CONFORMANCE" in sys_sel and "exact field, column, or section" in sys_sel

    sys_ref, user_ref = prompt_templates.build_reflect_prompt(
        {
            "task_id": "t1",
            "task_prompt": "Solve",
            "chosen_label": "agg1",
            "base_harness_files": {"prompts/system.md": "Base.\n"},
            "adopted_harness_files": {"prompts/system.md": "Adopted.\n"},
            "editable_paths": ["prompts/system.md"],
        }
    )
    assert "repeat these five lines" in sys_ref
    assert "Base Harness Files" in user_ref and "Adopted Harness Files" in user_ref

    # Harness2Editor must honor autotrigger_skills even when ctx.inputs is frozen MappingProxyType
    frozen_written: dict[str, str] = {}

    class _FrozenCandidate:
        _files = {"prompts/system.md": b"Base prompt.\n"}

        @classmethod
        def list_paths(cls) -> tuple[str, ...]:
            return tuple(sorted(cls._files))

        @classmethod
        def read_bytes(cls, path: str) -> bytes:
            return cls._files[path]

        @staticmethod
        def write_bytes(path: str, content: bytes) -> None:
            frozen_written[path] = content.decode("utf-8")

        @staticmethod
        def delete(path: str) -> None:
            frozen_written.pop(path, None)

    frozen_plan = {
        "mode": "apply_edits",
        "keep_base": False,
        "writes": {
            "skills/s2/SKILL.md": "---\nname: s2\ndescription: frozen mapping check\n---\nbody\n",
        },
        "deletes": ["nonexistent/file.md"],
    }
    frozen_ctx = SimpleNamespace(
        model=None,
        record=None,
        inputs=MappingProxyType(
            {
                "harness2_editor": MappingProxyType(
                    {
                        "autotrigger_skills": True,
                        "editable_paths": ["prompts/system.md"],
                        "editable_patterns": ["prompts/**", "skills/**"],
                        "always_on_max_chars": 24000,
                    }
                )
            }
        ),
    )
    Harness2Editor(objective="test").optimize(
        _FrozenCandidate(),
        DiagnosisReport(parent_snapshot_id="s0", summary="add s2", plan=json.dumps(frozen_plan)),
        frozen_ctx,
    )
    assert "skills/s2/SKILL.md" in frozen_written
    assert "`s2`" in frozen_written["prompts/system.md"]

    # finish_no_change uses require_parent_evaluation=False when supported, else falls back cleanly to fail(...)
    unval_finished: list[tuple[str, str, bool | None]] = []

    class _OnlineRuntime:
        @staticmethod
        def record_candidate(*_args, **_kwargs):
            return None

        @staticmethod
        def terminal(_att):
            return None

        @staticmethod
        def validation_report(_snap):
            raise InvalidEvaluationResult("no val in online mode")

        @staticmethod
        def finish_attempt(att, status, _reason, **kw):
            unval_finished.append((att, status, kw.get("require_parent_evaluation")))

        @staticmethod
        def fail(att, reason, **_kw):
            unval_finished.append((att, reason, None))

    finish_no_change(_OnlineRuntime(), "attempt-0-reflect", "s0", "online reflection")
    assert unval_finished == [("attempt-0-reflect", "no_change", False)]

    legacy_finished: list[tuple[str, str]] = []

    class _LegacyOnlineRuntime(_OnlineRuntime):
        @staticmethod
        def finish_attempt(_att, _status, _reason, **_kw):
            raise TypeError("legacy finish_attempt does not accept require_parent_evaluation")

        @staticmethod
        def fail(att, reason, **_kw):
            legacy_finished.append((att, reason))

    finish_no_change(_LegacyOnlineRuntime(), "attempt-0-reflect", "s0", "online reflection")
    assert legacy_finished == [("attempt-0-reflect", "no_change: online reflection")]

    # P1 #6: Surface validation regressions (deleted script ref, missing name/mode, 10 Codex hooks, off-surface paths, autotrigger patterns)
    cfg = normalize_config({})
    base_with_script = {
        "prompts/system.md": "Run python scripts/check.py before finishing.\n",
        "scripts/check.py": "print('ok')\n",
    }
    deleted_script = {"prompts/system.md": base_with_script["prompts/system.md"]}
    del_errs = validate_candidate_tree(base_with_script, deleted_script, cfg)
    assert any("scripts/check.py" in err for err in del_errs)

    missing_name_skill = {
        "prompts/system.md": "Load `demo` skill.\n",
        "skills/demo/SKILL.md": "---\ndescription: demo workflow\n---\nbody\n",
    }
    assert any("name: demo" in err for err in validate_candidate_tree({"prompts/system.md": "Base\n"}, missing_name_skill, cfg))

    codex_skill = {
        "AGENTS.md": "Base.\n",
        ".agents/skills/demo/SKILL.md": "---\ndescription: demo workflow\n---\nbody\n",
    }
    codex_extra, codex_repaired = autotrigger_missing_skills(codex_skill, ["AGENTS.md"])
    assert codex_repaired == ["demo"]
    assert ".agents/skills/demo/SKILL.md" in codex_extra["AGENTS.md"]
    assert validate_candidate_tree({"AGENTS.md": "Base.\n"}, {**codex_skill, **codex_extra}, cfg) == []

    # Autotrigger can target newly created editable guardrails.md via editable_patterns
    new_guardrail = {
        "guardrails.md": "# Guardrails\n",
        "skills/s1/SKILL.md": "---\nname: s1\ndescription: check tables\n---\nsteps\n",
    }
    extra_g, rep_g = autotrigger_missing_skills(new_guardrail, [], editable_patterns=["*.md", "skills/**"])
    assert rep_g == ["s1"] and "guardrails.md" in extra_g

    # Subagent mode: subagent required in OpenCode layout, optional in Codex layout
    oc_sub = {"systemprompt.md": "Base\n", "sub_agents/reader/AGENT.md": "---\ndescription: read docs\n---\nbody\n"}
    assert any("mode: subagent" in err for err in validate_candidate_tree({"systemprompt.md": "Base\n"}, oc_sub, cfg))
    cx_sub = {"AGENTS.md": "Base\n", "sub_agents/reader/AGENT.md": "---\ndescription: read docs\n---\nbody\n"}
    assert validate_candidate_tree({"AGENTS.md": "Base\n"}, cx_sub, cfg) == []

    # Codex 10 hook events accepted (e.g. PermissionRequest, PreCompact, UserPromptSubmit)
    cx_hooks = {
        "AGENTS.md": "Base\n",
        ".codex/hooks.json": json.dumps(
            {
                "hooks": {
                    "PermissionRequest": [{"hooks": [{"type": "command", "command": "echo ok"}]}],
                    "PreCompact": [{"hooks": [{"type": "command", "command": "echo ok"}]}],
                    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo ok"}]}],
                }
            }
        ),
    }
    assert validate_candidate_tree({"AGENTS.md": "Base\n"}, cx_hooks, cfg) == []

    # Off-surface loose python file in skill dir & uppercase skill dir rejected
    off_surface = {
        "prompts/system.md": "Base\n",
        "skills/demo/loose.py": "x = 1\n",
        "skills/BadName/SKILL.md": "---\nname: BadName\ndescription: x\n---\nbody\n",
    }
    off_errs = validate_candidate_tree({"prompts/system.md": "Base\n"}, off_surface, cfg)
    assert any("off the editable surface" in err for err in off_errs)
    assert any("lowercase" in err for err in off_errs)

    # P2 #7 & #9: per_domain_max_tasks & work_description leak-word guard
    multi_dom_tasks = [
        _task("c1", "train", "code"),
        _task("c2", "train", "code"),
        _task("w1", "train", "web"),
        _task("w2", "train", "web"),
    ]
    capped = build_task_stream(multi_dom_tasks, domain_field="domain", seed=42, shuffle=False, max_tasks_per_domain=1)
    assert len(capped) == 2
    assert {dom for dom, _ in capped} == {"code", "web"}

    with pytest.raises(ValueError, match="forbidden word"):
        normalize_config({"work_description": "Optimize for the hidden grader rubric."})


def test_harness2_review_regressions_interrupt_drain_and_prompt_budget():
    # 1) Interrupt/crash during edit stage does NOT prematurely close attempts; BudgetExhausted DOES close them.
    def _make_stage_runtime(exc_to_raise: BaseException, *, async_mode: bool = False):
        terminals: dict[str, dict[str, object]] = {}
        cancelled: list[object] = []

        class _FakeHandle:
            def __init__(self, exc: BaseException):
                self._exc = exc

            def result(self):
                raise self._exc

        class _FakeRuntime:
            operators = SimpleNamespace(diagnose="diag", optimize="opt", filter="flt")
            scope_spec = SimpleNamespace(
                editable_globs=("prompts/**",),
                readonly_globs=(),
                no_access_globs=(),
            )

            @staticmethod
            def view(_snap):
                return SimpleNamespace(files={"prompts/system.md": b"Base\n"})

            @staticmethod
            def file_access(path: str) -> str:
                return "editable" if path == "prompts/system.md" else "readonly"

            @staticmethod
            def start(_att, *, parent):
                del parent

            @staticmethod
            def context(att, *, baseline):
                from dataclasses import dataclass

                @dataclass
                class _Ctx:
                    attempt: str
                    baseline: object
                    inputs: dict

                return _Ctx(attempt=att, baseline=baseline, inputs={})

            @staticmethod
            def call(_op, *, key, stage_input):
                del key, stage_input
                raise exc_to_raise

            @staticmethod
            def submit_call(_op, *, key, stage_input):
                del key, stage_input
                return _FakeHandle(exc_to_raise)

            @staticmethod
            def cancel(handle):
                cancelled.append(handle)

            @staticmethod
            def wait_any(pending):
                return next(iter(pending))

            @staticmethod
            def terminal(att):
                return terminals.get(att)

            @staticmethod
            def validation_report(_snap):
                return {"complete": True}

            @staticmethod
            def finish_attempt(att, status, reason, **_kw):
                terminals[att] = {"status": status, "reason": reason}

            @staticmethod
            def fail(att, reason, **_kw):
                terminals[att] = {"status": "failed", "reason": reason}

        return _FakeRuntime(), terminals, cancelled

    specs = [
        {"label": "inv", "dim": "INVARIANT", "attempt_prefix": "t0-inv", "parent_snapshot_id": "s0", "session": {}},
        {"label": "dom", "dim": "DOMAIN", "attempt_prefix": "t0-dom", "parent_snapshot_id": "s0", "session": {}},
    ]
    cfg = normalize_config({"stage_attempts": 1})

    # Serial & parallel interrupt must leave attempts open for clean --resume
    for workers in (1, 2):
        rt_int, terms_int, _ = _make_stage_runtime(KeyboardInterrupt("ctrl-c"))
        with pytest.raises(KeyboardInterrupt):
            run_edit_stage_batch(
                rt_int,
                specs,
                config=cfg,
                base_report={"snapshot_id": "s0"},
                base_eval_id="t0:base1",
                reference_eval_ids=(),
                workers=workers,
            )
        assert terms_int == {}

    # BudgetExhausted closes started attempts so finished runs have zero orphan attempts
    for workers in (1, 2):
        rt_bud, terms_bud, _ = _make_stage_runtime(BudgetExhausted("token cap"))
        with pytest.raises(BudgetExhausted):
            run_edit_stage_batch(
                rt_bud,
                specs,
                config=cfg,
                base_report={"snapshot_id": "s0"},
                base_eval_id="t0:base1",
                reference_eval_ids=(),
                workers=workers,
            )
        assert set(terms_bud) == {"t0-inv-a1", "t0-dom-a1"}
        assert all(row["status"] == "no_change" for row in terms_bud.values())

    # _materialize_and_validate refuses to return an unretained snapshot if attempt already closed as non-retained
    class _StaleTerminalRuntime:
        operators = SimpleNamespace(optimize="opt", filter="flt")

        @staticmethod
        def optimize(_att, _parent, _diag, *, ctx):
            del ctx
            return "s_cand"

        @staticmethod
        def view(snap):
            content = b"Updated\n" if snap == "s_cand" else b"Base\n"
            return SimpleNamespace(files={"prompts/system.md": content})

        @staticmethod
        def call(op, *, key, stage_input):
            del key, stage_input
            if op == "opt":
                return {"snapshot_id": "s_cand"}
            return SimpleNamespace(accepted=True, reason="ok")

        @staticmethod
        def record_candidate(*_args, **_kwargs):
            return None

        @staticmethod
        def terminal(_att):
            return {"status": "no_change", "candidate": None}

        @staticmethod
        def retain_update(*_args, **_kwargs):
            raise AssertionError("should not call retain_update when terminal already exists")

    stale_entry = {
        "label": "inv",
        "dim": "INVARIANT",
        "parent_label": "base",
        "attempt": "t0-inv-a1",
        "parent_snap": "s0",
        "before_files": {"prompts/system.md": "Base\n"},
        "editable_paths": ["prompts/system.md"],
        "editable_patterns": ["prompts/**"],
        "readonly_patterns": [],
        "no_access_patterns": [],
        "ctx": SimpleNamespace(),
    }
    stale_diag = DiagnosisReport(
        parent_snapshot_id="s0",
        summary="edit",
        plan=json.dumps({"mode": "apply_edits", "keep_base": False, "writes": {"prompts/system.md": "Updated\n"}}),
    )
    stale_out, stale_retry = _materialize_and_validate(
        _StaleTerminalRuntime(),
        entry=stale_entry,
        diagnosis=stale_diag,
        config=cfg,
        base_report={"snapshot_id": "s0"},
        base_eval_id="t0:base1",
        reference_eval_ids=(),
        attempt_idx=1,
        max_attempts=1,
    )
    assert stale_retry is None and stale_out is not None
    assert stale_out["fell_back"] is True and stale_out["snapshot_id"] == "s0"

    # 2) _drain_pending ignores CancelledError / BudgetExhausted but MUST propagate ExecutionUncertain after draining all
    drained_order: list[str] = []

    class _DrainHandle:
        def __init__(self, name: str, exc: BaseException):
            self.name = name
            self._exc = exc

        def result(self):
            drained_order.append(self.name)
            raise self._exc

    h_cancel = _DrainHandle("cancel", CancelledError())
    h_uncertain = _DrainHandle("uncertain", ExecutionUncertain("child container ownership lost"))
    h_budget = _DrainHandle("budget", BudgetExhausted("done"))
    pending_handles = {h_cancel, h_uncertain, h_budget}
    cancelled_handles: list[str] = []

    class _DrainRuntime:
        @staticmethod
        def cancel(handle):
            cancelled_handles.append(handle.name)

        @staticmethod
        def wait_any(pending):
            return next(iter(pending))

    with pytest.raises(ExecutionUncertain, match="ownership lost"):
        _drain_pending(_DrainRuntime(), pending_handles)
    assert pending_handles == set()
    assert set(cancelled_handles) == {"cancel", "uncertain", "budget"}
    assert set(drained_order) == {"cancel", "uncertain", "budget"}

    # 3) _format_harness_files prioritizes editable files and never breaks early to hide skills/tools
    files_5 = {
        "agent.yaml": "name: liteagent\n",
        "middleware/jev_gate.py": "x = 1\n" * 2000,  # ~12,000 chars readonly
        "prompts/system.md": "# System Prompt\nFollow rules.\n",
        "runtime/agent.py": "def step():\n    pass\n" * 800,  # ~16,800 chars editable
        "skills/main/SKILL.md": "---\nname: main\ndescription: primary skill\n---\nsteps\n",
        "tools/shell.py": "def run_shell(cmd):\n    return cmd\n",
    }
    editable_5 = ["agent.yaml", "prompts/system.md", "runtime/agent.py", "skills/main/SKILL.md", "tools/shell.py"]
    rendered = prompt_templates._format_harness_files(files_5, editable_5, max_chars=8000)
    for must_show in editable_5:
        assert f"### `{must_show}`" in rendered
    assert "middleware/jev_gate.py" in rendered


def test_harness2_review_regressions_paths_json_and_scope():
    # 4a) Dot-prefixed directories (.agents, .codex) preserved across normalization, scope checks, and edit parsing
    assert normalize_rel_path(".agents/skills/reconcile/SKILL.md") == ".agents/skills/reconcile/SKILL.md"
    assert normalize_rel_path("./.agents/skills/reconcile/SKILL.md") == ".agents/skills/reconcile/SKILL.md"
    assert normalize_rel_path(".codex/hooks.json") == ".codex/hooks.json"
    assert _path_is_editable(".agents/skills/a/SKILL.md", set(), [".agents/skills/**"]) is True

    dot_resp = json.dumps(
        {
            "writes": {".agents/skills/reconcile/SKILL.md": "body\n", "./.codex/hooks.json": "{}"},
            "deletes": [".agents/skills/old/SKILL.md"],
            "keep_base": False,
        }
    )
    dot_parsed = _parse_edit_response(f"```json\n{dot_resp}\n```")
    assert not dot_parsed["parse_error"]
    assert ".agents/skills/reconcile/SKILL.md" in dot_parsed["writes"]
    assert ".codex/hooks.json" in dot_parsed["writes"]
    assert dot_parsed["deletes"] == [".agents/skills/old/SKILL.md"]

    # 4b) Embedded ```python``` fenced blocks inside writes + JSON-like snippets inside <notes>
    nested_payload = json.dumps(
        {
            "summary": "update skill with code example",
            "keep_base": False,
            "writes": {
                "skills/demo/SKILL.md": "---\nname: demo\ndescription: demo\n---\n```python\nprint('hi')\n```\n"
            },
            "deletes": [],
        }
    )
    resp_with_placeholder = f"<notes>\nCheck template \"{{placeholder}}\" first.\n</notes>\n```json\n{nested_payload}\n```"
    parsed_nested = _parse_edit_response(resp_with_placeholder)
    assert not parsed_nested["parse_error"]
    assert "```python" in parsed_nested["writes"]["skills/demo/SKILL.md"]

    resp_with_notes_json = (
        '<notes>\nRemember hooks return {"decision": "block"} on guard.\n</notes>\n'
        f"```json\n{nested_payload}\n```"
    )
    parsed_notes_json = _parse_edit_response(resp_with_notes_json)
    assert not parsed_notes_json["parse_error"]
    assert "skills/demo/SKILL.md" in parsed_notes_json["writes"]

    # Broken edit JSON with unrelated dict in <notes> must report parse_error instead of silent writes={}
    broken_with_notes_json = (
        '<notes>\nExample hook output: {"decision": "block"}\n</notes>\n'
        '```json\n{"writes": {"prompts/system.md": "unterminated\n```'
    )
    parsed_broken = _parse_edit_response(broken_with_notes_json)
    assert parsed_broken["parse_error"]

    # 5) autotrigger_missing_skills & validate_candidate_tree respect readonly_globs and untouched baseline skills
    ro_tree = {
        "prompts/system.md": "Base instructions.\n",
        "skills/new_skill/SKILL.md": "---\nname: new_skill\ndescription: verify facts\n---\nsteps\n",
    }
    extra_ro, repaired_ro = autotrigger_missing_skills(
        ro_tree,
        [],
        editable_patterns=["prompts/**", "skills/**"],
        readonly_patterns=["prompts/system.md"],
    )
    assert extra_ro == {} and repaired_ro == []

    # Skill-only Scope (readonly prompts/system.md): validate_candidate_tree accepts new valid skill
    cfg = normalize_config({})
    errs_skill_only = validate_candidate_tree(
        {"prompts/system.md": "Base instructions.\n"},
        ro_tree,
        cfg,
        editable_paths=[],
        editable_patterns=["skills/**"],
        readonly_patterns=["prompts/system.md"],
    )
    assert errs_skill_only == []

    # Baseline untouched skills/main/SKILL.md must NOT cause Harness2Editor to mutate prompts/system.md on unrelated/empty edits
    written_files: dict[str, str] = {}

    class _BaselineCandidate:
        _files = {
            "prompts/system.md": b"Base system prompt without mentioning main.\n",
            "skills/main/SKILL.md": b"---\nname: main\ndescription: baseline skill\n---\nbody\n",
            "tools/shell.py": b"def run():\n    return 1\n",
        }

        @classmethod
        def list_paths(cls):
            return tuple(sorted(cls._files))

        @classmethod
        def read_bytes(cls, path: str) -> bytes:
            if path in written_files:
                return written_files[path].encode("utf-8")
            return cls._files[path]

        @staticmethod
        def write_bytes(path: str, content: bytes) -> None:
            written_files[path] = content.decode("utf-8")

        @staticmethod
        def delete(path: str) -> None:
            written_files.pop(path, None)

    editor_ctx = SimpleNamespace(
        model=None,
        record=None,
        inputs={
            "harness2_editor": {
                "autotrigger_skills": True,
                "editable_paths": ["prompts/system.md", "skills/main/SKILL.md", "tools/shell.py"],
                "editable_patterns": ["prompts/**", "skills/**", "tools/**"],
                "readonly_patterns": [],
                "no_access_patterns": [],
                "always_on_max_chars": 24000,
            }
        },
    )
    # Unrelated tool edit -> prompts/system.md untouched
    tool_plan = {"mode": "apply_edits", "keep_base": False, "writes": {"tools/shell.py": "def run():\n    return 2\n"}}
    Harness2Editor(objective="test").optimize(
        _BaselineCandidate(),
        DiagnosisReport(parent_snapshot_id="s0", summary="tool edit", plan=json.dumps(tool_plan)),
        editor_ctx,
    )
    assert "prompts/system.md" not in written_files

    # Newly added skill -> auto-triggered into prompts/system.md, without injecting untouched baseline `main`
    written_files.clear()
    new_skill_plan = {
        "mode": "apply_edits",
        "keep_base": False,
        "writes": {"skills/check_dates/SKILL.md": "---\nname: check_dates\ndescription: verify dates\n---\nsteps\n"},
    }
    Harness2Editor(objective="test").optimize(
        _BaselineCandidate(),
        DiagnosisReport(parent_snapshot_id="s0", summary="add skill", plan=json.dumps(new_skill_plan)),
        editor_ctx,
    )
    assert "prompts/system.md" in written_files
    assert "`check_dates`" in written_files["prompts/system.md"]
    assert "`main`" not in written_files["prompts/system.md"]


def test_harness2_review_regressions_sequential_checkpoint_and_misc(monkeypatch):
    # 6) Sequential mode: when c1 rollout fails (report is None), current_snap stays root so round 2 parent matches report
    observed_calls: list[tuple[str, str]] = []

    def _fake_stage_batch(runtime, specs, *, base_report, **_kw):
        del runtime
        for spec in specs:
            observed_calls.append((str(spec["parent_snapshot_id"]), str(base_report.get("snapshot_id") or "")))
        return [
            {
                "label": str(spec["label"]),
                "dim": str(spec["dim"]),
                "parent_label": str(spec.get("parent_label") or "base"),
                "snapshot_id": f"snap_{spec['label']}",
                "attempt_id": f"att_{spec['label']}",
                "kept_base": False,
                "fell_back": False,
                "execution_failed": False,
                "error": "",
                "notes": "",
                "diff": "",
                "attempts": 1,
            }
            for spec in specs
        ]

    def _fake_rollout_batch(runtime, items, **_kw):
        del runtime
        out = {}
        for item in items:
            lbl = str(item["label"])
            if lbl == "c1":
                out[lbl] = {"label": lbl, "eval_id": None, "snapshot_id": item["snapshot_id"], "report": None, "view": {"ok": False}}
            else:
                out[lbl] = {
                    "label": lbl,
                    "eval_id": f"ev:{lbl}",
                    "snapshot_id": item["snapshot_id"],
                    "report": {"snapshot_id": item["snapshot_id"], "evaluation_id": f"ev:{lbl}", "complete": True},
                    "view": {"ok": True},
                }
        return out

    monkeypatch.setattr(h2_orchestrator, "run_edit_stage_batch", _fake_stage_batch)
    monkeypatch.setattr(h2_orchestrator, "run_rollout_batch", _fake_rollout_batch)
    monkeypatch.setattr(h2_orchestrator, "snapshot_text_files", lambda _rt, _sid: {"prompts/system.md": "Base\n"})
    monkeypatch.setattr(h2_orchestrator, "build_unified_diff", lambda *_a, **_kw: "(no diff)")

    seq_cfg = normalize_config({"recursion_mode": "sequential", "k": 2, "enable_scoping": False})
    seq_res = h2_orchestrator._run_sequential_task(
        runtime=SimpleNamespace(),
        step=0,
        task_id="t0",
        task_prompt="Solve t0",
        task_public_input={"question": "Solve t0"},
        root="root_snap",
        base_records=[
            {
                "label": "base1",
                "eval_id": "t0:base1",
                "snapshot_id": "root_snap",
                "report": {"snapshot_id": "root_snap", "evaluation_id": "t0:base1", "complete": True},
                "view": {"ok": True},
            }
        ],
        library_text="",
        has_library=False,
        config=seq_cfg,
        state={},
        metric="score",
    )
    # Every propose + compose stage across both rounds must see matching (parent_snapshot_id, base_report["snapshot_id"])
    assert observed_calls and all(pair == ("root_snap", "root_snap") for pair in observed_calls)
    assert "c2" in seq_res["snapshot_by_label"] and "c2" in seq_res["rollouts"]

    # 7a) plan_import rejects online <-> offline mode changes
    with pytest.raises(IncompatibleCheckpoint, match="online and offline"):
        CHECKPOINT.plan_import(
            create_initial_state(root_snapshot_id="s0", mode="online"),
            SimpleNamespace(
                source_config={"orchestrator": {"config": {"mode": "online"}}},
                target_config={"orchestrator": {"config": {"mode": "offline"}}},
                scoring_context_changed=False,
            ),
        )
    with pytest.raises(IncompatibleCheckpoint, match="online and offline"):
        CHECKPOINT.plan_import(
            create_initial_state(root_snapshot_id="s0", mode="offline"),
            SimpleNamespace(
                source_config={"orchestrator": {"config": {"mode": "offline"}}},
                target_config={"orchestrator": {"config": {"mode": "online"}}},
                scoring_context_changed=False,
            ),
        )

    # 7b) Offline resume with missing best_val_score in saved_state preserves baseline_val_score so degraded candidates cannot win
    val_scores = {"root_snap": 0.5, "cand_bad": 0.1}
    committed_states: list[dict[str, object]] = []

    class _ImportOfflineRuntime:
        root_snapshot_id = "root_snap"
        config = {"primary_metric": "score"}
        tasks = [_task("t0", "train"), _task("v0", "val")]
        max_attempts = 1

        @staticmethod
        def evaluate(key, snap, split, *_args):
            score = val_scores.get(snap, 0.0)
            return {
                "evaluation_id": key,
                "snapshot_id": snap,
                "split": split,
                "complete": True,
                "metrics": {"score": score},
                "metric_directions": {"score": "maximize"},
                "tasks": [{"task_id": "t0", "ok": True, "score": score}],
            }

        @staticmethod
        def import_round(_algo):
            # Simulate imported state lacking baseline_val_score
            return 0, create_initial_state(
                root_snapshot_id="root_snap",
                baseline_val_score=None,
                baseline_val_eval_id=None,
                mode="offline",
            )

        @staticmethod
        def stop_reason():
            return None

        @staticmethod
        def begin_round(_algo, _step):
            return None

        @staticmethod
        def commit_round(_algo, _step, st, _snaps):
            committed_states.append(dict(st))

        @staticmethod
        def promote(_snap, *, key):
            del key

        @staticmethod
        def finish_selected(reason, population, selected, **extra):
            return {"reason": reason, "population": population, "selected": selected, **extra}

    monkeypatch.setattr(
        h2_orchestrator,
        "_run_parallel_task",
        lambda *_a, **_kw: {
            "stages": [{"label": "agg1", "snapshot_id": "cand_bad"}],
            "rollouts": {
                "agg1": {
                    "label": "agg1",
                    "eval_id": "t0:agg1",
                    "snapshot_id": "cand_bad",
                    "report": {"complete": True},
                    "view": {"ok": True},
                    "telemetry_score": 0.1,
                }
            },
            "pool_entries": [],
            "final_labels": ["agg1"],
            "snapshot_by_label": {"agg1": "cand_bad"},
            "diversity": None,
        },
    )
    monkeypatch.setattr(
        h2_orchestrator,
        "run_blind_selection",
        lambda *_a, **_kw: {"ok": True, "chosen_label": "agg1", "trivial": True},
    )
    monkeypatch.setattr(h2_orchestrator, "run_rollout_batch", lambda _rt, items, **_kw: {
        it["label"]: {"label": it["label"], "eval_id": "t0:base1", "snapshot_id": "root_snap", "report": {"complete": True, "snapshot_id": "root_snap"}, "view": {"ok": True, "task_prompt": "q"}, "telemetry_score": 0.5}
        for it in items
    })

    orch = h2_orchestrator.Harness2Orchestrator()
    res_imp = orch.run(
        SimpleNamespace(
            runtime=_ImportOfflineRuntime(),
            config=normalize_config(
                {"mode": "offline", "max_tasks": 1, "enable_library": False, "consolidate_library": False, "eval_every": 1}
            ),
            root="root_snap",
        )
    )
    assert res_imp["selected"] == "root_snap"
    assert committed_states[-1]["best_val_score"] == pytest.approx(0.5)

    # 8a) render_library_context exports ONLY changed files vs base_files and bounds oversized INDEX.md
    st_lib = create_initial_state(root_snapshot_id="root_snap")
    for idx in range(25):
        add_library_entry(
            st_lib,
            domain="office",
            task_id=f"t{idx}",
            snapshot_id=f"s_lib_{idx}",
            label="agg1",
            why="better",
            experience={
                "cue": f"cue-{idx} " + ("x" * 180),
                "lesson": f"lesson-{idx} " + ("y" * 180),
                "evidence": f"evidence-{idx}",
                "confidence": "high",
            },
            inventory="1 skills",
        )
    base_snapshot_files = {
        "prompts/system.md": "Base prompt\n",
        "runtime/agent.py": "UNCHANGED_LARGE_FILE\n",
    }
    rendered_lib = render_library_context(
        st_lib["libraries"]["office"],
        domain="office",
        snapshot_reader=lambda _sid: {
            "prompts/system.md": b"Changed prompt\n",
            "runtime/agent.py": b"UNCHANGED_LARGE_FILE\n",
        },
        base_files=base_snapshot_files,
        max_entries=2,
        max_chars=1800,
    )
    assert "#### `prompts/system.md`" in rendered_lib
    assert "UNCHANGED_LARGE_FILE" not in rendered_lib
    assert "library index truncated" in rendered_lib

    # 8b) run_rollout_batch does NOT bloat state["eval_ids"] with single-task Train rollouts
    roll_state = create_initial_state(
        root_snapshot_id="s0",
        baseline_val_score=0.5,
        baseline_val_eval_id="baseline",
    )

    class _RolloutRt:
        @staticmethod
        def evaluate(key, snap, _split, _att, _tasks):
            return {
                "evaluation_id": key,
                "snapshot_id": snap,
                "complete": True,
                "metrics": {"score": 1.0},
                "tasks": [{"task_id": "t0", "ok": True, "score": 1.0}],
            }

    run_rollout_batch(
        _RolloutRt(),
        [{"label": "base1", "eval_key": "t0:base1", "snapshot_id": "s0", "attempt_id": None}],
        task_id="t0",
        task_public_input={"question": "q"},
        config=normalize_config({}),
        state=roll_state,
        metric="score",
        workers=1,
    )
    assert roll_state["eval_ids"] == ["baseline"]

    # 8c) Frontmatter quoted name accepted, empty description rejected, config/webhook.json NOT misclassified as hook.json
    cfg_v = normalize_config({})
    quoted_skill = {
        "prompts/system.md": "Load `demo` skill.\n",
        "skills/demo/SKILL.md": '---\nname: "demo"\ndescription: "Quoted description"\n---\nsteps\n',
        "config/webhook.json": json.dumps({"url": "https://example.invalid/hook"}),
    }
    assert validate_candidate_tree({"prompts/system.md": "Base\n"}, quoted_skill, cfg_v) == []
    assert "hooks" not in component_inventory(quoted_skill)

    empty_desc_skill = {
        "prompts/system.md": "Load `demo` skill.\n",
        "skills/demo/SKILL.md": "---\ndescription:\nname: demo\n---\nsteps\n",
    }
    assert any("description" in err for err in validate_candidate_tree({"prompts/system.md": "Base\n"}, empty_desc_skill, cfg_v))

    # 8d) "keep_base": "false" -> False, negated "Do not KEEP_BASE" is not keep_base, and - **cue**: parses cleanly
    kb_false = _parse_edit_response('```json\n{"keep_base": "false", "writes": {"prompts/system.md": "New\\n"}}\n```')
    assert kb_false["keep_base"] is False and kb_false["writes"] == {"prompts/system.md": "New\n"}

    neg_keep = _parse_edit_response("I will edit the prompt directly. Do not KEEP_BASE because the base failed.")
    assert neg_keep["keep_base"] is False and neg_keep["parse_error"] is not None

    bullet_reflect = _parse_reflect_response(
        "<experience>\n"
        "- **cue**: Multi-table date comparison fails without explicit normalization\n"
        "- **lesson**: Added ISO-8601 date check in prompts/system.md\n"
        "- **evidence**: agg1 passed date verification\n"
        "- **confidence**: high\n"
        "</experience>"
    )
    assert bullet_reflect["no_entry"] is False
    assert bullet_reflect["experience"]["cue"].startswith("Multi-table date comparison")
    assert bullet_reflect["experience"]["lesson"].startswith("Added ISO-8601")
    assert bullet_reflect["experience"]["confidence"] == "high"

    # 8e) Checkpoint.display in online mode returns last_adopted / consolidated snapshot rather than root
    st_online = create_initial_state(root_snapshot_id="root_snap", mode="online")
    st_online["last_adopted_snapshot_id"] = "adopted_snap"
    assert CHECKPOINT.display(st_online)["current_version"] == "adopted_snap"
    st_online["consolidated_snapshot_id"] = "cons_snap"
    assert CHECKPOINT.display(st_online)["current_version"] == "cons_snap"

    # 8f) normalize_config(None) returns defaults
    assert normalize_config(None)["mode"] == "offline"

    # 8g) native_methods preserves counts["train"] as loop.max_attempts when per_domain_max_tasks=True
    from corsi.run.native_methods import configure as configure_native_method

    native_cfg = {
        "orchestrator": {"use": "harness2", "config": {"per_domain_max_tasks": True, "max_tasks": 3}},
        "evaluation": {"benchmark": {"config": {"counts": {"train": 12, "val": 4}}}, "repetitions": 1},
        "loop": {"max_attempts": None},
    }
    configure_native_method(native_cfg, method="harness2")
    assert native_cfg["loop"]["max_attempts"] == 12

    # 8h) build_unified_diff handles missing trailing newlines across multiple files and empty created/deleted files
    diff_out = build_unified_diff(
        {"a.txt": "old_a", "b.txt": "old_b", "empty_del.txt": ""},
        {"a.txt": "new_a", "b.txt": "new_b", "empty_add.txt": ""},
    )
    assert "\\ No newline at end of file" in diff_out
    assert "\n--- base/b.txt" in diff_out
    assert "+++ candidate/empty_add.txt" in diff_out
    assert "--- base/empty_del.txt" in diff_out
