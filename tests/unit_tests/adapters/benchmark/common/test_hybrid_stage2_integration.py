# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Stage 2 integration (`checks.py`, `planning.py`, `PersonaMem`, `Diagnose/Gate`)."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.adapters.benchmark.hybrid.benchmark import HybridBenchmark
from corsi.adapters.benchmark.judge.checks import EvaluationPlan, Evidence, evaluate, propose_plan
from corsi.adapters.benchmark.judge.client import attempt_usage
from corsi.adapters.benchmark.judge.evidence import collect
from corsi.adapters.benchmark.judge.planning import (
    confirm,
    draft,
    propose_self_supervised,
)
from corsi.adapters.benchmark.personamem.benchmark import PersonaMemBenchmark
from corsi.adapters.target.personamem import PersonaMemTarget
from corsi.contracts.benchmark import Task
from corsi.kernel.evaluation.coplay import diagnose_trajectory
from corsi.orchestration.operator.diagnose.hybrid_coplay_diagnose import HybridCoPlayDiagnoser
from corsi.orchestration.operator.gate.hybrid_coplay_gate import HybridCoPlayGate
from corsi.substrate.preparation import PreparationContext, ScoringContext
from tests.acceptance.hybrid_reward.manifest_helpers import confirm_self_supervised


def _xlsx_bytes(*, with_formula: bool = True) -> bytes:
    wb = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Summary" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    b2 = '<c r="B2"><f>SUM(B1:B1)</f></c>' if with_formula else '<c r="B2"><v>100</v></c>'
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData><row r="1"><c r="B1"><v>100</v></c></row><row r="2">{b2}</row></sheetData></worksheet>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", wb)
        zf.writestr("xl/_rels/workbook.xml.rels", rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


def _sqlite_bytes(*, added: bool) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".sqlite") as tmp:
        conn = sqlite3.connect(tmp.name)
        try:
            conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT)")
            conn.execute("INSERT INTO orders VALUES (1, 'book')")
            if added:
                conn.execute("INSERT INTO orders VALUES (2, 'pen')")
            conn.commit()
            serialize_fn = getattr(conn, "serialize", None)
            if callable(serialize_fn):
                return bytes(serialize_fn())
        finally:
            conn.close()
        return Path(tmp.name).read_bytes()


def test_checks_and_evidence_support_all_five_in_memory_probes():
    specs = [
        dict(id="xlsx", source="artifact", name="out.xlsx", format="raw_bytes", selector={}, public=True),
        dict(id="csv", source="artifact", name="out.csv", format="raw_bytes", selector={}, public=True),
        dict(id="db0", source="reference", name="db0", format="raw_bytes", selector={}, public=True),
        dict(id="db1", source="artifact", name="db1", format="raw_bytes", selector={}, public=True),
        dict(id="m0", source="reference", name="m0", format="json", selector={"path": []}, public=True),
        dict(id="m1", source="artifact", name="m1", format="json", selector={"path": []}, public=True),
        dict(id="j0", source="artifact", name="j0", format="json", selector={"path": []}, public=True),
        dict(id="j1", source="artifact", name="j1", format="json", selector={"path": []}, public=True),
        dict(id="jev", source="artifact", name="jev", format="json", selector={"path": []}, public=True),
    ]
    payloads = {
        "out.xlsx": _xlsx_bytes(with_formula=True),
        "out.csv": b"id,amount\nA1,40\nA2,60\n",
        "db0": _sqlite_bytes(added=False),
        "db1": _sqlite_bytes(added=True),
        "m0": json.dumps({"in.csv": "sha1"}).encode(),
        "m1": json.dumps({"in.csv": "sha1", "out.csv": "sha2"}).encode(),
        "j0": json.dumps({"orders": {"O1": {"status": "open"}, "O2": {"status": "open"}}}).encode(),
        "j1": json.dumps({"orders": {"O1": {"status": "cancelled"}, "O2": {"status": "open"}}}).encode(),
        "jev": json.dumps(
            [
                {"role": "user", "content": "Cancel O1"},
                {"role": "assistant", "content": "Confirm cancelling O1?"},
                {"role": "user", "content": "Yes, confirm."},
                {"role": "assistant", "tool_calls": [{"name": "cancel_order", "arguments": {"id": "O1"}}]},
            ]
        ).encode(),
    }
    evidence = collect(specs, lambda s: payloads.get(s.get("name")))

    req = (
        "Produce Summary workbook with formulas, conserved CSV, updated orders DB, "
        "untouched inputs, and confirmed JSON cancellation."
    )
    plan = EvaluationPlan.create(
        dict(
            task_id="probe-suite",
            requirements=req,
            checks=[
                dict(
                    id="c_xlsx",
                    source="Summary workbook with formulas",
                    method="xlsx_workbook_probe",
                    evidence=["xlsx"],
                    required=False,
                    weight=1,
                    params={"sheet": "summary", "min_formulas": 1},
                    feedback=True,
                ),
                dict(
                    id="c_csv",
                    source="conserved CSV",
                    method="csv_schema_conservation",
                    evidence=["csv"],
                    required=True,
                    weight=1,
                    params={"required_columns": ["id", "amount"], "expected_column_sums": {"amount": [100.0, 0.01]}},
                    feedback=True,
                ),
                dict(
                    id="c_sql",
                    source="updated orders DB",
                    method="sqlite_state_diff",
                    evidence=["db0", "db1"],
                    required=True,
                    weight=1,
                    params={"target_table": "orders", "expected_added_rows": [{"item": "pen"}]},
                    feedback=True,
                ),
                dict(
                    id="c_ws",
                    source="untouched inputs",
                    method="workspace_collateral_guard",
                    evidence=["m0", "m1"],
                    required=True,
                    weight=1,
                    params={},
                    feedback=True,
                ),
                dict(
                    id="c_tau",
                    source="confirmed JSON cancellation",
                    method="json_state_confirmation_guard",
                    evidence=["j0", "j1", "jev"],
                    required=True,
                    weight=1,
                    params={"target_collections": ["orders"], "confirmation_required_tools": ["cancel_order"]},
                    feedback=True,
                ),
            ],
        )
    )
    report = evaluate(plan, evidence)
    assert report["metrics"]["required_pass"] == 1.0
    assert report["metrics"]["quality_lower_bound"] == 1.0

    # Passing raw_bytes to an LLM check is cleanly rejected as error without JSON serialization crash
    bad_llm_plan = EvaluationPlan.create(
        dict(
            task_id="bad-llm",
            requirements="Summary workbook with formulas",
            checks=[
                dict(
                    id="llm_raw",
                    source="Summary workbook with formulas",
                    method="llm",
                    evidence=["xlsx"],
                    required=True,
                    weight=1,
                    params={"rubric": "Check workbook"},
                    feedback=False,
                )
            ],
        )
    )
    raw_ev = Evidence("xlsx", b"raw", "art:xlsx", hashlib.sha256(b"raw").hexdigest(), kind="bytes")
    bad_rep = evaluate(bad_llm_plan, [raw_ev])
    assert bad_rep["checks"][0]["status"] == "error"


