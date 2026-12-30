# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for MIPROv2 config, TPE sampler, demo builder, prompt templates, operators, and recipe."""

from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.miprov2 import orchestrator as miprov2_orch
from corsi.algorithm.miprov2.checkpoint import CHECKPOINT
from corsi.algorithm.miprov2.config import (
    DEFAULT_DEMO_END_MARKER,
    DEFAULT_DEMO_START_MARKER,
    PLAN,
    is_zeroshot,
    normalize_config,
    prepare,
    resolve_search_dimensions,
)
from corsi.algorithm.miprov2.demos import (
    build_demo_candidate_sets,
    compose_prompt_with_demos,
    extract_bootstrap_demos,
    format_demo_list,
    strip_demo_block,
)
from corsi.algorithm.miprov2.operators.diagnose.miprov2_proposer import MIPROv2Proposer
from corsi.algorithm.miprov2.operators.optimize.miprov2_composer import MIPROv2PromptComposer
from corsi.algorithm.miprov2.prompt_templates import (
    TIPS,
    build_dataset_descriptor_messages,
    build_instruction_proposal_messages,
    build_observation_summarizer_messages,
    build_program_description_messages,
    strip_instruction_prefix,
)
from corsi.algorithm.miprov2.tpe import CategoricalTPE
from corsi.application.experiment import plan_experiment
from corsi.contracts.models import DiagnosisReport, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import ConfigurationError
from tests.support.paths import PROJECT


class _FakeCandidate:
    def __init__(self, files: dict[str, bytes], editable: set[str]):
        self.files = dict(files)
        self._editable = set(editable)

    def access(self, path: str) -> str:
        return "editable" if path in self._editable else "readonly"

    def read_bytes(self, path: str) -> bytes:
        return self.files[path]

    def write_bytes(self, path: str, content: bytes) -> None:
        self.files[path] = content


def _make_tasks(train_n: int = 2, val_n: int = 2):
    tasks = [SimpleNamespace(task_id=f"tr-{i}", split="train") for i in range(train_n)]
    tasks.extend(SimpleNamespace(task_id=f"va-{i}", split="val") for i in range(val_n))
    return tasks


def test_config_defaults_and_auto_presets():
    cfg = normalize_config({})
    assert cfg["auto"] is None
    assert cfg["max_bootstrapped_demos"] == 4
    assert cfg["max_labeled_demos"] == 4
    assert cfg["minibatch"] is True
    assert not is_zeroshot(cfg)

    light = normalize_config({"auto": "light"})
    dims_light = resolve_search_dimensions(light, num_files=1)
    assert dims_light["base_n"] == 6
    assert dims_light["num_instruct_candidates"] == 3
    assert dims_light["num_fewshot_candidates"] == 6
    assert dims_light["num_trials"] >= 9

    medium = normalize_config({"auto": "medium"})
    dims_med = resolve_search_dimensions(medium, num_files=1)
    assert dims_med["base_n"] == 12
    assert dims_med["num_instruct_candidates"] == 6
    assert dims_med["num_fewshot_candidates"] == 12

    zeroshot = normalize_config({"auto": "light", "max_bootstrapped_demos": 0, "max_labeled_demos": 0})
    assert is_zeroshot(zeroshot)
    dims_zs = resolve_search_dimensions(zeroshot, num_files=1)
    assert dims_zs["num_instruct_candidates"] == 6
    assert dims_zs["num_fewshot_candidates"] == 1


def test_config_validation_rejects_invalid_values():
    with pytest.raises(ConfigurationError, match="auto"):
        normalize_config({"auto": "ultra"})
    with pytest.raises(ConfigurationError, match="tpe_gamma"):
        normalize_config({"tpe_gamma": 1.0})
    with pytest.raises(ConfigurationError, match="minibatch_size"):
        normalize_config({"minibatch_size": 0})
    with pytest.raises(ConfigurationError, match="demo_section_header"):
        normalize_config({"demo_section_header": "   "})


