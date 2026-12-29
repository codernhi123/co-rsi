# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for external orchestrator assembly, Recipe, Kernel runtime, and checkpoint wiring."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

from corsi.contracts.recipe import OrchestratorRef, orchestrator_key, orchestrator_ref
from corsi.kernel.assembly import _behavior, create_run, recipe_identity_path, resume_run
from corsi.kernel.checkpoint import branch as checkpoint_branch
from corsi.kernel.checkpoint.algorithm import JsonCheckpoint
from corsi.kernel.checkpoint.binding import checkpoint_for
from corsi.kernel.recipe import ComponentCheck, RecipeError, normalize_recipe
from corsi.kernel.runtime import Kernel
from corsi.orchestration.assembly import (
    OrchestratorEntry,
    configurable_bindings,
    load,
    operator_slots,
    reconcile_orchestrator_config,
    validate_orchestrator_binding,
)
from corsi.orchestration.configuration import prepare as prepare_orchestration
from corsi.orchestration.orchestrator import composite
from corsi.orchestration.scope_limit import load_scope_limit
from corsi.substrate.configuration import ConfigurationError
from corsi.substrate.process.pythonpath import WorkspaceImportScope
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.scope_guard import ScopeSpec
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe import make_config

pytestmark = pytest.mark.unit


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_base_recipe(tmp_path: Path, monkeypatch=None) -> dict:
    if monkeypatch is not None:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    cfg = make_config(tmp_path)
    cfg["orchestrator"]["operators"] = {
        k: v for k, v in cfg["orchestrator"]["operators"].items()
    }
    return cfg


def _external_ops(cfg: dict) -> dict:
    return copy.deepcopy(cfg["orchestrator"]["operators"])


def test_validate_orchestrator_binding_mutual_exclusion_and_defaults():
    with pytest.raises(ConfigurationError) as exc:
        validate_orchestrator_binding({"use": "default", "module": "my_orch", "operators": {}})
    assert exc.value.path == "orchestrator.use"
    assert "not both" in exc.value.reason

    with pytest.raises(ConfigurationError) as exc2:
        validate_orchestrator_binding({"use": "default", "name": "Custom", "operators": {}})
    assert exc2.value.path == "orchestrator.use"

    bound = validate_orchestrator_binding({"module": "pkg.my_orch", "operators": {}})
    assert bound["module"] == "pkg.my_orch"
    assert bound["name"] == "Orchestrator"
    assert bound["config"] == {}

    with pytest.raises(ConfigurationError):
        validate_orchestrator_binding({"module": "invalid-name", "operators": {}})

    with pytest.raises(ConfigurationError):
        validate_orchestrator_binding({"module": "pkg.ok", "name": "bad name", "operators": {}})

    frozen = validate_orchestrator_binding(
        {"module": "pkg.my_orch", "name": "Runner", "normal_endings": ("converged",), "operators": {}},
        frozen=True,
    )
    assert frozen["normal_endings"] == ["converged"]

    with pytest.raises(ConfigurationError):
        validate_orchestrator_binding(
            {"module": "pkg.my_orch", "normal_endings": "converged", "operators": {}},
            frozen=True,
        )


def test_missing_pythonpath_gives_actionable_hint(tmp_path: Path):
    _write(
        tmp_path / "ext_hint_orch.py",
        "class Orchestrator:\n    def run(self, ctx):\n        return ctx.runtime.finish('done', [ctx.root])\n",
    )
    cfg = _make_base_recipe(tmp_path)
    cfg["orchestrator"] = {
        "module": "ext_hint_orch",
        "operators": _external_ops(cfg),
    }
    with pytest.raises(RecipeError) as exc:
        normalize_recipe(cfg, base_dir=tmp_path, components=False)
    err_text = "; ".join(f"{e['path']}: {e['reason']}" for e in exc.value.errors)
    assert "orchestrator.module" in err_text
    assert 'pythonpath: ["."]' in err_text


