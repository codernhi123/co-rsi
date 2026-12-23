# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Experiment-level scope_limit, ACE single-file, specificity, single source of truth, and WARN channel tests."""

import importlib.util
import io
import json
import random
from contextlib import redirect_stderr
from copy import deepcopy

import pytest
import yaml

from corsi.application.doctor import diagnose
from corsi.application.evolution import compile_policy
from corsi.application.experiment import ExperimentError, load_experiment
from corsi.application.experiment_run import _emit_warnings
from corsi.cli import main as cli_main
from corsi.contracts.models import OperatorContext, TrainTask
from corsi.orchestration.operator.diagnose._method import MethodDiagnoser
from corsi.orchestration.operator.rollout.epoch_batch import EpochBatchSampler
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit

def _load_sample(rel):
    from tests.unit_tests.run.experiment_configurations import configuration

    if rel == "searchqa.yaml":
        return configuration("searchqa", method="component")
    if rel.endswith("-skillopt.yaml"):
        raw = {
            "name": "liteagent-searchqa-skillopt",
            "target": {"kind": "agent", "backend": "liteagent"},
            "orchestrator": {"preset": "skillopt"},
            "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
        }
        return load_experiment("skillopt.yaml", content=yaml.safe_dump(raw).encode("utf-8"))["config"]
    method = rel.rsplit("-", 1)[-1].removesuffix(".yaml")
    return configuration("searchqa", method=method)


def _write_temp(tmp_path, doc, name="exp.yaml"):
    path = tmp_path / name
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def test_experiment_scope_limit_rejects_out_of_bound_categories(tmp_path):
    # GEPA only permits prompt editable and empty readonly
    gepa = _load_sample("variants/liteagent-sampled/liteagent-searchqa-gepa.yaml")
    gepa["scope"]["editable"] = ["prompt", "skill"]
    with pytest.raises(ExperimentError, match="scope_limit") as exc_info:
        load_experiment(_write_temp(tmp_path, gepa, "gepa_bad.yaml"))
    assert str(exc_info.value).startswith("scope.editable:")
    assert "scope.evolution." not in str(exc_info.value)

    gepa_ro = _load_sample("variants/liteagent-sampled/liteagent-searchqa-gepa.yaml")
    gepa_ro["scope"]["readonly"] = ["skill"]
    with pytest.raises(ExperimentError, match="scope_limit") as ro_exc:
        load_experiment(_write_temp(tmp_path, gepa_ro, "gepa_ro.yaml"))
    assert str(ro_exc.value).startswith("scope.readonly:")
    assert "scope.evolution." not in str(ro_exc.value)

    # SkillOpt only permits skill editable and empty readonly
    skillopt = _load_sample("variants/liteagent-sampled/liteagent-searchqa-skillopt.yaml")
    skillopt["scope"]["editable"] = ["prompt"]
    with pytest.raises(ExperimentError, match="scope_limit"):
        load_experiment(_write_temp(tmp_path, skillopt, "skillopt_bad.yaml"))

    # OPRO permits multiple prompt paths
    opro = _load_sample("variants/liteagent-sampled/liteagent-searchqa-opro.yaml")
    opro["scope"]["editable"] = ["prompts/system.md", "prompts/extra.md"]
    opro["scope"].pop("modules", None)
    assert load_experiment(_write_temp(tmp_path, opro, "opro_multi.yaml"))["warnings"] == []


def test_ace_single_file_load_time_error_and_inventory_expansion(tmp_path):
    ace = _load_sample("variants/liteagent-sampled/liteagent-searchqa-ace.yaml")
    # Explicit multiple prompt files -> load-time error
    ace["scope"]["editable"] = ["prompts/system.md", "prompts/extra.md"]
    ace["scope"].pop("modules", None)
    with pytest.raises(ExperimentError, match="requires exactly 1 editable file"):
        load_experiment(_write_temp(tmp_path, ace, "ace_multi.yaml"))

    # Category 'prompt' narrows safely to Target instruction_file; multi-file ACE modules are rejected
    ace_mod = _load_sample("variants/liteagent-sampled/liteagent-searchqa-ace.yaml")
    ace_mod["scope"]["editable"] = ["prompt"]
    ace_mod["scope"]["modules"] = {"instruction": ["prompts/system.md", "prompts/extra.md"]}
    with pytest.raises(ExperimentError, match="requires exactly 1 editable file"):
        load_experiment(_write_temp(tmp_path, ace_mod, "ace_mod.yaml"))


