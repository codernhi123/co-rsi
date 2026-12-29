# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for EvoPrompt config, templates, selection, operator, and experiment binding."""

from __future__ import annotations

import random
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.evoprompt.config import normalize_config, prepare, validate_loop
from corsi.algorithm.evoprompt.operators.optimize.evoprompt_evolver import EvoPromptEvolver
from corsi.algorithm.evoprompt.orchestrator import (
    _best_in_population,
    _resolve_demo_domain,
    _roulette_weights,
    _select_ga_parent_pairs,
    _select_k_init,
)
from corsi.algorithm.evoprompt.prompt_templates import (
    extract_final_prompt,
    render_de_prompt,
    render_ga_prompt,
    render_paraphrase_prompt,
)
from corsi.application.evolution import compile_policy
from corsi.application.experiment import load_experiment
from corsi.application.native_methods import METHOD_FLOWS, NORMAL_ENDINGS, completed, method_recipe
from corsi.application.recipe.policy import normalize_scope
from corsi.contracts.models import DiagnosisReport, EditTask, OperatorContext
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import ConfigurationError

pytestmark = pytest.mark.unit


def _fake_tasks(splits):
    return [SimpleNamespace(task_id=f"{s}-{i}", split=s) for i, s in enumerate(splits)]


def test_normalize_config_defaults_and_validation():
    cfg = normalize_config({})
    assert cfg["evo_mode"] == "de"
    assert cfg["popsize"] == 10
    assert cfg["budget"] == 10
    assert cfg["sel_mode"] == "wheel"
    assert cfg["ga_mode"] == "topk"
    assert cfg["template"] == "v1"
    assert cfg["donor_random"] is False
    assert cfg["demo_domain"] == "auto"
    assert cfg["initial_mode"] == "para_topk"
    assert cfg["initial_prompts"] == []
    assert cfg["seed"] is None
    assert cfg["max_workers"] == 1
    assert cfg["max_generation_retries"] == 2
    assert cfg["max_val_candidates"] == 3
    assert cfg["deduplicate_population"] is True

    # GA allows popsize=2, DE requires popsize>=4
    assert normalize_config({"evo_mode": "ga", "popsize": 2})["popsize"] == 2
    assert normalize_config({"evo_mode": "de", "popsize": 4})["popsize"] == 4
    with pytest.raises(ConfigurationError):
        normalize_config({"evo_mode": "de", "popsize": 3})
    with pytest.raises(ConfigurationError):
        normalize_config({"evo_mode": "ga", "popsize": 1})


@pytest.mark.parametrize(
    "bad",
    [
        {"evo_mode": "pso"},
        {"sel_mode": "elite"},
        {"ga_mode": "merge"},
        {"template": "v4"},
        {"demo_domain": "math"},
        {"initial_mode": "uniform"},
        {"donor_random": "yes"},
        {"initial_prompts": "not-a-list"},
        {"initial_prompts": [""]},
        {"initial_prompts": ["bad\x00prompt"]},
        {"budget": 0},
    ],
)
def test_normalize_config_rejects_invalid_values(bad):
    with pytest.raises(ConfigurationError):
        normalize_config(bad)


def test_prepare_requires_nonempty_train_and_val():
    cfg, state, flag = prepare({"popsize": 4, "budget": 2}, tasks=_fake_tasks(["train", "val"]))
    assert cfg["popsize"] == 4 and state["search"]["budget"] == 2 and flag is False

    with pytest.raises(ValueError, match="Train and Validation"):
        prepare({}, tasks=_fake_tasks(["train"]))
    with pytest.raises(ValueError, match="Train and Validation"):
        prepare({}, tasks=_fake_tasks(["val"]))


def test_validate_loop_checks_scheduling_quotas():
    serial_cfg = normalize_config({"popsize": 4, "max_workers": 1})
    validate_loop(serial_cfg, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}}})

    parallel_cfg = normalize_config({"popsize": 6, "max_workers": 3})
    validate_loop(parallel_cfg, {"scheduling": {"quotas": {"search": {"frontier": 3}, "compute": {"slots": 3}}}})
    with pytest.raises(ValueError, match="loop.scheduling"):
        validate_loop(parallel_cfg, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 4}}}})
    with pytest.raises(ValueError, match="loop.scheduling"):
        validate_loop(parallel_cfg, {"scheduling": {"quotas": {"search": {"frontier": 4}, "compute": {"slots": 2}}}})