def test_missing_pythonpath_hint_for_operator_benchmark_and_target_adapter(tmp_path: Path, monkeypatch):
    _write(tmp_path / "ext_hint_op.py", "class CustomSelect:\n    def select(self, a, b, ctx): return None\n")
    _write(
        tmp_path / "ext_hint_bench.py",
        "class CustomBench:\n"
        "    @classmethod\n    def prepare(cls, cfg, rt): return {}\n"
        "    @classmethod\n    def create(cls, p, rt): return cls()\n"
        "    def grade(self, a, b, timeout=1): return {}\n",
    )
    _write(
        tmp_path / "ext_hint_target.py",
        "class CustomTarget:\n"
        "    @classmethod\n    def from_runtime(cls, cfg, rt): return cls()\n"
        "    def run(self, a, b, timeout=1): return {}\n",
    )

    base_cfg = _make_base_recipe(tmp_path, monkeypatch)

    # 1. External operator without pythonpath
    cfg_op = copy.deepcopy(base_cfg)
    cfg_op["orchestrator"]["operators"]["select"] = {"module": "ext_hint_op", "name": "CustomSelect"}
    with pytest.raises(RecipeError) as exc_op:
        normalize_recipe(cfg_op, base_dir=tmp_path, components=True)
    op_text = "; ".join(f"{e['path']}: {e['reason']}" for e in exc_op.value.errors)
    assert "orchestrator.operators.select" in op_text
    assert "pythonpath" in op_text

    # 2. External benchmark without pythonpath
    cfg_bench = copy.deepcopy(base_cfg)
    cfg_bench["evaluation"]["benchmark"] = {"module": "ext_hint_bench", "name": "CustomBench"}
    with pytest.raises(RecipeError) as exc_bench:
        normalize_recipe(cfg_bench, base_dir=tmp_path, components=True)
    bench_text = "; ".join(f"{e['path']}: {e['reason']}" for e in exc_bench.value.errors)
    assert "evaluation.benchmark" in bench_text
    assert "pythonpath" in bench_text

    # 3. External target.adapter without pythonpath
    cfg_tgt = copy.deepcopy(base_cfg)
    cfg_tgt["target"]["adapter"] = {"module": "ext_hint_target", "name": "CustomTarget"}
    with pytest.raises(RecipeError) as exc_tgt:
        normalize_recipe(cfg_tgt, base_dir=tmp_path, components=True)
    tgt_text = "; ".join(f"{e['path']}: {e['reason']}" for e in exc_tgt.value.errors)
    assert "target.adapter" in tgt_text
    assert "pythonpath" in tgt_text


def test_empty_pythonpath_list_omitted_from_normalized_config(tmp_path: Path, monkeypatch):
    cfg = _make_base_recipe(tmp_path, monkeypatch)
    cfg["pythonpath"] = []
    resolved = normalize_recipe(cfg, base_dir=tmp_path, components=True)
    assert "pythonpath" not in resolved.config