def test_prepare_validates_stages_and_splits():
    ops = {"diagnose": object(), "optimize": object(), "filter": object()}
    normalized, identity, ok = prepare({}, operators=ops, tasks=_make_tasks(2, 2))
    assert ok is True
    assert "seed" not in identity
    assert normalized["minibatch"] is True

    with pytest.raises(ValueError, match="requires operator stage"):
        prepare({}, operators={"diagnose": object()}, tasks=_make_tasks(2, 2))
    with pytest.raises(ValueError, match="nonempty Train split"):
        prepare({}, operators=ops, tasks=_make_tasks(0, 2))
    with pytest.raises(ValueError, match="nonempty Validation split"):
        prepare({}, operators=ops, tasks=_make_tasks(2, 0))


def test_categorical_tpe_determinism_convergence_and_roundtrip():
    def _run_sequence(seed: int, direction: str, multivariate: bool):
        rng = random.Random(seed)
        tpe = CategoricalTPE(
            (4, 4),
            direction=direction,
            n_startup_trials=4,
            multivariate=multivariate,
        )
        # True optimum at (2, 3) for maximize or (0, 1) for minimize.
        picks = []
        for _ in range(18):
            combo = tpe.suggest(rng)
            picks.append(combo)
            if direction == "maximize":
                score = 1.0 if combo == (2, 3) else (0.5 if combo[0] == 2 or combo[1] == 3 else 0.1)
            else:
                score = 0.05 if combo == (0, 1) else (0.4 if combo[0] == 0 or combo[1] == 1 else 0.9)
            tpe.tell(combo, score)
        return picks, tpe

    picks_a, tpe_a = _run_sequence(123, "maximize", True)
    picks_b, _ = _run_sequence(123, "maximize", True)
    assert picks_a == picks_b

    # Verify serialization round-trip preserves exact future suggestions.
    restored = CategoricalTPE.from_dict(tpe_a.to_dict())
    assert restored.observations == tpe_a.observations
    assert restored.suggest(random.Random(99)) == tpe_a.suggest(random.Random(99))

    # After learning, TPE should strongly favor the optimal joint region.
    tpe_guided = CategoricalTPE((3, 3), direction="maximize", n_startup_trials=2, multivariate=True)
    for combo, score in [((0, 0), 0.1), ((0, 1), 0.1), ((1, 0), 0.1), ((2, 2), 0.95), ((2, 2), 0.98)]:
        tpe_guided.tell(combo, score)
    suggestion = tpe_guided.suggest(random.Random(7))
    assert suggestion[0] == 2 or suggestion[1] == 2

    # Minimize direction and independent mode also work cleanly.
    picks_min, tpe_min = _run_sequence(42, "minimize", False)
    assert len(picks_min) == 18
    assert tpe_min.direction == "minimize"

    # Cardinality-1 dimension (zeroshot mode) always produces 0 in that slot.
    zs_tpe = CategoricalTPE((4, 1), direction="maximize", n_startup_trials=2)
    zs_rng = random.Random(5)
    for _ in range(6):
        c = zs_tpe.suggest(zs_rng)
        assert c[1] == 0
        zs_tpe.tell(c, float(c[0]) * 0.2)


def test_extract_bootstrap_demos_and_set_construction():
    train_report = {
        "split": "train",
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "public_input": {"question": "What is 2+2?"},
                "scores": {"score": 1.0},
                "calls": [{"stage": "execute", "status": "ok", "result": {"output": {"task_prompt": "What is 2+2?", "answer": "4"}}}],
            },
            {
                "task_id": "t2",
                "status": "graded",
                "public_input": {"question": "Capital of France?"},
                "scores": {"score": 0.9},
                "calls": [{"stage": "execute", "status": "ok", "result": {"output": {"answer": "Paris"}}}],
                "public_feedback": {"reference_answer": "Paris"},
            },
            {
                "task_id": "t3",
                "status": "graded",
                "public_input": {"question": "Wrong answer?"},
                "scores": {"score": 0.0},
                "calls": [{"stage": "execute", "status": "ok", "result": {"output": {"answer": "wrong"}}}],
            },
        ],
    }

    boot, labeled = extract_bootstrap_demos(train_report, primary_metric="score", direction="maximize")
    assert [item["task_id"] for item in boot] == ["t1", "t2"]
    assert len(labeled) == 1
    assert labeled[0]["output"] == "Paris"

    boot_thresh, _ = extract_bootstrap_demos(
        train_report, primary_metric="score", direction="maximize", metric_threshold=0.95
    )
    assert [item["task_id"] for item in boot_thresh] == ["t1"]

    sets = build_demo_candidate_sets(
        boot,
        labeled,
        num_candidate_sets=5,
        max_bootstrapped_demos=2,
        max_labeled_demos=1,
        rng=random.Random(42),
    )
    assert len(sets) == 5
    assert sets[0] == []
    assert sets[1][0]["source"] == "labeled"
    assert len(sets[2]) >= 1

    # Zero-shot yields single empty set.
    zs_sets = build_demo_candidate_sets(
        boot,
        labeled,
        num_candidate_sets=5,
        max_bootstrapped_demos=0,
        max_labeled_demos=0,
        rng=random.Random(42),
    )
    assert zs_sets == [[]]