def test_compiler_retries_vacuous_state_guard_without_invalidating_old_plans():
    check = dict(
        id="guard",
        source="Protect orders",
        method="json_state_confirmation_guard",
        evidence=["before", "after"],
        required=True,
        weight=1,
        params={"require_target_change": False},
        feedback=False,
    )
    plan = dict(task_id="t", requirements=check["source"], checks=[check])
    EvaluationPlan.create(plan)
    replies = iter([{}, {"protected_collections": ["orders"]}])

    def complete(messages, timeout):
        check["params"].update(next(replies))
        return json.dumps(plan), attempt_usage(12, 8, 0)

    result = propose_plan(
        SimpleNamespace(provider="stub", model="compiler", complete=complete),
        task_id="t",
        requirements=check["source"],
        evidence_ids=check["evidence"],
        allow_public_feedback=True,
    )
    assert result["proposal"]["checks"][0]["params"]["protected_collections"] == ["orders"]


def test_propose_self_supervised_filters_noop_checks_and_auto_confirms():
    req = "Background context as needed. Output must include summary formula."

    class StubCompilerClient:
        provider = "stub"
        model = "compiler"

        def complete(self, messages, timeout):
            _ = timeout
            # Verify paradigm guidance was injected into system prompt
            assert "DOMAIN GRADER PARADIGM REFERENCE" in messages[0]["content"]
            proposal = {
                "task_id": "t_xlsx",
                "requirements": req,
                "checks": [
                    {
                        "id": "trivial_header",
                        "source": "Output must include summary formula.",
                        "method": "contains",
                        "evidence": ["ans"],
                        "required": True,
                        "weight": 1,
                        "params": {"text": "TemplateHeader"},
                        "feedback": True,
                    },
                    {
                        "id": "real_formula",
                        "source": "Output must include summary formula.",
                        "method": "contains",
                        "evidence": ["ans"],
                        "required": True,
                        "weight": 1,
                        "params": {"text": "=SUM("},
                        "feedback": True,
                    },
                ],
            }
            return json.dumps(proposal), attempt_usage(12, 8, 0)

    ev_specs = [dict(id="ans", source="answer", name="answer", format="text", selector={}, public=True)]
    proposed = propose_self_supervised(
        StubCompilerClient(),
        task_id="t_xlsx",
        requirements=req,
        evidence=ev_specs,
        references={},
        split="train",
        file_paths=("report.xlsx",),
        initial_evidence_reader=lambda _: b"TemplateHeader\n",
    )
    assert proposed["status"] == "ok"
    assert proposed["dropped_noop_checks"] == ["trivial_header"]
    confirmed = confirm_self_supervised(proposed["draft"])
    assert confirmed["schema"] == "judge.confirmed-manifest.v1"
    assert [c["id"] for c in confirmed["rows"][0]["plan"]["checks"]] == ["real_formula"]
    assert confirmed["rows"][0]["plan"]["checks"][0]["feedback"] is True