def test_external_orchestrator_adapter_config_endings_scope_limit_and_checkpoint(tmp_path: Path):
    _write(
        tmp_path / "ext_full_orch.py",
        """
from corsi.kernel.checkpoint.algorithm import JsonCheckpoint

class CustomCheckpoint(JsonCheckpoint):
    pass

class LocalGate:
    def decide(self, candidate, parent, ctx):
        return None

class Orchestrator:
    configurable_operators = ("select", "diagnose")
    fixed_operators = {
        "gate": {"module": "ext_full_orch", "name": "LocalGate", "config": {}},
    }
    operator_kinds = {"diagnose": "diagnose"}
    required_training_splits = frozenset({"train"})
    normal_endings = ("converged", "plateau")
    scope_limit = {"editable": "any", "readonly": []}
    checkpoint = CustomCheckpoint("ext_full_orch:Orchestrator")

    @staticmethod
    def normalize_config(raw_config, *, base_dir=None):
        cfg = dict(raw_config or {})
        cfg["resolved_base"] = str(base_dir) if base_dir is not None else ""
        return cfg

    def run(self, ctx):
        return ctx.runtime.finish("converged", [ctx.root])
""",
    )
    with WorkspaceImportScope([tmp_path]):
        ref = {"module": "ext_full_orch", "name": "Orchestrator"}
        entry = load(ref, base_dir=tmp_path)
        assert isinstance(entry, OrchestratorEntry)
        assert entry.normal_endings == ("converged", "plateau")
        assert entry.required_training_splits == frozenset({"train"})
        assert entry.orchestrator_cls.__name__ == "Orchestrator"
        assert entry.module_name == "ext_full_orch"
        assert entry.retires_orchestrator_seed is False
        assert entry.allow_extended_readonly_roles is False

        class _FlaggedOrchestrator:
            RETIRES_ORCHESTRATOR_SEED = True
            ALLOW_EXTENDED_READONLY_ROLES = True

        flagged_entry = OrchestratorEntry.from_class(_FlaggedOrchestrator)
        assert flagged_entry.orchestrator_cls is _FlaggedOrchestrator
        assert flagged_entry.retires_orchestrator_seed is True
        assert flagged_entry.allow_extended_readonly_roles is True

        builtin_entry = load("default")
        assert isinstance(builtin_entry, OrchestratorEntry)
        assert builtin_entry.module_name == "corsi.orchestration.orchestrator.default"

        norm = reconcile_orchestrator_config(ref, entry, {"alpha": 1}, base_dir=tmp_path)
        assert norm == {"alpha": 1, "resolved_base": str(tmp_path)}

        req, fixed = operator_slots(ref)
        assert req == ("select", "diagnose")
        assert fixed["gate"]["module"] == "ext_full_orch"

        # Passing a fixed slot raises ConfigurationError
        with pytest.raises(ConfigurationError):
            configurable_bindings(ref, {"select": {}, "diagnose": {}, "gate": {}})

        limit = load_scope_limit(ref)
        assert limit == {"editable": "any", "readonly": []}

        ckpt = checkpoint_for(ref)
        assert ckpt is entry.checkpoint

        prepared = prepare_orchestration(
            flow={"module": "ext_full_orch", "name": "Orchestrator", "config": norm},
            operators={},
            tasks=(),
            model=None,
            evaluation_options={},
            implementation=lambda spec, method: spec,
        )
        assert isinstance(prepared.binding.algorithm, entry.orchestrator_cls)
        assert prepared.identity == {}

        # Execution override is forbidden for external orchestrators
        cfg = _make_base_recipe(tmp_path)
        base_ops = _external_ops(cfg)
        cfg["pythonpath"] = ["."]
        cfg["orchestrator"] = {
            "module": "ext_full_orch",
            "config": {"alpha": 2},
            "operators": {"select": base_ops["select"], "diagnose": base_ops["diagnose"]},
        }
        resolved = normalize_recipe(cfg, base_dir=tmp_path, components=False)
        assert resolved.config["pythonpath"] == [str(tmp_path.resolve())]
        assert resolved.config["orchestrator"]["module"] == "ext_full_orch"
        assert resolved.config["orchestrator"]["name"] == "Orchestrator"
        assert resolved.config["orchestrator"]["normal_endings"] == ["converged", "plateau"]
        assert resolved.config["orchestrator"]["operators"]["gate"]["module"] == "ext_full_orch"

        cfg_exec = copy.deepcopy(cfg)
        cfg_exec["execution"] = {"parallelism": 1}
        with pytest.raises(RecipeError) as exc:
            normalize_recipe(cfg_exec, base_dir=tmp_path, components=False)
        assert any(e["path"] == "execution" for e in exc.value.errors)

    # After exiting WorkspaceImportScope, checkpoint_for fails fast by default and degrades only with allow_fallback=True.
    with pytest.raises(ConfigurationError, match="Cannot import orchestrator module"):
        checkpoint_for({"module": "ext_full_orch", "name": "Orchestrator"})
    fallback_ckpt = checkpoint_for({"module": "ext_full_orch", "name": "Orchestrator"}, allow_fallback=True)
    assert isinstance(fallback_ckpt, JsonCheckpoint)
    assert fallback_ckpt.method == "ext_full_orch:Orchestrator"


def test_checkpoint_for_propagates_syntax_error_and_branch_uses_external_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _write(tmp_path / "broken_ckpt_orch.py", "class Orchestrator(\n")
    with WorkspaceImportScope([tmp_path]):
        with pytest.raises(SyntaxError):
            checkpoint_for({"module": "broken_ckpt_orch", "name": "Orchestrator"})

    _write(
        tmp_path / "ext_branch_ckpt.py",
        """
from corsi.kernel.checkpoint.algorithm import JsonCheckpoint
from corsi.kernel.checkpoint.contracts import ImportPlan

CALLS = []

class TrackingCheckpoint(JsonCheckpoint):
    def load(self, raw_state, version):
        CALLS.append(("load", version))
        return {"versions": list(raw_state.get("versions", [])), "marker": raw_state.get("marker")}

    def plan_import(self, state, context):
        CALLS.append(("plan_import", state.get("marker")))
        return ImportPlan(reevaluate=())

    def witness_id(self, completed_round):
        CALLS.append(("witness_id", completed_round))
        return None

class Orchestrator:
    checkpoint = TrackingCheckpoint("ext_branch_ckpt:Orchestrator")
    normal_endings = ("done",)

    def run(self, ctx):
        return ctx.runtime.finish("done", [])
""",
    )
    cfg = _make_base_recipe(tmp_path, monkeypatch)
    cfg["pythonpath"] = ["."]
    cfg["orchestrator"] = {
        "module": "ext_branch_ckpt",
        "operators": _external_ops(cfg),
    }
    resolved = normalize_recipe(cfg, base_dir=tmp_path, components=True)
    run_dir = tmp_path / "branch_src"
    with create_run(resolved, run_dir=run_dir) as prepared:
        prepared.run()
        root_id = prepared.root_id

    with WorkspaceImportScope([tmp_path]):
        mod = __import__("ext_branch_ckpt")
        mod.CALLS.clear()
        fake_state = {
            "schema_version": 2,
            "method": "ext_branch_ckpt:Orchestrator",
            "completed_round": 1,
            "next_round": 2,
            "state_version": 1,
            "state": {"versions": [root_id], "marker": "branch-ok"},
            "metric_calls": 0,
            "planning_run_id": "plan-1",
            "changes": [],
            "snapshots": [],
            "requested_snapshots": [],
            "evaluations": [],
            "candidate_nodes": [],
        }
        monkeypatch.setattr(
            checkpoint_branch,
            "select",
            lambda source, method, **sel: ({"snapshot_id": root_id, "round": 1}, fake_state),
        )
        monkeypatch.setattr(checkpoint_branch, "normalize", lambda _dir, st: st)
        monkeypatch.setattr(checkpoint_branch, "accepts", lambda *a, **kw: True)
        summary = checkpoint_branch.preview(
            run_dir,
            selection={"candidate": root_id},
            output=tmp_path / "branch_dst",
            base_dir=tmp_path,
        )
        assert summary["start_round"] == 2
        assert ("load", 1) in mod.CALLS
        assert ("witness_id", 1) in mod.CALLS
        assert ("plan_import", "branch-ok") in mod.CALLS