def test_prompt_composition_idempotency_and_templates():
    demos_list = [{"input": "Q1", "output": "A1"}, {"input": "Q2", "output": "A2"}]
    composed = compose_prompt_with_demos("Base instruction.", demos_list, header="## Few-Shot")
    assert DEFAULT_DEMO_START_MARKER in composed
    assert DEFAULT_DEMO_END_MARKER in composed
    assert "## Few-Shot" in composed
    assert "Q1" in composed and "A2" in composed
    assert strip_demo_block(composed) == "Base instruction."

    # Re-composing on already-composed text does not nest demo blocks.
    recomposed = compose_prompt_with_demos(composed, [], header="## Few-Shot")
    assert recomposed == "Base instruction.\n"

    assert strip_instruction_prefix('Proposed Instruction: "Solve carefully."') == "Solve carefully."
    assert strip_instruction_prefix("```markdown\nBe concise.\n```") == "Be concise."
    assert len(TIPS) == 6
    assert build_dataset_descriptor_messages("Ex 1", [])[0]["role"] == "system"
    assert "COMPLETE" in build_dataset_descriptor_messages("Ex 2", ["Obs 1"])[0]["content"]
    assert build_observation_summarizer_messages(["Obs 1"])[1]["role"] == "user"
    assert build_program_description_messages({"prompts/system.md": "Solve"}, format_demo_list(demos_list))
    inst_msgs = build_instruction_proposal_messages(
        basic_instruction="Solve the task.",
        target_path="prompts/system.md",
        dataset_summary="QA tasks.",
        program_summary="Single prompt agent.",
        task_demos_text=format_demo_list(demos_list),
        tip_text=TIPS["persona"],
        prior_candidates=["Solve the task."],
    )
    assert "Dataset Description:" in inst_msgs[1]["content"]
    assert "persona" in inst_msgs[1]["content"].lower()


def test_proposer_and_composer_validation_and_execution():
    proposer_cfg = MIPROv2Proposer.normalize_config(
        {"optimization_object": {"kind": "instruction", "paths": ["prompts/system.md"]}},
        base_dir=PROJECT,
    )
    assert proposer_cfg["optimization_object"]["paths"] == ["prompts/system.md"]

    composer_cfg = MIPROv2PromptComposer.normalize_config(
        {
            "objective": "Optimize prompt.",
            "optimization_object": {"kind": "instruction", "paths": ["prompts/system.md"]},
        },
        base_dir=PROJECT,
    )
    composer = MIPROv2PromptComposer(**composer_cfg)
    candidate = _FakeCandidate({"prompts/system.md": b"Old\n", "README.md": b"Doc\n"}, {"prompts/system.md"})
    records: list[tuple[str, dict]] = []
    ctx = SimpleNamespace(record=lambda name, payload: records.append((name, payload)))
    diag = DiagnosisReport(
        parent_snapshot_id="root",
        summary=json.dumps(
            {
                "schema": PLAN,
                "mode": "compose",
                "combo": [1, 1],
                "files": {
                    "prompts/system.md": {
                        "instruction": "Improved instruction.",
                        "demos": [{"input": "Hi", "output": "Hello"}],
                    }
                },
            }
        ),
        plan=PLAN,
    )
    composer.optimize(candidate, diag, ctx)
    updated = candidate.files["prompts/system.md"].decode("utf-8")
    assert "Improved instruction." in updated
    assert DEFAULT_DEMO_START_MARKER in updated
    assert records and records[0][0] == "miprov2-composed"

    # Rejects editing path outside optimization_object / Scope.
    bad_diag = DiagnosisReport(
        parent_snapshot_id="root",
        summary=json.dumps(
            {
                "schema": PLAN,
                "mode": "compose",
                "files": {"README.md": {"instruction": "Illegal.", "demos": []}},
            }
        ),
        plan=PLAN,
    )
    with pytest.raises(InvalidOperatorOutput, match="outside configured optimization_object"):
        composer.optimize(candidate, bad_diag, ctx)

    # Rejects missing miprov2 payload in Proposer.
    proposer = MIPROv2Proposer()
    snap = ScopeView("root", {"prompts/system.md": b"Seed\n"})
    with pytest.raises(InvalidOperatorOutput, match="stage_notes"):
        proposer.diagnose(snap, {"split": "train", "items": []}, SimpleNamespace(record=lambda *a, **kw: None))