def test_templates_and_prompt_extraction_fidelity():
    assert _resolve_demo_domain({"evo_mode": "de", "demo_domain": "auto"}) == "sim"
    assert _resolve_demo_domain({"evo_mode": "ga", "demo_domain": "auto"}) == "cls"
    assert _resolve_demo_domain({"evo_mode": "ga", "demo_domain": "qa"}) == "qa"

    para = render_paraphrase_prompt("Solve carefully.")
    assert "Generate a variation of the following instruction while keeping the semantic meaning." in para
    assert "Input:Solve carefully.\nOutput:" in para

    # Single-pass substitution does not corrupt literal placeholder strings inside prompts
    ga_text = render_ga_prompt("Use <prompt2> verbatim", "Second prompt", demo_domain="cls")
    assert "Prompt 1: Use <prompt2> verbatim" in ga_text
    assert "Prompt 2: Second prompt" in ga_text
    assert "Rewrite the input text into simpler text." in ga_text

    ga_sim = render_ga_prompt("A", "B", demo_domain="sim")
    assert "terrible, bad, okay, good, great" in ga_sim

    de_v1 = render_de_prompt("Base", "DonorA", "DonorB", "BestC", template="v1", demo_domain="sim")
    assert "Prompt 1: DonorA" in de_v1
    assert "Prompt 2: DonorB" in de_v1
    assert "Prompt 3: BestC" in de_v1
    assert "Basic Prompt: Base" in de_v1

    de_v2 = render_de_prompt("Base", "DonorA", "DonorB", "UnusedC", template="v2", demo_domain="cls")
    assert "UnusedC" not in de_v2
    assert "Prompt 3: Base" in de_v2

    de_v3 = render_de_prompt("Base", "DonorA", "DonorB", "BestC", template="v3", demo_domain="sim")
    assert "Randomly mutate Prompt 1 and Prompt 2" in de_v3
    assert "Prompt 3: BestC" in de_v3

    assert extract_final_prompt("1. Step\n2. <prompt>Clean evolved prompt.</prompt>") == "Clean evolved prompt."
    assert extract_final_prompt("<prompt>First</prompt>\nFinal: <prompt> Second </prompt>") == "Second"
    assert extract_final_prompt('"Quoted prompt"') == "Quoted prompt"
    assert extract_final_prompt("  Plain prompt  ") == "Plain prompt"


def test_roulette_weights_and_selection_helpers():
    assert _roulette_weights([1.0, 3.0], "maximize") == [1.0, 3.0]
    assert _roulette_weights([0.0, 0.0], "maximize") == [1.0, 1.0]
    assert _roulette_weights([-2.0, 0.0, 2.0], "maximize") == [0.0, 2.0, 4.0]
    assert _roulette_weights([1.0, 4.0, 2.0], "minimize") == [3.0, 0.0, 2.0]
    assert _roulette_weights([2.0, 2.0], "minimize") == [1.0, 1.0]

    ranked = ["p0", "p1", "p2", "p3", "p4", "p5"]
    assert _select_k_init("topk", ranked, 4, random.Random(1)) == ["p0", "p1", "p2", "p3"]
    assert _select_k_init("bottomk", ranked, 4, random.Random(1)) == ["p2", "p3", "p4", "p5"]
    assert _select_k_init("para_topk", ranked, 4, random.Random(1)) == ["p0", "p1"]
    assert _select_k_init("para_bottomk", ranked, 4, random.Random(1)) == ["p4", "p5"]
    assert len(_select_k_init("randomk", ranked, 4, random.Random(7))) == 4
    assert len(_select_k_init("para_randomk", ranked, 4, random.Random(7))) == 2

    # _best_in_population strictly ignores pruned/unretained snapshots in the registry
    reg = {
        "pruned_top": {"score": 99.0, "retained": False},
        "p0": {"score": 10.0, "retained": True},
        "p1": {"score": 25.0, "retained": True},
        "p2": {"score": 5.0, "retained": True},
    }
    assert _best_in_population(["p0", "p1", "p2"], reg, "maximize", "p0") == "p1"
    assert _best_in_population(["p0", "p1", "p2"], reg, "minimize", "p0") == "p2"


@pytest.mark.parametrize("mode", ["wheel", "random", "tour"])
def test_select_ga_parent_pairs_is_deterministic(mode):
    pop = ["p0", "p1", "p2", "p3"]
    ga_reg = {f"p{i}": {"score": float(i), "retained": True} for i in range(4)}
    a = _select_ga_parent_pairs(pop, ga_reg, mode, "maximize", random.Random(42))
    b = _select_ga_parent_pairs(pop, ga_reg, mode, "maximize", random.Random(42))
    assert a == b and len(a) == 4