def test_external_orchestrator_normalize_config_without_base_dir_and_default_normalize(tmp_path: Path):
    _write(
        tmp_path / "ext_simple_orchs.py",
        """
class NoNormOrch:
    def run(self, ctx):
        return ctx.runtime.finish("done", [ctx.root])

class OneArgNormOrch:
    @staticmethod
    def normalize_config(raw_config):
        return {"steps": int((raw_config or {}).get("steps", 3))}

    def run(self, ctx):
        return ctx.runtime.finish("done", [ctx.root])
""",
    )
    with WorkspaceImportScope([tmp_path]):
        e1 = load({"module": "ext_simple_orchs", "name": "NoNormOrch"})
        assert reconcile_orchestrator_config("ext_simple_orchs:NoNormOrch", e1, {}, base_dir=tmp_path) == {}
        with pytest.raises(ConfigurationError):
            reconcile_orchestrator_config("ext_simple_orchs:NoNormOrch", e1, {"unexpected": 1}, base_dir=tmp_path)

        e2 = load({"module": "ext_simple_orchs", "name": "OneArgNormOrch"})
        assert reconcile_orchestrator_config(
            "ext_simple_orchs:OneArgNormOrch",
            e2,
            {"steps": 5},
            base_dir=tmp_path,
        ) == {"steps": 5}


def test_component_check_orchestrator_validation_and_ast_warnings(tmp_path: Path):
    _write(
        tmp_path / "ext_check_cases.py",
        """
import corsi.kernel.runtime
from corsi.substrate import configuration
from corsi import kernel

class LocalGate:
    def decide(self, candidate, parent, ctx):
        return None

class GoodOrch:
    configurable_operators = ("select",)
    fixed_operators = {"gate": {"module": "ext_check_cases", "name": "LocalGate"}}
    normal_endings = ("done",)

    def run(self, ctx):
        return None

class BadSigOrch:
    def run(self):
        return None

class ExtraArgOrch:
    def run(self, ctx, required_extra):
        return None

class BadInitOrch:
    def __init__(self, required):
        self.required = required

    def run(self, ctx):
        return None

class ConflictSlotOrch:
    configurable_operators = ("select", "gate")
    fixed_operators = {"gate": {"use": "default_gate"}}

    def run(self, ctx):
        return None

class BadEndingsOrch:
    normal_endings = ("", "ok")

    def run(self, ctx):
        return None

class BadFixedNotDictOrch:
    fixed_operators = {"gate": "not-a-mapping"}

    def run(self, ctx):
        return None

class BadFixedEmptyOrch:
    fixed_operators = {"gate": {}}

    def run(self, ctx):
        return None

class BadFixedConflictOrch:
    fixed_operators = {"gate": {"use": "simple_hillclimb_gate", "module": "ext_check_cases"}}

    def run(self, ctx):
        return None

class BadFixedInvalidModuleOrch:
    fixed_operators = {"gate": {"module": "bad-module", "name": "LocalGate"}}

    def run(self, ctx):
        return None
""",
    )
    with WorkspaceImportScope([tmp_path]):
        good = ComponentCheck.check({"module": "ext_check_cases", "name": "GoodOrch"}, "orchestrator", str(tmp_path))
        assert "error" not in good
        assert good["warnings"]
        assert all(w["level"] == "warn" and w["path"] == "orchestrator.module" for w in good["warnings"])
        reasons = " ".join(w["reason"] for w in good["warnings"])
        assert "corsi.kernel.runtime" in reasons
        assert "corsi.substrate" in reasons
        assert "corsi.kernel" in reasons

        for cls_name in (  # test-lint: allow-loop (validate error classes from shared generated fixture module)
            "BadSigOrch",
            "ExtraArgOrch",
            "BadInitOrch",
            "ConflictSlotOrch",
            "BadEndingsOrch",
            "BadFixedNotDictOrch",
            "BadFixedEmptyOrch",
            "BadFixedConflictOrch",
            "BadFixedInvalidModuleOrch",
        ):
            res = ComponentCheck.check({"module": "ext_check_cases", "name": cls_name}, "orchestrator", str(tmp_path))
            assert "error" in res, f"Expected error for {cls_name}"

    # Verify end-to-end components=True subprocess check carries AST warnings without touching implementations
    cfg = _make_base_recipe(tmp_path)
    base_ops = _external_ops(cfg)
    cfg["pythonpath"] = ["."]
    cfg["orchestrator"] = {
        "module": "ext_check_cases",
        "name": "GoodOrch",
        "operators": {"select": base_ops["select"]},
    }
    resolved = normalize_recipe(cfg, base_dir=tmp_path, components=True)
    assert "orchestrator" not in resolved.implementations
    assert any(w["path"] == "orchestrator.module" and "corsi.kernel" in w["reason"] for w in resolved.warnings)