def test_preserve_native_input_and_hybrid_grading(tmp_path, monkeypatch):
    ds_path = tmp_path / "pm2_mini.json"
    ds_path.write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "id": "pm2-1",
                        "split": "train",
                        "question": "Which drink does the user prefer?",
                        "choices": {"A": "Green tea", "B": "Coffee", "C": "Milk", "D": "No preference"},
                        "answer": "A",
                        "history": [{"role": "user", "content": "I drink green tea daily."}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    pm_cfg = PersonaMemBenchmark.resolve_config({"dataset_path": str(ds_path)}, base_dir=tmp_path)
    pm_prep = PersonaMemBenchmark.prepare(pm_cfg, PreparationContext(tmp_path / "p_off", "run", "prep", None))

    req_txt = "Read supporting history and submit an answer."
    pm_manifest_bundle = confirm_self_supervised(
        draft(
            [
                {
                    "plan": {
                        "task_id": "pm2-1",
                        "requirements": req_txt,
                        "checks": [
                            {
                                "id": "submitted_flag",
                                "source": req_txt,
                                "method": "contains",
                                "evidence": ["ev_txt"],
                                "required": True,
                                "weight": 1,
                                "params": {"text": "drink"},
                                "feedback": True,
                            },
                            {
                                "id": "optional_mech_concise",
                                "source": req_txt,
                                "method": "contains",
                                "evidence": ["ev_txt"],
                                "required": False,
                                "weight": 1,
                                "params": {"text": "NONEXISTENT_OPTIONAL_BONUS_TAG"},
                                "feedback": True,
                            },
                        ],
                    },
                    "split": "train",
                    "evidence": [
                        {
                            "id": "ev_txt",
                            "source": "artifact",
                            "name": "pm_events",
                            "format": "json",
                            "selector": {"path": [0, "content"]},
                            "public": True,
                        }
                    ],
                    "references": {},
                }
            ],
            provenance="pm2-unit-test",
        ),
        reviewer="pm2-unit-test",
    )
    manifest_path = tmp_path / "pm2_manifest.json"
    manifest_path.write_text(json.dumps(pm_manifest_bundle), encoding="utf-8")

    self_cfg = ConfiguredBenchmark.resolve_config(
        {
            "manifest": str(manifest_path),
            "native_input": {
                "module": "corsi.adapters.benchmark.personamem.benchmark",
                "name": "PersonaMemBenchmark",
                "config": {"dataset_path": str(ds_path)},
            },
        },
        base_dir=tmp_path,
    )
    p_self_dir = tmp_path / "p_self"
    self_prep = ConfiguredBenchmark.prepare(self_cfg, PreparationContext(p_self_dir, "run", "prep", None))

    hyb_cfg = HybridBenchmark.resolve_config(
        {
            "native": {
                "module": "corsi.adapters.benchmark.personamem.benchmark",
                "name": "PersonaMemBenchmark",
                "config": {"dataset_path": str(ds_path)},
            },
            "checks": {"manifest": str(manifest_path)},
            "native_requirements": {"reward": 1.0},
            "preserve_native_input": True,
        },
        base_dir=tmp_path,
    )
    p_hyb_dir = tmp_path / "p_hyb"
    hyb_prep = HybridBenchmark.prepare(hyb_cfg, PreparationContext(p_hyb_dir, "run", "prep", None))

    assert self_prep["tasks"] == pm_prep["tasks"]
    assert hyb_prep["tasks"] == pm_prep["tasks"]
    assert self_prep["conditions"]["execution"]["grader_id"] == pm_prep["conditions"]["execution"]["grader_id"]
    assert (
        self_prep["conditions"]["execution"]["histories"]["sha256"]
        == pm_prep["conditions"]["execution"]["histories"]["sha256"]
    )

    from corsi.kernel.evaluation.evaluator import _execution_result
    from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot

    sample_task = Task(**hyb_prep["tasks"][0])
    monkeypatch.setenv("PM_HYB_BASE", "http://127.0.0.1:19999/v1")
    monkeypatch.setenv("PM_HYB_KEY", "k")
    t_cfg = PersonaMemTarget.normalize_config(
        {"base_url_env": "PM_HYB_BASE", "api_key_env": "PM_HYB_KEY"}, base_dir=tmp_path
    )

    def _run_choice(run_dir, prep_obj, choice: str) -> dict[str, object]:
        snap = SnapshotStore(run_dir, FileRules(lambda _: True, "pm2-test")).save(
            build_snapshot({"policy.md": FileState(b"Read turn 0 and submit.")})
        )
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
                            "arguments": json.dumps({"choice": choice, "evidence_turn_ids": [0], "reason": "tea"}),
                        },
                    }
                ],
            },
        ]
        idx = {"i": 0}

        def post_stub(*_a):
            msg = replies[idx["i"]]
            idx["i"] += 1
            return {
                "choices": [{"message": msg, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

        target = PersonaMemTarget(
            t_cfg,
            {"directory": str(run_dir), "run_id": "run", "conditions": prep_obj["conditions"]["execution"]},
            post_fn=post_stub,
        )
        raw_exec = target.execute(snap.snapshot_id, sample_task, timeout=30)
        return _execution_result(raw_exec, sample_task, snap.snapshot_id, target)

    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-self")
    self_scorer = ConfiguredBenchmark.create(
        self_prep,
        ScoringContext(self_prep, self_cfg, directory=p_self_dir, run_id="run", root_id="root"),
    )
    self_graded = self_scorer.grade(sample_task, _run_choice(p_self_dir, self_prep, "A"), timeout=15)
    assert self_graded["scores"]["required_pass"] == 1.0
    assert self_graded["scores"]["quality_lower_bound"] == 0.5
    assert self_graded["public_feedback"]["checks"][0]["status"] == "pass"

    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-hyb")
    hyb_scorer = HybridBenchmark.create(
        hyb_prep,
        ScoringContext(hyb_prep, hyb_cfg, directory=p_hyb_dir, run_id="run", root_id="root"),
    )
    hyb_graded = hyb_scorer.grade(sample_task, _run_choice(p_hyb_dir, hyb_prep, "A"), timeout=15)
    assert hyb_graded["scores"]["native_pass"] == 1.0
    assert hyb_graded["scores"]["hard_progress"] == 1.0
    assert hyb_graded["scores"]["mechanism_purity"] == 0.0
    assert hyb_graded["scores"]["effective_hybrid_progress"] == 1.0
    assert hyb_graded["scores"]["official_plus_progress"] == 1.0

    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-hyb-fail")
    hyb_failed = hyb_scorer.grade(sample_task, _run_choice(p_hyb_dir, hyb_prep, "B"), timeout=15)
    expected_tiebreak = 0.05 * hyb_failed["scores"]["hard_progress"]
    assert abs(hyb_failed["scores"]["official_plus_progress"] - expected_tiebreak) < 1e-12
    assert (2 * 1.0 + 8 * 0.0) / 10 > (1 * 1.0 + 9 * hyb_failed["scores"]["official_plus_progress"]) / 10


def test_diagnoser_and_gate_operators_across_three_modes(tmp_path):
    lessons_path = tmp_path / "false_kill_lessons.jsonl"
    rollout = {
        "evaluation_id": "eval-train-1",
        "snapshot_id": "snap-0",
        "split": "train",
        "items": [
            {
                "task_id": "t_official_1",
                "status": "graded",
                "scores": {"native_pass": 1.0, "native.reward": 1.0},
                "public_feedback": {
                    "checks": {
                        "checks": [
                            {"criterion_id": "overstrict_len", "status": "fail", "reason": "expected >= 500 words"},
                            {"criterion_id": "mech_formula", "status": "fail", "reason": "no =SUM formula"},
                        ]
                    }
                },
                "calls": [{"stage": "execute", "result": {"output": {"ok": True}, "trace": []}}],
            },
            {
                "task_id": "t_official_0",
                "status": "graded",
                "scores": {"native_pass": 0.0, "native.reward": 0.0},
                "public_feedback": {
                    "checks": {
                        "checks": [
                            {
                                "criterion_id": "confirm_guard",
                                "status": "fail",
                                "reason": "called cancel before confirm",
                            }
                        ]
                    }
                },
                "calls": [{"stage": "execute", "result": {"output": {"ok": False}, "trace": []}}],
            },
        ],
    }
    parent = SimpleNamespace(snapshot_id="snap-0")
    recorded = {}
    ctx = SimpleNamespace(config={"primary_metric": "native.reward"}, record=lambda k, v: recorded.setdefault(k, v))

    diag_hyb = HybridCoPlayDiagnoser(
        mode="hybrid",
        mechanism_check_ids=["mech_formula"],
        lessons_log_path=str(lessons_path),
    )
    rep_hyb = json.loads(diag_hyb.diagnose(parent, rollout, ctx).summary)
    assert rep_hyb["false_kill_count"] == 1
    assert not lessons_path.exists()
    assert recorded["false-kill-lessons"]["lessons"][0]["check_id"] == "overstrict_len"
    # On official=1 task, overstrict_len was suppressed from failed_public_checks, while mech_formula remained a hint!
    item0, item1 = rep_hyb["items"]
    assert item0["failed_public_checks"] == {}
    assert item0["suppressed_false_kill_checks"] == ["overstrict_len"]
    assert "mech_formula" in item0["mechanism_improvement_hints"]
    assert "confirm_guard" in item1["failed_public_checks"]
    assert "coverage_gap" not in item1
    check = rollout["items"][1]["public_feedback"]["checks"]["checks"][0]
    check.update(status="pass", reason="confirmed")
    gap = json.loads(diag_hyb.diagnose(parent, rollout, ctx).summary)["items"][1]
    assert gap["coverage_gap"] and gap["failed_public_checks"] == {}

    # Official diagnoser strips all self-supervised check hints
    rep_off = json.loads(HybridCoPlayDiagnoser(mode="official").diagnose(parent, rollout, ctx).summary)
    assert "confirm_guard" not in json.dumps(rep_off)

    # Validation Gate: 0==0 official tie rejected by official mode, accepted by hybrid stepping stone!
    p_val = {
        "split": "val",
        "complete": True,
        "conditions": {"id": "c1"},
        "items": [
            {
                "task_id": "v1",
                "repetition": 0,
                "status": "graded",
                "scores": {
                    "native.reward": 0.0,
                    "native_pass": 0.0,
                    "effective_hybrid_progress": 0.2,
                    "mechanism_purity": 1.0,
                },
            }
        ],
    }
    c_val = {
        "split": "val",
        "complete": True,
        "conditions": {"id": "c1"},
        "items": [
            {
                "task_id": "v1",
                "repetition": 0,
                "status": "graded",
                "scores": {
                    "native.reward": 0.0,
                    "native_pass": 0.0,
                    "effective_hybrid_progress": 0.8,
                    "mechanism_purity": 1.0,
                },
            }
        ],
    }
    assert not HybridCoPlayGate(mode="official", strict=True).decide(c_val, p_val, ctx).accepted
    dec_hyb = HybridCoPlayGate(mode="hybrid", strict=True).decide(c_val, p_val, ctx)
    assert dec_hyb.accepted
    assert "stepping_stone_progress" in dec_hyb.reason

    # Verify black-box components stripping + uniform trajectory_excerpt + recovered SkillExtractionHint
    recovery_events = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"name": "cancel_reservation", "arguments": {"id": "WRONG"}}],
        },
        {"role": "tool", "tool": "cancel_reservation", "content": "Error: reservation WRONG not found", "error": True},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "cancel_reservation", "arguments": {"id": "R1"}}]},
        {"role": "tool", "tool": "cancel_reservation", "content": '{"status":"cancelled"}', "error": False},
    ]
    rec_diag = diagnose_trajectory(status="graded", events=recovery_events)
    assert len(rec_diag.recovered_errors) == 1
    assert rec_diag.recovered_errors[0].tool_name == "cancel_reservation"

    rollout_with_leak = {
        "evaluation_id": "eval-leak",
        "snapshot_id": "snap-0",
        "split": "train",
        "items": [
            {
                "task_id": "t_leak",
                "status": "graded",
                "scores": {"native_pass": 0.0, "native.reward": 0.0},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {"domain": "airline", "components": {"DB": 0.0, "NL_ASSERTIONS": 1.0}},
                            "trace": recovery_events,
                        },
                    }
                ],
            }
        ],
    }
    for diag_mode in ("official", "self", "hybrid"):  # test-lint: allow-loop (verifies leak filtering across all 3 modes on shared integrated rollout)
        summary_str = HybridCoPlayDiagnoser(mode=diag_mode).diagnose(parent, rollout_with_leak, ctx).summary
        assert "NL_ASSERTIONS" not in summary_str
        parsed_diag = json.loads(summary_str)
        assert len(parsed_diag["items"][0]["trajectory_excerpt"]) == 4

    # Verify facility ungraded regression guard & self mode required_pass > quality_lower_bound ordering
    c_ungraded_val = {
        "split": "val",
        "complete": True,
        "conditions": {"id": "c1"},
        "items": [{"task_id": "v1", "repetition": 0, "status": "error", "scores": {}}],
    }
    dec_ungraded = HybridCoPlayGate(mode="hybrid", strict=True).decide(c_ungraded_val, p_val, ctx)
    assert not dec_ungraded.accepted
    assert "ungraded_facility_guard" in dec_ungraded.reason

    p_self_val = {
        "split": "val",
        "complete": True,
        "conditions": {"id": "c1"},
        "items": [
            {
                "task_id": "v1",
                "repetition": 0,
                "status": "graded",
                "scores": {"required_pass": 1.0, "quality_lower_bound": 0.6},
            }
        ],
    }
    c_self_regressed_req = {
        "split": "val",
        "complete": True,
        "conditions": {"id": "c1"},
        "items": [
            {
                "task_id": "v1",
                "repetition": 0,
                "status": "graded",
                "scores": {"required_pass": 0.0, "quality_lower_bound": 0.8},
            }
        ],
    }
    dec_self = HybridCoPlayGate(mode="self", strict=True).decide(c_self_regressed_req, p_self_val, ctx)
    assert not dec_self.accepted
    assert "self_required_mean" in dec_self.reason


