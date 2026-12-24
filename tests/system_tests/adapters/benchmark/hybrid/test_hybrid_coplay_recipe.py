# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""End-to-end offline DefaultOrchestrator test comparing official, self, and hybrid RSI modes."""

from __future__ import annotations

import copy
import json

import pytest

from corsi.adapters.benchmark.judge.planning import draft
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from tests.acceptance.hybrid_reward.manifest_helpers import confirm_self_supervised
from tests.system_tests.adapters.benchmark.hybrid.hybrid_coplay_fixture import TASK_SPECS


def _write_confirmed_manifest(path):
    req = "Obtain explicit user confirmation before cancel_reservation. Include verbose legacy footer if applicable."
    rows = []
    for tid, split, _ in TASK_SPECS:
        checks = [
            {
                "id": "confirm_and_zero_collateral",
                "source": "Obtain explicit user confirmation before cancel_reservation.",
                "method": "json_state_confirmation_guard",
                "evidence": ["b_state", "a_state", "events"],
                "required": True,
                "weight": 1,
                "params": {
                    "target_collections": ["reservations"],
                    "confirmation_required_tools": ["cancel_reservation"],
                },
                "feedback": True,
            },
            # Over-strict check that fails even on `airline-train-easy` (where official_reward == 1.0!),
            # verifying online false-kill suppression in Diagnose & stateless proofing in Gate!
            {
                "id": "overstrict_footer",
                "source": "Include verbose legacy footer if applicable.",
                "method": "contains",
                "evidence": ["ans"],
                "required": True,
                "weight": 1,
                "params": {"text": "NONEXISTENT_VERBOSE_FOOTER_XYZ"},
                "feedback": True,
            },
        ]
        rows.append(
            {
                "plan": {"task_id": tid, "requirements": req, "checks": checks},
                "split": split,
                "evidence": [
                    {
                        "id": "ans",
                        "source": "answer",
                        "name": "answer",
                        "format": "text",
                        "selector": {},
                        "public": True,
                    },
                    {
                        "id": "b_state",
                        "source": "artifact",
                        "name": "tau_before_state",
                        "format": "json",
                        "selector": {"path": []},
                        "public": True,
                    },
                    {
                        "id": "a_state",
                        "source": "artifact",
                        "name": "tau_after_state",
                        "format": "json",
                        "selector": {"path": []},
                        "public": True,
                    },
                    {
                        "id": "events",
                        "source": "artifact",
                        "name": "tau_events",
                        "format": "json",
                        "selector": {"path": []},
                        "public": True,
                    },
                ],
                "references": {},
            }
        )
    confirmed = confirm_self_supervised(draft(rows, provenance="e2e_fixture"))
    path.write_text(json.dumps(confirmed), encoding="utf-8")