def test_composite_accepts_and_executes_external_sub_orchestrator(tmp_path: Path, monkeypatch):
    _write(
        tmp_path / "ext_sub_orch.py",
        """
EXECUTED = []

class Orchestrator:
    @staticmethod
    def normalize_config(raw_config):
        return dict(raw_config or {})

    def run(self, ctx):
        EXECUTED.append(dict(ctx.config))
        return {"versions": [ctx.root], "selected_version": ctx.root}
""",
    )
    with WorkspaceImportScope([tmp_path]):
        cfg = composite.normalize_config(
            {
                "mode": "sequence",
                "outer_rounds": 1,
                "stages": [
                    {
                        "id": "custom_stage",
                        "phase": "harness",
                        "sub_orchestrator": {"module": "ext_sub_orch"},
                        "sub_config": {"marker": "ran-ext-sub"},
                        "loop": {"max_attempts": 1},
                        "operators": {
                            "select": {"module": "tests.support.recipe_components", "name": "Select"},
                        },
                    }
                ],
            }
        )
        assert cfg["stages"][0]["sub_orchestrator"] == {"module": "ext_sub_orch", "name": "Orchestrator"}
        extra_ops, extra_kinds = composite.extract_stage_operators(cfg)
        assert "stage.custom_stage.select" in extra_ops
        assert extra_kinds["stage.custom_stage.select"] == "select"
        synced = composite.sync_resolved_stage_operators(
            cfg,
            {
                "stage.custom_stage.select": {
                    "module": "tests.support.recipe_components",
                    "name": "Select",
                    "config": {"x": 1},
                }
            },
        )
        assert synced["stages"][0]["operators"]["select"]["config"] == {"x": 1}

        with pytest.raises(ConfigurationError):
            composite.normalize_config(
                {
                    "stages": [
                        {
                            "id": "bad",
                            "sub_orchestrator": {"use": "default", "module": "ext_sub_orch"},
                        }
                    ]
                }
            )

    # Execute composite.Orchestrator end-to-end with the external sub_orchestrator stage.
    run_cfg = _make_base_recipe(tmp_path, monkeypatch)
    run_cfg["pythonpath"] = ["."]
    run_cfg["scope"] = {"editable": ["solver.py"], "readonly": [], "no_access": []}
    run_cfg["loop"]["max_attempts"] = 1
    run_cfg["orchestrator"]["use"] = "composite"
    run_cfg["orchestrator"]["config"] = {
        "mode": "sequence",
        "outer_rounds": 1,
        "stages": [
            {
                "id": "custom_stage",
                "phase": "harness",
                "sub_orchestrator": {"module": "ext_sub_orch"},
                "sub_config": {"marker": "ran-ext-sub"},
                "loop": {"max_attempts": 1},
                "scope": {"editable": ["solver.py"]},
                "operators": {},
            }
        ],
    }
    recipe = normalize_recipe(run_cfg, base_dir=tmp_path, components=True)
    run_dir = tmp_path / "run_comp_ext_sub"
    with create_run(recipe, run_dir=run_dir) as prepared:
        outcome = prepared.run()
        assert outcome["status"] == "stopped"
        assert "ext_sub_orch" in sys.modules
        assert sys.modules["ext_sub_orch"].EXECUTED == [{"marker": "ran-ext-sub"}]