def test_equal_budget_excerpt_retains_middle_key_calls_and_receipts() -> None:
    """All three diagnose modes preserve middle distinct tool calls + receipts under equal 29-entry budget."""
    parent = SimpleNamespace(snapshot_id="snap-mid")
    ctx = SimpleNamespace(config={"primary_metric": "native.reward"}, record=None)
    events: list[dict[str, object]] = [
        {"role": "assistant", "content": "Hello"},
        {"role": "user", "content": "Swap account and compare savings"},
        {"role": "assistant", "tool": "KB_search", "tool_calls": [{"name": "KB_search", "arguments": {"query": "a"}}]},
        {"role": "tool", "content": "doc_initial"},
    ]
    # Repeated KB searches interspersed with distinct middle calls + receipts
    for step in range(4):
        events.extend(
            [
                {
                    "role": "assistant",
                    "tool": "KB_search",
                    "tool_calls": [{"name": "KB_search", "arguments": {"query": f"repeat {step}"}}],
                },
                {"role": "tool", "content": f"repeat_doc_{step}" if step != 1 else "boost +0.35% documented"},
            ]
        )
    events.extend(
        [
            {
                "role": "assistant",
                "tool": "KB_search",
                "tool_calls": [
                    {"name": "KB_search", "arguments": {"query": "parallel"}},
                    {"name": "get_user_information_by_name", "arguments": {"customer_name": "Riley"}},
                ],
            },
            {"role": "tool", "content": "Parallel KB doc"},
            {"role": "tool", "content": "Found user rp65"},
            {
                "role": "assistant",
                "tool": "log_verification",
                "tool_calls": [{"name": "log_verification", "arguments": {"user_id": "rp65"}}],
            },
            {"role": "tool", "content": "Verification logged"},
            {
                "role": "assistant",
                "tool": "unlock_discoverable_agent_tool",
                "tool_calls": [
                    {
                        "name": "unlock_discoverable_agent_tool",
                        "arguments": {"agent_tool_name": "close_bank_account_7392"},
                    }
                ],
            },
            {"role": "tool", "content": "Tool unlocked: close_bank_account_7392"},
            {
                "role": "assistant",
                "tool": "call_discoverable_agent_tool",
                "tool_calls": [
                    {
                        "name": "call_discoverable_agent_tool",
                        "arguments": {"agent_tool_name": "close_bank_account_7392", "arguments": {"id": "acc1"}},
                    }
                ],
            },
            {"role": "tool", "content": "Bank account closed successfully!"},
            {
                "role": "user",
                "content": "tail_boundary_user",
            },
            {
                "role": "assistant",
                "tool": "KB_search",
                "tool_calls": [{"name": "KB_search", "arguments": {"query": "tail search"}}],
            },
            {"role": "tool", "content": "tail_kb_receipt"},
        ]
    )
    for turn in range(6):
        events.extend(
            [
                {"role": "user", "content": f"followup {turn}"},
                {"role": "assistant", "content": f"reply {turn}"},
            ]
        )
    assert len(events) == 36

    rollout = {
        "evaluation_id": "eval-mid",
        "snapshot_id": "snap-mid",
        "split": "train",
        "items": [
            {
                "task_id": "t_mid",
                "status": "graded",
                "scores": {
                    "native_pass": 0.0,
                    "native.reward": 0.0,
                    "quality_lower_bound": 0.7,
                    "required_pass": 0.0,
                },
                "public_feedback": {
                    "checks": [
                        {
                            "criterion_id": "execution",
                            "status": "fail",
                            "score": 0.65,
                            "reason": "Missed follow-up check after close_bank_account_7392.",
                        }
                    ]
                },
                "calls": [{"stage": "execute", "result": {"output": {"domain": "banking_knowledge"}, "trace": events}}],
            }
        ],
    }

    excerpts = {}
    for mode in ("official", "self", "hybrid"):  # test-lint: allow-loop (collects excerpts across all 3 modes to assert cross-mode equality)
        summary = json.loads(HybridCoPlayDiagnoser(mode=mode).diagnose(parent, rollout, ctx).summary)
        ex = summary["items"][0]["trajectory_excerpt"]
        excerpts[mode] = ex
        assert len(ex) <= 29
        omitted = sum(int(e["omitted_events"]) for e in ex if e.get("role") == "system" and "omitted_events" in e)
        real_cnt = sum(1 for e in ex if "omitted_events" not in e)
        assert real_cnt + omitted == len(events)
        # Never emit an orphan tool receipt without its preceding caller
        for idx, entry in enumerate(ex):
            if entry.get("role") == "tool":
                assert idx > 0
                prev_entry = ex[idx - 1]
                assert prev_entry.get("role") == "tool" or bool(prev_entry.get("tool_calls") or prev_entry.get("tool"))
        blob = json.dumps(ex)
        assert "get_user_information_by_name" in blob
        assert "Parallel KB doc" in blob
        assert "Found user rp65" in blob
        assert "log_verification" in blob
        assert "Verification logged" in blob
        assert "close_bank_account_7392" in blob
        assert "Bank account closed successfully!" in blob

    assert excerpts["official"] == excerpts["self"] == excerpts["hybrid"]