def test_fine_grained_editable_readonly_specificity_and_optional_modules(tmp_path):
    profile = {
        "orchestrator": {"use": "default", "operators": {}},
        "scope": {
            "editable": ["prompts/system.md"],
            "readonly": ["prompt"],
        },
        "target": {"runtime": {"trusted_model_gateway": True}},
    }
    declarations = {"prompt": ["prompts/**"], "skill": ["skills/**"]}
    warnings = []
    compiled, _ = compile_policy(
        profile,
        ["components.yaml"],
        declarations,
        instruction_file="prompts/system.md",
        staged_files=["prompts/system.md", "prompts/helper.md", "skills/main/SKILL.md"],
        warnings=warnings,
    )
    assert compiled["editable"] == ["prompts/system.md"]
    assert compiled["readonly"] == ["prompts/helper.md"]
    assert warnings == []

    # Editable prompt without instruction_file triggers non-blocking WARN
    no_inst = deepcopy(profile)
    no_inst["scope"]["editable"] = ["prompts/helper.md"]
    no_inst["scope"]["readonly"] = []
    warn_list = []
    compile_policy(
        no_inst,
        ["components.yaml"],
        declarations,
        instruction_file="prompts/system.md",
        warnings=warn_list,
    )
    assert len(warn_list) == 1
    assert warn_list[0]["level"] == "warn"
    assert warn_list[0]["path"] == "scope.editable"
    assert "prompts/system.md" in warn_list[0]["reason"]

    # SkillOpt (no prompt editing) never triggers missing instruction_file WARN
    skillopt = _load_sample("variants/liteagent-sampled/liteagent-searchqa-skillopt.yaml")
    loaded_skillopt = load_experiment(_write_temp(tmp_path, skillopt, "skillopt.yaml"))
    assert loaded_skillopt["warnings"] == []


def test_single_source_of_truth_drift_rejection_and_modules_alias(tmp_path):
    # Explicit operator policy conflicting with scope is rejected
    bad_policy = _load_sample("searchqa.yaml")
    bad_policy["orchestrator"]["operators"]["diagnose"].setdefault("config", {})["policy"] = {
        "strategy": "component_rca",
        "editable": ["prompt"],
        "readonly": [],
    }
    with pytest.raises(ExperimentError, match="Conflicts with scope"):
        load_experiment(_write_temp(tmp_path, bad_policy, "bad_policy.yaml"))

    # Explicit operator declarations conflicting with Harness declarations is rejected
    bad_decl = _load_sample("searchqa.yaml")
    bad_decl["orchestrator"]["operators"]["diagnose"].setdefault("config", {})["declarations"] = {
        "prompt": ["prompts/**"]
    }
    with pytest.raises(ExperimentError, match="Conflicts with Harness declarations"):
        load_experiment(_write_temp(tmp_path, bad_decl, "bad_decl.yaml"))

    # Diagnose operator accepts canonical 'modules' as well as compat 'components'
    diag_new = MethodDiagnoser.normalize_config(
        {"modules": {"instruction": ["prompts/system.md"]}, "optimization_object": {"paths": ["prompts/system.md"]}},
        base_dir=tmp_path,
    )
    diag_old = MethodDiagnoser.normalize_config(
        {"components": {"instruction": ["prompts/system.md"]}, "optimization_object": {"paths": ["prompts/system.md"]}},
        base_dir=tmp_path,
    )
    assert diag_new["modules"] == diag_old["components"] == {"instruction": ["prompts/system.md"]}
    assert MethodDiagnoser(**diag_new).optimization_object == {
        "kind": "instruction",
        "paths": ["prompts/system.md"],
    }


def test_epoch_batch_sampler_derives_seed_from_run_seed(tmp_path):
    assert EpochBatchSampler.normalize_config({"batch_size": 2, "num_epochs": 1}, base_dir=tmp_path) == {
        "batch_size": 2,
        "num_epochs": 1,
    }
    sampler = EpochBatchSampler(batch_size=2, num_epochs=1)
    tasks = tuple(TrainTask(f"t{i}", "") for i in range(5))
    ctx_42 = OperatorContext(call_id="attempt-0", config={"seed": 42, "component_step": 0})
    ctx_99 = OperatorContext(call_id="attempt-0", config={"seed": 99, "component_step": 0})
    plan_a = sampler.plan_rollout(None, tasks, (), ctx_42).task_ids
    plan_b = sampler.plan_rollout(None, tasks, (), ctx_42).task_ids
    assert plan_a == plan_b
    expected = [t.task_id for t in tasks]
    random.Random(42).shuffle(expected)
    assert plan_a == tuple(expected[:2])
    assert sampler.plan_rollout(None, tasks, (), ctx_99).task_ids != plan_a