@pytest.mark.parametrize(
    "bad_obj",
    [
        {"kind": "skill", "paths": ["skills/a/SKILL.md"]},
        {"kind": "instruction", "paths": ["prompts/a.md", "prompts/b.md"]},
        {"kind": "instruction", "paths": ["../escape.md"]},
    ],
)
def test_evolver_operator_rejects_invalid_optimization_object(bad_obj):
    with pytest.raises((ConfigurationError, ValueError)):
        EvoPromptEvolver.normalize_config({"optimization_object": bad_obj}, base_dir=Path("."))


def test_evolver_operator_validation_scope_newlines_and_retry():
    cfg = EvoPromptEvolver.normalize_config(
        {"optimization_object": {"kind": "instruction", "paths": ["prompts/system.md"]}},
        base_dir=Path("."),
    )
    assert cfg["optimization_object"] == {"kind": "instruction", "paths": ["prompts/system.md"]}

    class _FakeWorkspace:
        def __init__(self, access_map, initial=b"Initial prompt\n"):
            self._access = access_map
            self.files = {"prompts/system.md": initial}
            self.writes = 0

        def access(self, path):
            return self._access.get(path, "no_access")

        def read_bytes(self, path):
            return self.files[path]

        def write_bytes(self, path, content):
            self.writes += 1
            self.files[path] = content

    op = EvoPromptEvolver(optimization_object={"kind": "instruction", "paths": ["prompts/system.md"]})
    diag = DiagnosisReport(parent_snapshot_id="root", summary="test", findings=())

    # Rejects missing EditTask payload, path outside optimization_object, readonly path, and unknown operation
    ws_base = _FakeWorkspace({"prompts/system.md": "editable"})
    with pytest.raises(InvalidOperatorOutput, match="target path"):
        op.optimize(ws_base, diag, OperatorContext(call_id="a", config={}))
    with pytest.raises(InvalidOperatorOutput, match="outside configured optimization_object"):
        op.edit(
            ws_base,
            EditTask(focus_paths=("prompts/other.md",), stage_notes={"operation": "seed", "prompt": "New"}),
            OperatorContext(call_id="a", config={}),
        )
    ro_ws = _FakeWorkspace({"prompts/system.md": "readonly"})
    with pytest.raises(InvalidOperatorOutput, match="not editable"):
        op.edit(
            ro_ws,
            EditTask(focus_paths=("prompts/system.md",), stage_notes={"operation": "seed", "prompt": "New"}),
            OperatorContext(call_id="a", config={}),
        )
    with pytest.raises(InvalidOperatorOutput, match="Unknown EvoPrompt operation"):
        op.edit(
            ws_base,
            EditTask(focus_paths=("prompts/system.md",), stage_notes={"operation": "invalid"}),
            OperatorContext(call_id="a-bad-op", config={}),
        )

    # Trailing newline normalization avoids spurious write when seed/evolved text matches root
    same_ws = _FakeWorkspace({"prompts/system.md": "editable"}, initial=b"Initial prompt\n")
    op.edit(
        same_ws,
        EditTask(focus_paths=("prompts/system.md",), stage_notes={"operation": "seed", "prompt": "Initial prompt"}),
        OperatorContext(call_id="a-same", config={}),
    )
    assert same_ws.writes == 0

    # Retries on empty model output then succeeds while preserving trailing newline convention
    replies = iter(["   ", "1. ...\n2. <prompt>Recovered evolved prompt</prompt>"])

    class _RetryModel:
        @staticmethod
        async def invoke(*, messages):
            return SimpleNamespace(content=next(replies), finish_reason="stop")

    recorded = {}
    ws = _FakeWorkspace({"prompts/system.md": "editable"}, initial=b"Initial prompt\n")
    retry_ctx = OperatorContext(
        call_id="attempt-1",
        config={"demo_domain": "cls", "max_generation_retries": 2},
        llm=_RetryModel(),
        record=lambda name, val: recorded.setdefault(name, val),
    )
    op.edit(
        ws,
        EditTask(
            focus_paths=("prompts/system.md",),
            stage_notes={"operation": "ga", "prompt1": "Prompt A", "prompt2": "Prompt B"},
        ),
        retry_ctx,
    )
    assert ws.files["prompts/system.md"] == b"Recovered evolved prompt\n"
    assert "evoprompt-ga-response-retry-1" in recorded

    # Generic EditTask without operation edits target prompt using instruction via ctx.llm
    class _GenericModel:
        @staticmethod
        async def invoke(*, messages):
            assert "Make it concise" in messages[0]["content"]
            return SimpleNamespace(content="<prompt>Concise prompt</prompt>", finish_reason="stop")

    gen_ws = _FakeWorkspace({"prompts/system.md": "editable"}, initial=b"Long initial prompt\n")
    op.edit(
        gen_ws,
        EditTask(focus_paths=("prompts/system.md",), instruction="Make it concise"),
        OperatorContext(
            call_id="attempt-generic",
            config={},
            llm=_GenericModel(),
            record=lambda name, val: recorded.setdefault(name, val),
        ),
    )
    assert gen_ws.files["prompts/system.md"] == b"Concise prompt\n"

    # Exhausted retries leave workspace unchanged (no_change)
    class _EmptyModel:
        @staticmethod
        async def invoke(*, messages):
            return SimpleNamespace(content="   ", finish_reason="stop")

    empty_ws = _FakeWorkspace({"prompts/system.md": "editable"}, initial=b"Initial prompt")
    empty_ctx = OperatorContext(
        call_id="attempt-2",
        config={"max_generation_retries": 1},
        llm=_EmptyModel(),
        record=lambda name, val: recorded.setdefault(name, val),
    )
    op.edit(
        empty_ws,
        EditTask(
            focus_paths=("prompts/system.md",),
            stage_notes={"operation": "paraphrase", "prompt": "Initial prompt"},
        ),
        empty_ctx,
    )
    assert empty_ws.writes == 0
    assert "evoprompt-paraphrase-parse-failed" in recorded