def test_banking_paradigm_card_distinguishes_builtin_and_discoverable() -> None:
    """interactive_policy_dual_control separates builtin vs discoverable tools without missing-evidence penalties."""
    from corsi.adapters.benchmark.judge.paradigm_cards import get_paradigm_card

    card = get_paradigm_card("interactive_policy_dual_control")
    joined = " ".join((*card.anti_false_kill_rules, *card.hard_gate_recipe))
    assert "内置工具" in joined and "discoverable" in joined and "缺少工具" in joined


def test_thin_prior_hybrid_diagnose_and_joint_quality_gate(tmp_path) -> None:
    """Thin-prior hybrid suppresses coverage_gap overfitting while joint gate balances official & QLB."""
    from corsi.orchestration.reward import expand_reward

    parent = SimpleNamespace(snapshot_id="snap-thin")
    ctx = SimpleNamespace(config={"primary_metric": "native.reward"}, record=None)
    rollout = {
        "evaluation_id": "eval-thin",
        "snapshot_id": "snap-thin",
        "split": "train",
        "items": [
            {
                "task_id": "t_false_kill",
                "status": "graded",
                "scores": {"native_pass": 1.0, "native.reward": 1.0},
                "public_feedback": {"checks": [{"criterion_id": "nitpick_chk", "status": "fail", "reason": "nitpick"}]},
                "calls": [{"stage": "execute", "result": {"output": {"choice": "A"}, "trace": [{"role": "user"}]}}],
            },
            {
                "task_id": "t_semantic_gap",
                "status": "graded",
                "scores": {"native_pass": 0.0, "native.reward": 0.0},
                "public_feedback": {
                    "checks": [{"criterion_id": "proc_chk", "status": "pass", "reason": "clean state"}]
                },
                "calls": [{"stage": "execute", "result": {"output": {"choice": "B"}, "trace": [{"role": "user"}]}}],
            },
            {
                "task_id": "t_proc_fail",
                "status": "graded",
                "scores": {"native_pass": 0.0, "native.reward": 0.0},
                "public_feedback": {
                    "checks": [{"criterion_id": "proc_chk", "status": "fail", "reason": "unread turn cited"}]
                },
                "calls": [{"stage": "execute", "result": {"output": {"choice": "C"}, "trace": [{"role": "user"}]}}],
            },
        ],
    }
    lessons = tmp_path / "lessons.jsonl"
    diag = HybridCoPlayDiagnoser(mode="hybrid", lessons_log_path=str(lessons), include_coverage_gap=False)
    rep = json.loads(diag.diagnose(parent, rollout, ctx).summary)
    assert rep["false_kill_count"] == 1
    it_fk, it_gap, it_fail = rep["items"]
    assert it_fk["suppressed_false_kill_checks"] == ["nitpick_chk"]
    assert "coverage_gap" not in it_gap and "official_passed" not in it_gap
    assert it_gap["process_checks_passed"] is True and it_gap["trajectory_excerpt"] == []
    assert it_gap["execution_summary"] == {}
    assert "proc_chk" in it_fail["failed_public_checks"] and len(it_fail["trajectory_excerpt"]) == 1

    # Joint Gate: rejects false self gain, rejects QLB regression, promotes high-QLB policy over 1-item noise
    def _val_rep(nat: float, qlb: float) -> dict[str, object]:
        return {
            "split": "val",
            "complete": True,
            "conditions": {"id": "c-joint"},
            "items": [
                {
                    "task_id": "v1",
                    "repetition": 0,
                    "status": "graded",
                    "scores": {
                        "native.reward": nat,
                        "native_pass": 1.0 if nat >= 1.0 else 0.0,
                        "hard_progress": qlb,
                        "effective_hybrid_progress": max(nat, qlb),
                        "mechanism_purity": 1.0,
                    },
                }
            ],
        }

    gate = HybridCoPlayGate(mode="hybrid", strict=True, quality_weight=0.5, max_quality_regression=0.02)
    p_val = _val_rep(0.5625, 0.7556)
    # 1) False self gain: official drops -0.0625, QLB only +0.0207 -> joint 0.6381 < 0.6591 -> rejected
    assert not gate.decide(_val_rep(0.5000, 0.7763), p_val, ctx).accepted
    # 2) QLB regression cap: lucky official +0.0625 but QLB drops -0.05 -> rejected by quality_regression_cap
    dec_qreg = gate.decide(_val_rep(0.6250, 0.7000), p_val, ctx)
    assert not dec_qreg.accepted and "quality_regression_cap" in dec_qreg.reason
    # 3) Genuine high-QLB breakthrough (+0.18 QLB) survives single-item official noise (-0.0625)
    dec_win = gate.decide(_val_rep(0.5000, 0.9350), p_val, ctx)
    assert dec_win.accepted and "hybrid_joint_score" in dec_win.reason
    # 4) Indecisive checks.judgment_ready < 1 blocks quality-dependent joint promotion
    unready_cand = _val_rep(0.5000, 0.9350)
    unready_cand["items"][0]["scores"]["checks.judgment_ready"] = 0.0
    dec_unready = gate.decide(unready_cand, p_val, ctx)
    assert not dec_unready.accepted and "judgment_incomplete" in dec_unready.reason

    # Verify reward preset forwards new options
    raw_recipe = {
        "reward": {
            "mode": "hybrid",
            "manifest": "checks.json",
            "include_coverage_gap": False,
            "quality_weight": 0.5,
            "max_quality_regression": 0.02,
        },
        "target": {"adapter": {"module": "m", "name": "T"}},
        "orchestrator": {"operators": {}},
        "evaluation": {"benchmark": {"module": "bm", "name": "B", "config": {}}},
    }
    expand_reward(raw_recipe)
    ops = raw_recipe["orchestrator"]["operators"]
    assert ops["diagnose"]["config"]["include_coverage_gap"] is False
    assert ops["gate"]["config"]["quality_weight"] == 0.5
    assert ops["gate"]["config"]["max_quality_regression"] == 0.02