def test_recipe_checkpoint_and_example_config_load(tmp_path):
    assert getattr(miprov2_orch, "RETIRES_ORCHESTRATOR_SEED", False) is True

    recipe_path = PROJECT / "corsi/algorithm/miprov2/recipe.yaml"
    raw = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
    assert raw["scope_limit"] == {"editable": ["prompt"], "readonly": []}
    assert raw["orchestrator"]["use"] == "miprov2"
    assert "seed" not in raw["orchestrator"]["config"]

    saved = CHECKPOINT.dump(
        {
            "retained": ["s0", "s1"],
            "best_snapshot": "s1",
            "best_val_eval_id": "e1",
            "full_val_evals": {"0,0": {"snapshot_id": "s0", "eval_id": "baseline", "score": 0.2}},
            "eval_ids": ["baseline", "e1"],
        }
    )
    assert saved.snapshots == ("s0", "s1")
    assert saved.evaluations == ("baseline", "e1")

    example = PROJECT / "examples/searchqa/variants/liteagent-searchqa-miprov2.yaml"
    planned = plan_experiment(example, tmp_path / "miprov2-plan")
    assert planned["recipe"]["orchestrator"]["use"] == "miprov2"
    assert planned["recipe"]["loop"]["run_seed"] == 42


def test_review_regressions_demos_tpe_reject_auto_heavy_and_namespace():
    # 1. All-zero baseline yields 0 bootstrapped demos; plural reference_answers & task_inputs fallback work.
    zero_report = {
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "scores": {"score": 0.0},
                "public_feedback": {"reference_answers": ["Paris", "paris"]},
                "calls": [{"stage": "execute", "result": {"output": {"answer": "Lyon"}}}],
            }
        ]
    }
    boot, labeled = extract_bootstrap_demos(
        zero_report,
        primary_metric="score",
        direction="maximize",
        task_inputs={"t1": {"question": "Capital of France?"}},
    )
    assert boot == []
    assert len(labeled) == 1
    assert labeled[0]["input"] == "Capital of France?"
    assert labeled[0]["output"] == "Paris"

    # 2. TPE excludes rejected combos after startup and persists rejections across roundtrip.
    tpe = CategoricalTPE((2, 2), direction="maximize", n_startup_trials=2)
    tpe.tell((0, 0), 0.1)
    tpe.tell((0, 1), 0.2)
    tpe.reject((1, 0))
    restored = CategoricalTPE.from_dict(tpe.to_dict())
    assert restored.rejected == ((1, 0),)
    rng = random.Random(7)
    for _ in range(10):
        assert restored.suggest(rng) != (1, 0)

    # 3. recipe.yaml leaves num_trials/num_candidates unset so auto='heavy' derives 27 trials.
    raw_recipe = yaml.safe_load((PROJECT / "corsi/algorithm/miprov2/recipe.yaml").read_text(encoding="utf-8"))
    assert raw_recipe["orchestrator"]["config"]["num_trials"] is None
    assert raw_recipe["orchestrator"]["config"]["num_candidates"] is None
    heavy_cfg = normalize_config({**raw_recipe["orchestrator"]["config"], "auto": "heavy"})
    assert resolve_search_dimensions(heavy_cfg, num_files=1)["num_trials"] == 27

    # 4. prepare() returns single-key miprov2 namespace.
    ops = {"diagnose": object(), "optimize": object(), "filter": object()}
    _, identity, _ = prepare({}, operators=ops, tasks=_make_tasks(2, 2))
    assert list(identity) == ["miprov2"]
    assert "seed" not in identity["miprov2"]