def test_builtin_method_recipe_policy_budget_and_example_config(tmp_path):
    assert METHOD_FLOWS["evoprompt"] == "evoprompt"
    assert "max_generations" in NORMAL_ENDINGS["evoprompt"]
    assert completed(
        {"selected_version": "snap-1", "reason": "max_generations"},
        recipe={"orchestrator": {"use": "evoprompt"}},
    )

    overlay = method_recipe("evoprompt")
    assert overlay["orchestrator"]["use"] == "evoprompt"
    assert overlay["orchestrator"]["operators"]["optimize"]["use"] == "evoprompt_evolver"
    assert overlay["loop"]["max_attempts"] == 109

    declarations = {
        "prompt": ["prompts/system.md", "prompts/extra.md"],
        "skill": ["skills/**"],
        "code": ["runtime/agent.py"],
    }
    valid = normalize_scope(
        {
            "editable": ["prompt"],
            "readonly": [],
            "modules": {"instruction": ["prompts/system.md"]},
        },
        strategy="evoprompt",
        declarations=declarations,
    )
    assert valid["strategy"] == "evoprompt"

    example_path = tmp_path / "liteagent-searchqa-evoprompt.yaml"
    example_path.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-evoprompt",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": "evoprompt"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
                "loop": {"max_attempts": 29, "run_seed": 42},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert example_path.is_file()
    raw = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    assert raw["orchestrator"]["preset"] == "evoprompt"
    assert raw["loop"]["max_attempts"] == 29
    exp = load_experiment(example_path)
    cfg = exp.get("config", exp)
    assert cfg["orchestrator"]["use"] == "evoprompt"
    compiled_scope, _ = compile_policy(
        cfg,
        no_access=[],
        declarations={"prompt": ["prompts/system.md"], "skill": ["skills/**"]},
        instruction_file="prompts/system.md",
        method_operators=overlay["orchestrator"]["operators"],
    )
    assert compiled_scope["editable"] == ["prompts/system.md"]


@pytest.mark.parametrize(
    ("invalid_scope", "pattern"),
    [
        (
            {
                "editable": ["skill"],
                "readonly": [],
                "modules": {"skill": ["skills/a/SKILL.md"]},
            },
            "scope_limit",
        ),
        (
            {
                "editable": ["code"],
                "readonly": [],
                "modules": {"code": ["runtime/agent.py"]},
            },
            "scope_limit",
        ),
        (
            {
                "editable": ["prompt"],
                "readonly": ["skill"],
                "modules": {"instruction": ["prompts/system.md"]},
            },
            "scope_limit",
        ),
    ],
)
def test_builtin_evoprompt_scope_rejects_non_prompt_and_readonly(invalid_scope, pattern):
    declarations = {
        "prompt": ["prompts/system.md", "prompts/extra.md"],
        "skill": ["skills/**"],
        "code": ["runtime/agent.py"],
    }
    with pytest.raises(ValueError, match=pattern):
        normalize_scope(invalid_scope, strategy="evoprompt", declarations=declarations)