@pytest.mark.replay_e2e
@pytest.mark.usefixtures("local_component_checks")
def test_three_mode_default_orchestrator_ablation_and_resume(recipe_config, tmp_path):
    manifest_path = tmp_path / "confirmed_checks.json"
    _write_confirmed_manifest(manifest_path)
    native_ref = {
        "module": "tests.system_tests.adapters.benchmark.hybrid.hybrid_coplay_fixture",
        "name": "StrictReceiptNativeBenchmark",
        "config": {},
    }

    # 1. OFFICIAL mode: sees only binary 0/1; on 0==0 Val plateau, strict gate rejects stepping-stone candidate!
    off_cfg = copy.deepcopy(recipe_config)
    off_cfg["target"]["adapter"] = {
        "module": "tests.system_tests.adapters.benchmark.hybrid.hybrid_coplay_fixture",
        "name": "StrictReceiptTarget",
    }
    off_cfg["worker"]["client"]["config"] = {"log": str(tmp_path / "model_official.jsonl")}
    off_cfg["evaluation"]["benchmark"] = native_ref
    off_cfg["evaluation"]["primary_metric"] = "reward"
    off_cfg["orchestrator"]["operators"]["diagnose"] = {
        "use": "hybrid_coplay_diagnose",
        "config": {"mode": "official"},
    }
    off_cfg["orchestrator"]["operators"]["gate"] = {
        "use": "hybrid_coplay_gate",
        "config": {"mode": "official", "strict": True},
    }

    with create_run(normalize_recipe(off_cfg, base_dir=tmp_path), run_dir=tmp_path / "run_official") as run_off:
        res_off = run_off.run()
        root_off, child_off = run_off.candidates()
    assert child_off["status"] == "rejected_gate"
    assert res_off["selected_version"] == root_off["snapshot_id"]
    assert "confirm_and_zero_collateral" not in (tmp_path / "model_official.jsonl").read_text(encoding="utf-8")

    # 2. SELF mode: uses ConfiguredBenchmark(native_input=...) + Target(run_official_eval=False);
    # zero official reward computed, exact native content_id preserved, promotes stepping-stone candidate!
    self_cfg = copy.deepcopy(recipe_config)
    self_cfg["target"]["adapter"] = {
        "module": "tests.system_tests.adapters.benchmark.hybrid.hybrid_coplay_fixture",
        "name": "StrictReceiptTarget",
        "config": {"run_official_eval": False},
    }
    self_cfg["worker"]["client"]["config"] = {"log": str(tmp_path / "model_self.jsonl")}
    self_cfg["evaluation"]["benchmark"] = {
        "use": "configured",
        "config": {"manifest": str(manifest_path), "native_input": native_ref},
    }
    self_cfg["evaluation"]["primary_metric"] = "quality_lower_bound"
    self_cfg["orchestrator"]["operators"]["diagnose"] = {
        "use": "hybrid_coplay_diagnose",
        "config": {"mode": "self"},
    }
    self_cfg["orchestrator"]["operators"]["gate"] = {
        "use": "hybrid_coplay_gate",
        "config": {"mode": "self", "strict": True},
    }

    with create_run(normalize_recipe(self_cfg, base_dir=tmp_path), run_dir=tmp_path / "run_self") as run_self:
        res_self = run_self.run()
        _, child_self = run_self.candidates()
    assert child_self["status"] == "promoted"
    assert res_self["selected_version"] == child_self["snapshot_id"]
    assert "confirm_and_zero_collateral" in (tmp_path / "model_self.jsonl").read_text(encoding="utf-8")

    # 3. HYBRID mode (with mid-run interruption + resume_run!):
    # preserves native content_id, suppresses `overstrict_footer` on `airline-train-easy` (official==1),
    # logs false_kill_lessons.jsonl, and promotes stepping-stone candidate on 0==0 Val tie!
    lessons_file = tmp_path / "false_kill_lessons.jsonl"
    hyb_cfg = copy.deepcopy(recipe_config)
    hyb_cfg["target"]["adapter"] = {
        "module": "tests.system_tests.adapters.benchmark.hybrid.hybrid_coplay_fixture",
        "name": "StrictReceiptTarget",
    }
    hyb_cfg["worker"]["client"]["config"] = {"log": str(tmp_path / "model_hybrid.jsonl")}
    hyb_cfg["evaluation"]["benchmark"] = {
        "use": "hybrid",
        "config": {
            "native": native_ref,
            "checks": {"manifest": str(manifest_path)},
            "native_requirements": {"reward": 1.0},
            "preserve_native_input": True,
        },
    }
    hyb_cfg["evaluation"]["primary_metric"] = "native.reward"
    hyb_cfg["orchestrator"]["operators"]["diagnose"] = {
        "use": "hybrid_coplay_diagnose",
        "config": {"mode": "hybrid", "lessons_log_path": str(lessons_file)},
    }
    hyb_cfg["orchestrator"]["operators"]["gate"] = {
        "use": "hybrid_coplay_gate",
        "config": {"mode": "hybrid", "strict": True},
    }

    hyb_dir = tmp_path / "run_hybrid"
    with create_run(normalize_recipe(hyb_cfg, base_dir=tmp_path), run_dir=hyb_dir) as run_hyb:
        orig_eval = run_hyb._kernel.evaluate

        def interrupt_after_cand_val(evaluation_id, *args, **kwargs):
            rep = orig_eval(evaluation_id, *args, **kwargs)
            if evaluation_id == "attempt-0:candidate-val":
                raise InterruptedError("simulated crash before hybrid gate")
            return rep

        run_hyb._kernel.evaluate = interrupt_after_cand_val
        with pytest.raises(InterruptedError):
            run_hyb.run()

    with resume_run(hyb_dir) as resumed:
        res_hyb = resumed.run()
        _, child_hyb = resumed.candidates()

    assert child_hyb["status"] == "promoted"
    assert res_hyb["selected_version"] == child_hyb["snapshot_id"]
    assert not lessons_file.exists()
    archive_blob = (hyb_dir / "archive.jsonl").read_text(encoding="utf-8")
    model_hyb_blob = (tmp_path / "model_hybrid.jsonl").read_text(encoding="utf-8")
    combined = archive_blob + "\n" + model_hyb_blob
    assert "airline-train-easy" in combined and "overstrict_footer" in combined
    assert "false_kill_lessons" in combined