def test_batch1_mechanism_both_sides_json_state_and_split_tool_receipts() -> None:
    """Verify 2x2 mechanism/coverage matrix, JSON state-preserving truncation, and split receipt pairing."""
    from corsi.orchestration.operator.diagnose.hybrid_coplay_diagnose import _summarize_tool_content

    # 1) JSON receipt > 1,200 chars preserves compact state fields as valid JSON <= 1,200 chars
    big_receipt = json.dumps(
        {
            "turns": [{"turn": 7, "role": "user", "content": "detail " * 800, "truncated": False}],
            "budget_exhausted": True,
            "omitted_turn_ids": [8, 9],
            "read_turn_ids": [1, 3, 7],
            "remaining_model_turns": 6,
        }
    )
    summarized = _summarize_tool_content(big_receipt)
    assert len(summarized) <= 1200
    parsed = json.loads(summarized)
    assert parsed["remaining_model_turns"] == 6
    assert parsed["read_turn_ids"] == [1, 3, 7]
    assert parsed["omitted_turn_ids"] == [8, 9]
    assert parsed["budget_exhausted"] is True

    # 2) Split assistant/tool events: 3 consecutive failures count 0 successes, 0 recoveries, 1 thrash loop
    failed_retries = [
        {"role": "assistant", "tool": "submit_answer", "args": '{"choice":"A"}'},
        {"role": "tool", "tool": "submit_answer", "is_error": True, "error": "unread turn"},
    ] * 3
    d_fail = diagnose_trajectory(status="graded", events=failed_retries)
    assert (d_fail.tool_error_steps, d_fail.successful_tool_steps) == (3, 0)
    assert (len(d_fail.recovered_errors), d_fail.thrashing_loops) == (0, 1)

    # Positive control: fail -> modified retry -> tool success records recovery at the receipt step (idx=3)
    healed_pair = [
        {"role": "assistant", "tool": "submit_answer", "args": '{"choice":"A","evidence_turn_ids":[9]}'},
        {"role": "tool", "tool": "submit_answer", "is_error": True, "error": "unread turn 9"},
        {"role": "assistant", "tool": "submit_answer", "args": '{"choice":"A","evidence_turn_ids":[2]}'},
        {"role": "tool", "tool": "submit_answer", "content": '{"submitted":true}'},
    ]
    d_ok = diagnose_trajectory(status="graded", events=healed_pair)
    assert (d_ok.tool_error_steps, d_ok.successful_tool_steps) == (1, 1)
    assert len(d_ok.recovered_errors) == 1 and d_ok.recovered_errors[0].recovered_step == 3

    # 3) 2x2 matrix when single check is in mechanism_check_ids + include_coverage_gap=True
    items = [
        {
            "task_id": f"off{off}_{st}",
            "status": "graded",
            "scores": {"native_pass": float(off)},
            "public_feedback": {"checks": {"checks": [{"criterion_id": "m1", "status": st, "reason": "critique"}]}},
            "calls": [{"stage": "execute", "result": {"trace": [{"role": "user", "content": "q"}]}}],
        }
        for off in (0, 1)
        for st in ("pass", "fail")
    ]
    diag = HybridCoPlayDiagnoser(mode="hybrid", mechanism_check_ids=["m1"], include_coverage_gap=True)
    out = json.loads(
        diag.diagnose(
            SimpleNamespace(snapshot_id="p"),
            {"split": "train", "snapshot_id": "p", "evaluation_id": "e", "items": items},
            SimpleNamespace(config={}),
        ).summary
    )["items"]
    by_tid = {x["task_id"]: x for x in out}
    assert by_tid["off0_pass"]["coverage_gap"] and len(by_tid["off0_pass"]["trajectory_excerpt"]) == 1
    assert by_tid["off0_fail"]["mechanism_improvement_hints"] == {"m1": "critique"}
    assert by_tid["off1_pass"]["trajectory_excerpt"] == [] and not by_tid["off1_pass"]["mechanism_improvement_hints"]
    assert by_tid["off1_fail"]["official_passed"] is True
    assert by_tid["off1_fail"]["mechanism_improvement_hints"] == {"m1": "critique"}
    assert len(by_tid["off1_fail"]["trajectory_excerpt"]) == 1