def test_warn_channel_propagation_without_changing_frozen_identity(tmp_path):
    import hashlib

    base = _load_sample("variants/liteagent-sampled/liteagent-searchqa-ahe.yaml")
    base_path = _write_temp(tmp_path, base, "clean.yaml")
    clean = load_experiment(base_path)
    assert clean["warnings"] == []

    legacy_doc = deepcopy(base)
    legacy_doc["orchestrator"]["config"]["max_steps"] = 4
    with pytest.raises(ExperimentError, match="orchestrator.config.max_steps: Unknown field"):
        load_experiment(_write_temp(tmp_path, legacy_doc, "legacy.yaml"))

    warned_doc = deepcopy(base)
    warned_doc["scope"]["editable"] = ["prompts/alternate.md"]
    warned_doc["scope"]["readonly"] = ["prompts/system.md"]
    warned_doc["scope"].pop("modules", None)
    warned_path = _write_temp(tmp_path, warned_doc, "warned.yaml")
    warned = load_experiment(warned_path)
    assert warned["warnings"] == [
        {
            "level": "warn",
            "path": "scope.editable",
            "reason": "Editable scope does not include Target instruction_file 'prompts/system.md'; "
            "selected files may not be loaded by Target",
        }
    ]
    # Non-blocking WARN never enters canonical config payload or alters sha256
    canonical_payload = json.dumps(warned["config"], sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    assert warned["sha256"] == hashlib.sha256(canonical_payload).hexdigest()

    # _emit_warnings outputs stderr + writes reports/warnings.json independently
    out_dir = tmp_path / "run_out"
    (out_dir / "reports").mkdir(parents=True)
    err_emit = io.StringIO()
    with redirect_stderr(err_emit):
        _emit_warnings(warned["warnings"], root=out_dir)
    assert "[WARN] scope.editable" in err_emit.getvalue()
    assert json.loads((out_dir / "reports/warnings.json").read_text(encoding="utf-8")) == warned["warnings"]

    # CLI plan exposes structured warnings in JSON output
    from contextlib import redirect_stdout

    out_plan = io.StringIO()
    with redirect_stdout(out_plan):
        rc = cli_main(["agent", "plan", "--config", str(warned_path), "--format", "json"])
    assert rc == 0
    assert json.loads(out_plan.getvalue())["warnings"] == warned["warnings"]

    # Doctor diagnose surfaces config warnings as 'warn' checks
    doctor_report = diagnose(experiment=warned_path, offline=True)
    warn_checks = [c for c in doctor_report["checks"] if c["id"].startswith("config.warning.")]
    assert len(warn_checks) == 1 and warn_checks[0]["status"] == "warn"

    # RSI Lab preview returns structured warnings
    lab_path = PROJECT / "corsi/lab/tools/rsi_lab_core.py"
    spec = importlib.util.spec_from_file_location("rsi_lab_core_test", lab_path)
    lab = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lab)
    preview = lab._check_yaml_schema(
        PROJECT, warned_path, content=warned_path.read_text(encoding="utf-8"), details=True
    )
    assert preview["warnings"] == warned["warnings"]


def test_jiuwenswarm_source_swebench_joint_ahe_receives_strategy(tmp_path, monkeypatch):
    from corsi.harness.jiuwenswarm import source
    from corsi.harness.jiuwenswarm.source import build

    monkeypatch.setattr(source, "load_environment", lambda _path: {"files_sha256": "lint-fixture"})
    monkeypatch.setattr(
        build,
        "baseline_files",
        lambda *_args: {path: {} for path in source.declared_behavior_sources()},
    )
    doc = yaml.safe_load((PROJECT / "examples/swebench/jiuwenswarm-dsh-ahe-smoke.yaml").read_text(encoding="utf-8"))
    doc["scope"]["editable"] = ["code", "prompt", "skill"]
    doc["scope"]["readonly"] = []
    loaded = load_experiment(_write_temp(tmp_path, doc, "swebench_joint_ahe.yaml"))
    assert loaded["config"]["scope"]["editable"] == ["code", "prompt", "skill"]
    assert loaded["config"]["orchestrator"]["use"] == "ahe"


def test_reconcile_method_operators_resolves_standard_use_and_matches_scope_preview(tmp_path):
    from corsi.application.recipe.scope import query_experiment_scope

    ace = _load_sample("variants/liteagent-sampled/liteagent-searchqa-ace.yaml")
    loaded = load_experiment(_write_temp(tmp_path, ace, "ace_scope_preview.yaml"))["config"]
    preview = query_experiment_scope(loaded, {})["selection"]
    _, operators = compile_policy(
        deepcopy(loaded),
        ["components.yaml"],
        {"prompt": ["prompts/**"], "skill": ["skills/**"]},
        instruction_file="prompts/system.md",
        backend="liteagent",
        method_operators=None,
    )
    assert preview["operators"]["optimize"] == operators["optimize"]
    assert operators["optimize"]["name"] == "ACEPlaybookUpdater"
    assert "use" not in operators["optimize"]