def test_builtin_recipe_identity_is_byte_compatible_and_no_extra_keys(tmp_path: Path, monkeypatch):
    cfg = _make_base_recipe(tmp_path, monkeypatch)
    resolved = normalize_recipe(cfg, base_dir=tmp_path, components=True)
    assert "pythonpath" not in resolved.config
    assert "normal_endings" not in resolved.config["orchestrator"]
    assert resolved.config["orchestrator"]["use"] == "default"
    assert "module" not in resolved.config["orchestrator"]

    run_dir = tmp_path / "builtin_run"
    with create_run(resolved, run_dir=run_dir) as prepared:
        assert prepared.orchestrator_use == "default"
        assert "normal_endings" not in prepared.orchestrator_config
    identity = json.loads((run_dir / recipe_identity_path()).read_text(encoding="utf-8"))
    assert "pythonpath" not in identity["config"]
    assert "normal_endings" not in identity["config"]["orchestrator"]


def test_behavior_strips_pythonpath_and_pythonpath_override_resumes_after_move(tmp_path: Path, monkeypatch):
    ws_orig = tmp_path / "ws_orig"
    ws_moved = tmp_path / "ws_moved"
    _write(
        ws_orig / "ext_move_orch.py",
        """
class Orchestrator:
    normal_endings = ("finished_custom",)

    def run(self, ctx):
        return ctx.runtime.finish("finished_custom", [])
""",
    )
    cfg = _make_base_recipe(tmp_path, monkeypatch)
    cfg["pythonpath"] = [str(ws_orig)]
    cfg["orchestrator"] = {
        "module": "ext_move_orch",
        "operators": _external_ops(cfg),
    }

    assert "pythonpath" not in _behavior(cfg)
    resolved = normalize_recipe(cfg, base_dir=tmp_path, components=True)
    run_dir = tmp_path / "ext_run"
    with create_run(resolved, run_dir=run_dir) as prepared:
        assert prepared.orchestrator_use == "ext_move_orch:Orchestrator"
        assert prepared.orchestrator_config["normal_endings"] == ["finished_custom"]
        assert str(ws_orig.resolve()) in sys.path

    # Verify WorkspaceImportScope was cleaned up after run context exit
    assert str(ws_orig.resolve()) not in sys.path

    # Verify runtime/ contains only expected identity/journal artifacts (no stray sidecar files)
    runtime_entries = {p.name for p in (run_dir / "runtime").iterdir()}
    assert Path(recipe_identity_path()).name in runtime_entries
    assert not any("pythonpath" in name for name in runtime_entries)

    # Move workspace directory to simulate cross-directory/cross-machine resume
    ws_orig.rename(ws_moved)

    with pytest.raises(RecipeError):
        with resume_run(run_dir):
            pass

    with resume_run(run_dir, pythonpath_override=[str(ws_moved)]) as resumed:
        assert resumed.orchestrator_use == "ext_move_orch:Orchestrator"
        assert str(ws_moved.resolve()) in sys.path
        result = resumed.run()
        assert result["reason"] == "finished_custom"

    assert str(ws_moved.resolve()) not in sys.path
    # Persisted identity on disk keeps original pythonpath untouched
    persisted = json.loads((run_dir / recipe_identity_path()).read_text(encoding="utf-8"))
    assert persisted["config"]["pythonpath"] == [str(ws_orig.resolve())]


def test_kernel_validates_external_fixed_operators_and_operator_kinds(tmp_path: Path):
    _write(
        tmp_path / "ext_kinds_orch.py",
        """
class CustomGate:
    def decide(self, candidate_val, parent_val, ctx):
        return None

class WrongGate:
    def decide(self, candidate_val, parent_val, ctx):
        return None

class CustomFilter:
    def check(self, parent, candidate, diff, rollout, ctx):
        return None

class Orchestrator:
    configurable_operators = ("select", "my_filter")
    fixed_operators = {
        "gate": {"module": "ext_kinds_orch", "name": "CustomGate"},
    }
    operator_kinds = {"my_filter": "filter"}

    def run(self, ctx):
        return ctx.runtime.finish("done", [ctx.root])
""",
    )
    with WorkspaceImportScope([tmp_path]):
        from corsi.kernel.runtime import _validate_operator_specs

        spec = _validate_operator_specs(
            {"my_filter": {"module": "ext_kinds_orch", "name": "CustomFilter", "config": {}}},
            operator_kinds={"my_filter": "filter"},
        )
        assert spec["my_filter"]["name"] == "CustomFilter"

        ref = orchestrator_ref({"module": "ext_kinds_orch", "name": "Orchestrator"})
        assert isinstance(ref, OrchestratorRef)
        assert orchestrator_key(ref) == "ext_kinds_orch:Orchestrator"
        assert load_scope_limit(ref) is None

        # Kernel.__init__ must reject mismatched external fixed_operators binding.
        run_dir = tmp_path / "kernel_fixed_check"
        rules = FileRules(lambda _: True, "test")
        store = SnapshotStore(run_dir, rules, create=True)
        archive = Archive(run_dir, "run-fixed-check", snapshots={"run-fixed-check": store})
        mismatched_ops = {
            "select": {"module": "tests.support.recipe_components", "name": "Select", "config": {}},
            "my_filter": {"module": "ext_kinds_orch", "name": "CustomFilter", "config": {}},
            "gate": {"module": "ext_kinds_orch", "name": "WrongGate", "config": {}},
        }
        with pytest.raises(ValueError, match="orchestrator.operators.gate implementation is fixed"):
            Kernel(
                archive,
                store,
                mismatched_ops,
                {"module": "tests.support.recipe_components", "name": "Target", "config": {}},
                {"module": "tests.support.recipe_components", "name": "Benchmark", "config": {}},
                (),
                scope=ScopeSpec(editable_globs=("solution.py",)),
                implementation_id="impl-1",
                orchestrator={"module": "ext_kinds_orch", "name": "Orchestrator", "config": {}},
            )