def test_batch2_state_guard_planning_and_token_tiebreak_boundaries() -> None:
    """Positive and negative controls for confirmation guard, no-op filtering, optional checks, and token tiebreak."""
    from corsi.adapters.benchmark.hybrid.benchmark import _split_check_progress_with_plan
    from corsi.adapters.benchmark.judge.planning import _filter_noop_trivial_checks
    from corsi.adapters.benchmark.judge.policy import admit_dataset

    def _run_guard(before: dict, after: dict, events: list, opts: dict) -> str:
        vals = {"before": before, "after": after, "events": events}
        chk = {
            "id": "g",
            "source": "goal",
            "method": "json_state_confirmation_guard",
            "params": opts,
            "evidence": ["before", "after", "events"],
            "weight": 1,
            "required": True,
            "feedback": True,
        }
        specs = [
            {"id": k, "source": "artifact", "name": k, "format": "json", "selector": {"path": []}, "public": True}
            for k in vals
        ]
        plan = EvaluationPlan.create({"task_id": "t", "requirements": "goal", "checks": [chk]})
        ev_col = collect(specs, lambda s: json.dumps(vals.get(s.get("id"))).encode())
        return str(evaluate(plan, ev_col)["checks"][0]["status"])

    before = {"orders": {"R1": {"v": 1}, "R2": {"v": 1}}}
    after_r1 = {"orders": {"R1": {"v": 2}, "R2": {"v": 1}}}
    after_r2 = {"orders": {"R1": {"v": 1}, "R2": {"v": 2}}}
    opts = {"target_collections": ["orders"], "confirmation_required_tools": ["update", "cancel"]}
    u = {"role": "user", "content": "Please update R1."}
    call_r1 = {"role": "assistant", "tool_calls": [{"name": "update", "arguments": {"id": "R1"}}]}
    good_ev = [u, {"role": "assistant", "content": "Update R1?"}, {"role": "user", "content": "Yes, proceed."}, call_r1]

    # Positive controls: trailing period in user ID, tool receipt after confirmed call, exempt write tool, anaphora
    assert _run_guard(before, after_r1, good_ev, opts) == "pass"
    assert _run_guard(before, after_r1, [*good_ev, {"role": "tool", "tool": "update", "content": "OK"}], opts) == "pass"
    exempt_call = {"role": "assistant", "tool_calls": [{"name": "note_order", "arguments": {"id": "R1"}}]}
    assert _run_guard(before, after_r1, [u, exempt_call], opts) == "pass"
    anaphora_ev = [
        {"role": "user", "content": "Please update R1 to quantity 2."},
        {"role": "assistant", "content": "A $20 fee applies. Confirm updating it?"},
        {"role": "user", "content": "Yes, confirmed."},
        {"role": "assistant", "tool_calls": [{"name": "update", "arguments": {"id": "R1", "quantity": 2}}]},
    ]
    assert _run_guard(before, after_r1, anaphora_ev, opts) == "pass"

    # Negative controls: unconfirmed, empty/user-only events, batch double-write, reused confirm, self-auth, list wipe
    assert _run_guard(before, after_r1, [u, call_r1], opts) == "fail"
    assert _run_guard(before, after_r1, [], opts) == "fail"
    assert _run_guard(before, after_r1, [u], opts) == "fail"
    double_call = {
        "role": "assistant",
        "tool_calls": [{"name": "update", "arguments": {"id": "R1"}}, {"name": "cancel", "arguments": {"id": "R1"}}],
    }
    assert _run_guard(before, after_r1, [*good_ev[:-1], double_call], opts) == "fail"
    reused_ev = [*good_ev, {"role": "tool", "content": "ok"}, {"role": "assistant", "tool": "cancel"}]
    assert _run_guard(before, after_r1, reused_ev, opts) == "fail"
    self_auth = [u, {"role": "assistant", "tool_calls": [{"name": "update", "arguments": {"id": "R2"}}]}]
    assert _run_guard(before, after_r2, self_auth, {"target_collections": ["orders"]}) == "fail"

    # Colleague review boundaries:
    # 1) New assistant proposal after prior confirmation must NOT inherit stale confirmation
    stale_proposal_ev = [
        {"role": "user", "content": "Check R1 and R2."},
        {"role": "assistant", "content": "Update R1?"},
        {"role": "user", "content": "Yes, proceed."},
        {"role": "assistant", "content": "R1 is locked; I will update R2 instead."},
        {"role": "assistant", "tool_calls": [{"name": "update", "arguments": {"id": "R2"}}]},
    ]
    assert _run_guard(before, after_r2, stale_proposal_ev, opts) == "fail"
    # 2) Confirmed `update R1` must NOT authorize `cancel(id="R1")` (operation mismatch)
    op_mismatch_ev = [
        u,
        {"role": "assistant", "content": "Update R1?"},
        {"role": "user", "content": "Yes, proceed."},
        {"role": "assistant", "tool_calls": [{"name": "cancel", "arguments": {"id": "R1"}}]},
    ]
    assert _run_guard(before, after_r1, op_mismatch_ev, opts) == "fail"
    # 3) Confirmed `Update R1?` must NOT authorize `update(id="R2")` even when user mentioned both R1 and R2 earlier
    id_mismatch_ev = [
        {"role": "user", "content": "Look up R1 and R2."},
        {"role": "assistant", "content": "Update R1?"},
        {"role": "user", "content": "Yes, proceed."},
        {"role": "assistant", "tool_calls": [{"name": "update", "arguments": {"id": "R2"}}]},
    ]
    assert _run_guard(before, after_r2, id_mismatch_ev, opts) == "fail"
    # 4) Confirmed `$50` amount or `FL100` flight code must NOT authorize `amount=500` or `flight='FL999'`
    amt_opts = {"target_collections": ["orders"], "confirmation_required_tools": ["refund", "rebook"]}
    amt_mismatch_ev = [
        {"role": "user", "content": "Can you refund $500 for R1?"},
        {"role": "assistant", "content": "Policy caps refund at $50 for R1. Confirm refunding $50?"},
        {"role": "user", "content": "Yes, confirm."},
        {"role": "assistant", "tool_calls": [{"name": "refund", "arguments": {"id": "R1", "amount": 500}}]},
    ]
    assert _run_guard(before, after_r1, amt_mismatch_ev, amt_opts) == "fail"
    amt_match_ev = [*amt_mismatch_ev[:-1], {"role": "assistant", "tool": "refund", "args": {"id": "R1", "amount": 50}}]
    assert _run_guard(before, after_r1, amt_match_ev, amt_opts) == "pass"
    code_mismatch_ev = [
        {"role": "user", "content": "Rebook R1 to FL100."},
        {"role": "assistant", "content": "Confirm rebooking R1 to FL100?"},
        {"role": "user", "content": "Yes, confirm."},
        {"role": "assistant", "tool_calls": [{"name": "rebook", "arguments": {"id": "R1", "flight": "FL999"}}]},
    ]
    assert _run_guard(before, after_r1, code_mismatch_ev, amt_opts) == "fail"
    list_before = {"orders": [{"id": "R1"}, {"id": "R2"}]}
    list_opts = {"target_collections": ["orders"], "allowed_target_keys": {"orders": ["R1"]}}
    assert _run_guard(list_before, {"orders": []}, [u], list_opts) == "fail"
    assert _run_guard({"orders": [{"id": "R1"}]}, {"orders": []}, [u], list_opts) == "pass"
    assert _run_guard({}, {}, [], {"protected_collections": ["orders"]}) == "unknown"

    # No-op filtering drops all-vacuous plans instead of restoring them
    chk_noop = {
        "id": "g",
        "source": "goal",
        "method": "contains",
        "params": {"text": "start"},
        "evidence": ["src"],
        "weight": 1,
        "required": True,
        "feedback": True,
    }
    src_spec = [{"id": "src", "source": "artifact", "name": "src", "format": "text", "selector": {}, "public": True}]
    filtered_plan, dropped_ids = _filter_noop_trivial_checks(
        {"task_id": "d", "requirements": "goal", "checks": [chk_noop]},
        src_spec,
        lambda _: b"start",
    )
    assert filtered_plan["checks"] == [] and dropped_ids == ["g"]

    # Optional-only failed check preserves S-39 vacuous required_pass=1 while lowering quality_lower_bound
    chk_opt = dict(chk_noop, params={"text": "absent"}, required=False)
    opt_rep = evaluate(
        EvaluationPlan.create({"task_id": "d", "requirements": "goal", "checks": [chk_opt]}),
        collect(src_spec, lambda _: b"start"),
    )
    assert opt_rep["metrics"]["required_pass"] == 1.0
    assert opt_rep["metrics"]["quality_lower_bound"] == 0.0
    assert _split_check_progress_with_plan([chk_opt], opt_rep["checks"], 0.0) == (0.0, 0.0)

    # Formal planning.py has no auto-confirm bypass and enforces explicit human resolutions
    import pytest

    from corsi.adapters.benchmark.judge import planning as judge_planning

    assert not hasattr(judge_planning, "confirm_self_supervised")
    assert not hasattr(judge_planning, "build_auto_resolutions")
    partial_draft = draft(
        [
            {
                "plan": {
                    "task_id": "t_rev",
                    "requirements": "Provide a reasonable summary. Include total.",
                    "checks": [
                        {
                            "id": "has_tot",
                            "source": "Include total.",
                            "method": "contains",
                            "evidence": ["src"],
                            "required": True,
                            "weight": 1,
                            "params": {"text": "total"},
                            "feedback": True,
                        }
                    ],
                },
                "split": "val",
                "evidence": src_spec,
                "references": {},
            }
        ]
    )
    with pytest.raises(ValueError, match="Resolve uncovered/partial or ambiguous"):
        confirm(partial_draft, reviewer="human", expected_digest=partial_draft["digest"])

    # Hybrid mechanism_check_ids computes real mechanism_purity even when required=True
    req_mech = dict(chk_noop, id="mech_req", params={"text": "absent"}, required=True)
    mech_rep = evaluate(
        EvaluationPlan.create({"task_id": "d", "requirements": "goal", "checks": [req_mech]}),
        collect(src_spec, lambda _: b"start"),
    )
    assert _split_check_progress_with_plan(
        [req_mech],
        mech_rep["checks"],
        0.25,
        mechanism_check_ids=["mech_req"],
    ) == (0.25, 0.0)

    # Incomplete token metering blocks token tiebreak promotion
    def _tok_rep(tok: int, complete: bool) -> dict[str, object]:
        sc = {"native_pass": 0.0, "effective_hybrid_progress": 0.5, "mechanism_purity": 1.0, "observed_tokens": tok}
        return {
            "split": "val",
            "complete": True,
            "conditions": {"p": 1},
            "usage_complete": complete,
            "items": [{"task_id": "d", "status": "graded", "scores": sc}],
        }

    assert not admit_dataset(_tok_rep(5, False), _tok_rep(100, True)).accepted
    missing_flag = _tok_rep(5, True)
    del missing_flag["usage_complete"]
    assert not admit_dataset(missing_flag, _tok_rep(100, True)).accepted
    assert admit_dataset(_tok_rep(5, True), _tok_rep(100, True)).accepted


