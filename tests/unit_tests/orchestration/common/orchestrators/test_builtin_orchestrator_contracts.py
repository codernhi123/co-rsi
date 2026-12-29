# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Parameterized entry, recipe layering, checkpoint, and boundary contracts across BUILTINS."""

from pathlib import Path

import pytest
import yaml

from corsi.contracts.evaluation import Recovery
from corsi.contracts.models import Stage
from corsi.kernel.checkpoint.binding import _MODULES, checkpoint_for
from corsi.kernel.checkpoint.contracts import UnsupportedStateVersion
from corsi.kernel.runtime import Kernel
from corsi.orchestration import assembly
from corsi.orchestration.orchestrator import BUILTINS
from tests.support.operator_pipeline import make_kernel
from tests.unit_tests.substrate.solver_snapshot import solver_snapshot

_ROOT = Path(__file__).resolve().parents[5]
_ALGORITHM_BUILTINS = sorted(
    name for name, modpath in BUILTINS.items() if modpath.startswith("corsi.algorithm.")
)
_VALID_STAGES = frozenset(stage.value for stage in Stage)


def _default_orchestrator_config(name: str) -> dict:
    modpath = BUILTINS[name]
    if not modpath.startswith("corsi.algorithm."):
        return {}
    algo_dir = modpath.split(".")[2]
    recipe_path = _ROOT / "corsi" / "algorithm" / algo_dir / "recipe.yaml"
    doc = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
    return (doc.get("orchestrator") or {}).get("config") or {}


def _iter_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _iter_strings(item)
    elif isinstance(value, dict):
        for val in value.values():
            yield from _iter_strings(val)


@pytest.mark.parametrize("name", sorted(BUILTINS))
def test_builtin_orchestrator_entry_and_assembly_contract(name: str) -> None:
    entry = assembly.load(name)
    assert isinstance(entry, assembly.OrchestratorEntry)
    assert callable(getattr(entry.orchestrator_cls, "run", None))
    assert callable(getattr(entry, "normalize_config", None))

    normalized = assembly.reconcile_orchestrator_config(name, entry, _default_orchestrator_config(name))
    assert isinstance(normalized, dict)
    binding = assembly.assemble(name, normalized)
    assert callable(binding.run)

    configurable, fixed = assembly.operator_slots(name)
    assert set(configurable) <= _VALID_STAGES
    assert set(fixed) <= _VALID_STAGES
    assert not (set(configurable) & set(fixed))

    splits = assembly.required_training_splits(name)
    assert splits and set(splits) <= {"train", "val", "test"}


@pytest.mark.parametrize("name", _ALGORITHM_BUILTINS)
def test_builtin_algorithm_recipe_layering_and_scope_limit(name: str) -> None:
    algo_dir = BUILTINS[name].split(".")[2]
    recipe_path = _ROOT / "corsi" / "algorithm" / algo_dir / "recipe.yaml"
    assert recipe_path.is_file(), f"Missing recipe.yaml for {name}"
    doc = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    assert "scope_limit" in doc
    assert doc["orchestrator"]["use"] == name
    for text in _iter_strings(doc):
        assert not text.startswith(("examples.", "examples/", "tests.", "tests/")), (
            f"{recipe_path} references upper-layer path {text!r}"
        )


@pytest.mark.parametrize("method", sorted(_MODULES))
def test_registered_checkpoint_contract(method: str) -> None:
    checkpoint = checkpoint_for(method)
    missing = [attr for attr in ("dump", "load", "plan_import") if not callable(getattr(checkpoint, attr, None))]
    assert not missing, f"{method} checkpoint missing callable(s): {missing}"
    import inspect

    params = inspect.signature(checkpoint.dump).parameters
    assert params["index"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["baseline"].kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(UnsupportedStateVersion):
        checkpoint.load({}, 999)


def _kernel_for_orchestrator(tmp_path: Path, orchestrator: str, *, max_attempts: int, token_limit: int | None):
    base_kernel, root = make_kernel(tmp_path, max_attempts=max_attempts, token_limit=token_limit)
    if orchestrator == "default":
        return base_kernel, root
    _, _, scope = solver_snapshot(tmp_path)
    kernel = Kernel(
        base_kernel.archive,
        base_kernel.snapshots,
        base_kernel.operators,
        base_kernel.target,
        base_kernel.benchmark,
        base_kernel.tasks,
        scope=scope,
        implementation_id="offline-v1",
        primary_metric="score",
        run_seed=42,
        model=base_kernel.model,
        meter=base_kernel.meter,
        evaluation_options=dict(recovery=Recovery(0)),
        stage_timeout=120,
        max_attempts=max_attempts,
        orchestrator=dict(use=orchestrator, config={}),
    )
    return kernel, root


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize(
    ("orchestrator", "max_attempts", "token_limit"),
    [
        ("default", 0, None),
        ("default", 1, None),
        ("default", 1, 0),
        ("multi_candidate", 0, None),
        ("multi_candidate", 1, 0),
    ],
)
def test_core_orchestrators_handle_zero_attempt_and_budget_exhausted_gracefully(
    tmp_path: Path,
    orchestrator: str,
    max_attempts: int,
    token_limit: int | None,
) -> None:
    kernel, root = _kernel_for_orchestrator(
        tmp_path,
        orchestrator,
        max_attempts=max_attempts,
        token_limit=token_limit,
    )
    result = kernel.run(root)
    assert isinstance(result, dict)
    assert root.snapshot_id in result["versions"]
    if token_limit == 0:
        assert result["reason"] == "budget_exhausted"