def test_external_orchestrator_custom_configurable_slot_runs_in_kernel(tmp_path: Path, monkeypatch):
    _write(
        tmp_path / "ext_custom_slot.py",
        """
class DummyProposer:
    permission = "readonly"
    execution_mode = "in_process"
    required_capabilities = ()
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        return dict(config or {})

    def run(self, request, ctx):
        return None

class CustomSlotOrch:
    configurable_operators = ("propose", "optimize", "gate")
    fixed_operators = {}
    required_training_splits = frozenset({"val"})
    normal_endings = ("done",)

    def run(self, ctx):
        return ctx.runtime.finish_selected("done", [ctx.root], ctx.root)
""",
    )
    cfg = _make_base_recipe(tmp_path, monkeypatch)
    base_ops = _external_ops(cfg)
    cfg["pythonpath"] = ["."]
    cfg["orchestrator"] = {
        "module": "ext_custom_slot",
        "name": "CustomSlotOrch",
        "operators": {
            "propose": {"module": "ext_custom_slot", "name": "DummyProposer"},
            "optimize": base_ops["optimize"],
            "gate": base_ops["gate"],
        },
    }
    resolved = normalize_recipe(cfg, base_dir=tmp_path, components=True)
    run_dir = tmp_path / "run_custom_slot"
    with create_run(resolved, run_dir=run_dir) as prepared:
        outcome = prepared.run()
        assert outcome["reason"] == "done"


def test_create_run_pythonpath_override_does_not_pollute_identity(tmp_path: Path, monkeypatch):
    from corsi.kernel.recipe import load_recipe

    ws_orig = tmp_path / "ws_id_orig"
    ws_ovr = tmp_path / "ws_id_ovr"
    _write(
        ws_orig / "ext_id_orch.py",
        "class Orchestrator:\n"
        "    normal_endings = ('done',)\n"
        "    def run(self, ctx): return ctx.runtime.finish_selected('done', [ctx.root], ctx.root)\n",
    )
    _write(
        ws_ovr / "ext_id_orch.py",
        "class Orchestrator:\n"
        "    normal_endings = ('done',)\n"
        "    def run(self, ctx): return ctx.runtime.finish_selected('done', [ctx.root], ctx.root)\n",
    )
    cfg = _make_base_recipe(tmp_path, monkeypatch)
    cfg["pythonpath"] = [str(ws_orig.resolve())]
    cfg["orchestrator"] = {"module": "ext_id_orch", "operators": _external_ops(cfg)}
    recipe_path = tmp_path / "recipe.yaml"
    import yaml

    recipe_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    # components=False path (CLI run)
    lazy_recipe = load_recipe(recipe_path, components=False, pythonpath_override=[str(ws_ovr)])
    run_lazy = tmp_path / "run_lazy_id"
    with create_run(lazy_recipe, run_dir=run_lazy, pythonpath_override=[str(ws_ovr)]) as prepared:
        prepared.run()
    id_lazy = json.loads((run_lazy / recipe_identity_path()).read_text(encoding="utf-8"))
    assert id_lazy["config"]["pythonpath"] == [str(ws_orig.resolve())]
    assert str(ws_ovr.resolve()) not in json.dumps(id_lazy)

    # components=True path
    full_recipe = normalize_recipe(cfg, base_dir=tmp_path, components=True, pythonpath_override=[str(ws_ovr)])
    run_full = tmp_path / "run_full_id"
    with create_run(full_recipe, run_dir=run_full, pythonpath_override=[str(ws_ovr)]) as prepared:
        prepared.run()
    id_full = json.loads((run_full / recipe_identity_path()).read_text(encoding="utf-8"))
    assert id_full["config"]["pythonpath"] == [str(ws_orig.resolve())]
    assert str(ws_ovr.resolve()) not in json.dumps(id_full)