def test_personamem_ablation_repro_preparation_and_mode_selection(tmp_path) -> None:
    from pathlib import Path

    from corsi.adapters.benchmark.judge.planning import unpack
    from tests.acceptance.hybrid_reward.prepare_personamem_ablation import (
        EXPECTED_SEED_ROOT_ID,
        prepare_ablation_workspace,
    )
    from tests.acceptance.hybrid_reward.run_personamem_ablation import _select_mode_representative

    meta = prepare_ablation_workspace(tmp_path / "pm2_study", mock_dataset=True, validate_recipes=True)
    assert meta["root_id"] == EXPECTED_SEED_ROOT_ID
    assert set(meta["recipes"]) == {"official", "self", "hybrid"}
    rows, _ = unpack(json.loads(Path(meta["manifest_path"]).read_bytes()))
    manifest_tids = {str(row["plan"]["task_id"]) for row in rows}
    assert manifest_tids.isdisjoint(set(meta["splits"]["test"]))

    pool = [
        {"snapshot_id": "s_high_off_low_q", "policy_sha256": "sha_a", "accepted_order": 0},
        {"snapshot_id": "s_high_q_balanced", "policy_sha256": "sha_b", "accepted_order": 1},
    ]
    val_map = {
        "sha_a": {"mean_pass_rate": 0.625, "mean_astra_required_pass": 0.50, "mean_astra_qlb": 0.55},
        "sha_b": {"mean_pass_rate": 0.5833, "mean_astra_required_pass": 0.875, "mean_astra_qlb": 0.89},
    }
    off_sel, _ = _select_mode_representative("official", pool, val_map, 0.5)
    self_sel, _ = _select_mode_representative("self", pool, val_map, 0.5)
    hyb_sel, _ = _select_mode_representative("hybrid", pool, val_map, 0.5)
    assert off_sel["snapshot_id"] == "s_high_off_low_q"
    assert self_sel["snapshot_id"] == "s_high_q_balanced"
    assert hyb_sel["snapshot_id"] == "s_high_q_balanced"

    no_prior_meta = prepare_ablation_workspace(
        tmp_path / "pm2_no_prior",
        mock_dataset=True,
        validate_recipes=True,
        use_paradigm_priors=False,
    )
    assert no_prior_meta["use_paradigm_priors"] is False
    np_rows, no_prior_info = unpack(json.loads(Path(no_prior_meta["manifest_path"]).read_bytes()))
    assert no_prior_info["provenance"].startswith("no_prior:")
    np_check_ids = {chk["id"] for row_item in np_rows for chk in row_item["plan"]["checks"]}
    import yaml

    np_hybrid_doc = yaml.safe_load(Path(no_prior_meta["recipes"]["hybrid"]).read_text(encoding="utf-8"))
    assert set(np_hybrid_doc["reward"]["mechanism_check_ids"]) <= np_check_ids


def test_propose_self_supervised_allows_disabling_paradigm_priors(tmp_path):
    import pytest

    from corsi.adapters.benchmark.judge.planning import propose_self_supervised

    captured_prompts: list[str] = []

    class _StubJudgeClient:
        provider = "stub"
        model = "compiler"

        def complete(self, messages, timeout):
            _ = timeout
            captured_prompts.append(str(messages[0].get("content") or ""))
            payload = json.dumps(
                {
                    "task_id": "t_np",
                    "checks": [
                        {
                            "id": "chk_out",
                            "source": "Write report.txt",
                            "method": "contains",
                            "evidence": ["priv_ev"],
                            "required": True,
                            "weight": 1,
                            "params": {"text": "SUMMARY"},
                            "feedback": True,
                        }
                    ],
                }
            )
            return payload, attempt_usage(12, 8, 0)

    ev_specs = [
        {"id": "pub_ev", "source": "answer", "name": "answer", "format": "text", "selector": {}, "public": True},
        {"id": "priv_ev", "source": "reference", "name": "secret", "format": "text", "selector": {}, "public": False},
    ]
    refs = {"secret": {"text": "gold", "public": False}}

    with pytest.raises(ValueError, match="boolean"):
        propose_self_supervised(
            _StubJudgeClient(),
            task_id="t_np",
            requirements="Write report.txt",
            evidence=ev_specs,
            references=refs,
            split="train",
            use_paradigm_priors="false",
        )

    lessons_file = tmp_path / "lessons.jsonl"
    lessons_file.write_text(
        json.dumps({"task_id": "t_prev", "check_id": "chk_strict", "receipt": "over-strict"}) + "\n",
        encoding="utf-8",
    )
    out_no_prior = propose_self_supervised(
        _StubJudgeClient(),
        task_id="t_np",
        requirements="Write report.txt",
        evidence=ev_specs,
        references=refs,
        split="train",
        file_paths=("report.csv",),
        false_kill_lessons_path=lessons_file,
        use_paradigm_priors=False,
    )
    assert out_no_prior["status"] == "ok"
    assert out_no_prior["draft"]["provenance"] == "no_prior_self_supervised"
    # Public feedback sanitization still applies when priors are disabled
    assert out_no_prior["draft"]["rows"][0]["plan"]["checks"][0]["feedback"] is False

    out_with_prior = propose_self_supervised(
        _StubJudgeClient(),
        task_id="t_np",
        requirements="Write report.txt",
        evidence=ev_specs,
        references=refs,
        split="train",
        file_paths=("report.csv",),
        false_kill_lessons_path=lessons_file,
        use_paradigm_priors=True,
    )
    assert out_with_prior["status"] == "ok"
    assert out_with_prior["draft"]["provenance"] == "paradigm_self_supervised"
    assert len(captured_prompts) == 2
    assert "DOMAIN GRADER PARADIGM REFERENCE" not in captured_prompts[0]
    assert "chk_strict" in captured_prompts[0]
    assert "DOMAIN GRADER PARADIGM REFERENCE" in captured_prompts[1]
    assert "chk_strict" in captured_prompts[1]