def test_branch_preview_and_create_after_workspace_move_with_custom_checkpoint(tmp_path: Path, monkeypatch):
    ws_orig = tmp_path / "ws_br_orig"
    ws_moved = tmp_path / "ws_br_moved"
    _write(
        ws_orig / "ext_br_orch.py",
        """
from corsi.kernel.checkpoint.algorithm import JsonCheckpoint
from corsi.kernel.checkpoint.contracts import ImportPlan

class CustomCkpt(JsonCheckpoint):
    def plan_import(self, state, context):
        return ImportPlan(reevaluate=())

class Orchestrator:
    checkpoint = CustomCkpt("ext_br_orch:Orchestrator")
    normal_endings = ("done",)

    def run(self, ctx):
        return ctx.runtime.finish_selected("done", [ctx.root], ctx.root)
""",
    )
    cfg = _make_base_recipe(tmp_path, monkeypatch)
    cfg["pythonpath"] = [str(ws_orig.resolve())]
    cfg["orchestrator"] = {"module": "ext_br_orch", "operators": _external_ops(cfg)}
    resolved = normalize_recipe(cfg, base_dir=tmp_path, components=True)
    run_dir = tmp_path / "br_src"
    with create_run(resolved, run_dir=run_dir) as prepared:
        prepared.run()
        run_id = prepared.run_id
        root_id = prepared.root_id

    # Move workspace directory so old pythonpath no longer exists.
    ws_orig.rename(ws_moved)

    selection = {"source_run_id": run_id, "node_id": "root", "snapshot_id": root_id}
    preview_summary = checkpoint_branch.preview(
        run_dir,
        selection=selection,
        output=tmp_path / "br_dst",
        pythonpath_override=[str(ws_moved)],
    )
    assert preview_summary["start_round"] == 1

    created = checkpoint_branch.create(
        run_dir,
        tmp_path / "br_dst",
        selection=selection,
        pythonpath_override=[str(ws_moved)],
    )
    assert created["branched_from"]["snapshot_id"] == root_id
    assert (tmp_path / "br_dst" / recipe_identity_path()).is_file()


def test_composite_rejects_builtin_recursion_forwards_base_dir_and_preset_conflict(tmp_path: Path):
    from corsi.orchestration.presets import expand_preset_mapping

    with pytest.raises(ValueError, match="cannot be combined with orchestrator.module/name"):
        expand_preset_mapping(
            {"orchestrator": {"preset": "gepa", "module": "my_mod", "operators": {}}},
            {},
            is_agent=False,
        )

    _write(
        tmp_path / "ext_sub_fixed.py",
        """
class FixedGate:
    def decide(self, candidate, parent, ctx):
        return None

class SubOrch:
    configurable_operators = ("select",)
    fixed_operators = {"gate": {"module": "ext_sub_fixed", "name": "FixedGate"}}

    @staticmethod
    def normalize_config(raw_config, *, base_dir=None):
        return {"seen_base": str(base_dir) if base_dir is not None else None}

    def run(self, ctx):
        return {"versions": [ctx.root], "selected_version": ctx.root}
""",
    )
    with WorkspaceImportScope([tmp_path]):
        cfg = composite.normalize_config(
            {
                "stages": [
                    {
                        "id": "ext_stage",
                        "phase": "harness",
                        "sub_orchestrator": {"module": "ext_sub_fixed", "name": "SubOrch"},
                        "sub_config": {},
                        "operators": {
                            "select": {"module": "tests.support.recipe_components", "name": "Select"},
                        },
                    }
                ]
            },
            base_dir=tmp_path,
        )
        assert cfg["stages"][0]["sub_config"]["seen_base"] == str(tmp_path)
        extra_ops, _ = composite.extract_stage_operators(cfg)
        assert extra_ops["stage.ext_stage.gate"]["module"] == "ext_sub_fixed"
        assert extra_ops["stage.ext_stage.gate"]["name"] == "FixedGate"

        # Overriding a fixed operator of an external sub_orchestrator must raise.
        conflict_cfg = copy.deepcopy(cfg)
        conflict_cfg["stages"][0]["operators"]["gate"] = {
            "module": "tests.support.recipe_components",
            "name": "Gate",
        }
        with pytest.raises(ConfigurationError, match="fixed"):
            composite.extract_stage_operators(conflict_cfg)


@pytest.mark.parametrize("forbidden", ["composite", "evaluation"])
def test_composite_rejects_builtin_recursion(forbidden: str):
    from corsi.orchestration.orchestrator import composite

    with pytest.raises(ConfigurationError, match="cannot be used as a composite sub_orchestrator"):
        composite.normalize_config({"stages": [{"id": "bad", "sub_orchestrator": forbidden, "operators": {}}]})
