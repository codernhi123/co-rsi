# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for RSI Lab LocalModelRunner protocol, registry, host probes, and core lifecycle."""

from __future__ import annotations

import importlib.util
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from tests.support.paths import PROJECT


def _load_module(stem: str):
    path = PROJECT / "corsi/lab/tools" / f"{stem}.py"
    spec = importlib.util.spec_from_file_location(f"test_mod_{stem}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_registry_validates_runner_and_host_helpers(tmp_path, monkeypatch):
    local_model = _load_module("rsi_lab_local_model")

    class _BadId:
        runner_id = "BAD/ID"

        def catalog(self, core, runtime, key, manifest):
            return {}

        def configuration(self, core, runtime, payload, manifest):
            return {}

        def start(self, core, root, runtime, run_root, run_name, experiment, descriptor, manifest, payload):
            return {}

    with pytest.raises(ValueError, match="Invalid runner_id"):
        local_model.register_runner(_BadId())

    class _MissingMethod:
        runner_id = "good_id"

        def catalog(self, core, runtime, key, manifest):
            return {}

    with pytest.raises(TypeError, match="must implement callable configuration"):
        local_model.register_runner(_MissingMethod())

    manifest_file = tmp_path / "examples/demo/rsi-lab-model.yaml"
    manifest_file.parent.mkdir(parents=True)
    parsed = local_model.parse_model_manifest(
        manifest_file,
        {"title": " Demo Model ", "runner": "dummy_runner"},
    )
    assert parsed["title"] == "Demo Model"
    assert parsed["optimization_object"] == "model"

    with pytest.raises(ValueError, match="optimization_object"):
        local_model.parse_model_manifest(
            manifest_file,
            {"title": "Demo", "runner": "dummy_runner", "optimization_object": "artifact"},
        )

    assert local_model.resolve_host_path(tmp_path, "examples/demo", must_exist=True, expect_dir=True) == manifest_file.parent.resolve()
    assert local_model.resolve_host_path(tmp_path, "bad\npath") is None
    assert local_model.resolve_host_path(tmp_path, "examples/missing", must_exist=True) is None

    probed = local_model.probe_python_modules(sys.executable, ["json", "definitely_missing_pkg_xyz_123"])
    assert probed == {"json": True, "definitely_missing_pkg_xyz_123": False}

    def _which_mock(cmd):
        return "/usr/bin/nvidia-smi" if cmd == "nvidia-smi" else None

    monkeypatch.setattr(local_model.shutil, "which", _which_mock)
    monkeypatch.setattr(
        local_model.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="0, NVIDIA H100 80GB HBM3, 81559\n1, NVIDIA H100 80GB HBM3, 81559\n",
            stderr="",
        ),
    )
    gpu_info = local_model.probe_cuda_devices()
    assert gpu_info == {
        "available": True,
        "count": 2,
        "devices": [
            {"index": 0, "name": "NVIDIA H100 80GB HBM3", "memory_total_mb": 81559},
            {"index": 1, "name": "NVIDIA H100 80GB HBM3", "memory_total_mb": 81559},
        ],
        "error": None,
    }

    monkeypatch.setattr(local_model.shutil, "which", lambda _cmd: None)
    missing_gpu = local_model.probe_cuda_devices()
    assert missing_gpu["available"] is False and missing_gpu["count"] == 0


def test_dummy_local_model_runner_end_to_end_through_rsi_lab_core(tmp_path):
    core = _load_module("rsi_lab_api").load_core()
    local_model = core._local_model_module()

    examples_dir = tmp_path / "examples/dummy_model"
    examples_dir.mkdir(parents=True)
    (examples_dir / "rsi-lab-model.yaml").write_text(
        "title: Dummy Model Runner\nrunner: dummy-local-model\ndescription: Pluggable model substrate test\n",
        encoding="utf-8",
    )
    (tmp_path / "corsi/application/catalog").mkdir(parents=True)
    (tmp_path / "corsi/application/catalog/catalog.yaml").write_text(
        json.dumps(
            {
                "configurations": {},
                "artifacts": {},
                "models": {"dummy_model": "examples/dummy_model/rsi-lab-model.yaml"},
            }
        ),
        encoding="utf-8",
    )

    class MinimalRunner(local_model.BaseLocalModelRunner):
        runner_id = "minimal-local-model"

        def catalog(self, core_mod, runtime, key, manifest):
            return {}

        def configuration(self, core_mod, runtime, payload, manifest):
            return {}

        def start(self, core_mod, root, runtime, run_root, run_name, experiment, descriptor, manifest, payload):
            return {}

    minimal = MinimalRunner()
    assert isinstance(minimal, local_model.LocalModelRunner)
    assert minimal.read_projection(core, tmp_path) == {}
    assert minimal.overview_config(core, tmp_path, {}, {}) == {}
    assert minimal.phase(core, tmp_path, tmp_path, "stopped", {}, {}, {}) == {}
    assert minimal.can_resume(core, {}, {}, {}) is False

    class DummyRunner(local_model.BaseLocalModelRunner):
        runner_id = "dummy-local-model"

        def catalog(self, core_mod, runtime, key, manifest):
            return {
                "description": manifest.get("description") or "",
                "max_attempts": 2,
                "scoring": "val_acc",
                "missing": [],
            }

        def configuration(self, core_mod, runtime, payload, manifest):
            rounds = payload.get("max_attempts", 2)
            if not isinstance(rounds, int) or isinstance(rounds, bool) or rounds < 1:
                raise core_mod.LabError("DUMMY_CONFIG", "max_attempts must be a positive integer")
            return {"max_attempts": rounds, "learning_rate": float(payload.get("learning_rate", 1e-5))}

        def start(self, core_mod, root, runtime, run_root, run_name, experiment, descriptor, manifest, payload):
            if payload.get("dry_run", True):
                return {
                    "success": True,
                    "dry_run": True,
                    "run_name": run_name,
                    "experiment": experiment,
                    "ready": True,
                    "commands": [{"step": "run", "display": f"dummy-train {experiment}"}],
                    "missing": [],
                }
            core_mod.write_managed_json(
                run_root / "input" / local_model.MODEL_INPUT_FILENAME,
                {
                    **descriptor,
                    "experiment": experiment,
                },
            )
            with core_mod.control_job_update():
                jobs = core_mod.read_jobs(root)
                jobs["jobs"][run_name] = {
                    "run_name": run_name,
                    "run_root": str(run_root),
                    "experiment": experiment,
                    "kind": "model",
                    "runner": self.runner_id,
                    "host": True,
                    "status": "stopped",
                    "started_at": core_mod.now_iso(),
                }
                core_mod.save_jobs(root, jobs)
            return {
                "success": True,
                "dry_run": False,
                "resumed": bool(payload.get("resume")),
                "job": core_mod.read_jobs(root)["jobs"][run_name],
                "commands": [],
            }

        def read_projection(self, core_mod, run_root):
            return {
                "run_id": f"dummy-{run_root.name}",
                "attempt_order": ["attempt-0"],
                "attempts": {"attempt-0": {"attempt_id": "attempt-0", "finished_at": "2026-01-01T00:00:00Z"}},
                "evaluations": [{"evaluation_id": "ev-0", "split": "val", "complete": True, "metrics": {"val_acc": 0.75}}],
            }

        def overview_config(self, core_mod, root, host, model_meta):
            return {"primary_metric": "val_acc"}

        def phase(self, core_mod, run_root, run_dir, status, archive, job, model_meta):
            return {"label": "模型微调已暂停", "custom_stage": "dummy_sft"}

        def can_resume(self, core_mod, archive, job, execution_status):
            return True

    # Unregistered runner should emit a non-fatal warning in catalog.
    local_model.unregister_runner("dummy-local-model")
    rows_unreg, warnings_unreg = core.list_model_templates(tmp_path)
    assert rows_unreg == []
    assert any("dummy-local-model" in w and "未注册" in w for w in warnings_unreg)

    local_model.register_runner(DummyRunner())
    try:
        rows, warnings = core.list_model_templates(tmp_path)
        assert warnings == []
        assert len(rows) == 1
        assert rows[0]["path"] == "model:dummy_model"
        assert rows[0]["optimization_objects"] == ["model"]
        assert rows[0]["configuration_kind"] == "model_runner"

        preview = core.create_experiment(
            tmp_path,
            {
                "name": "dummy-exp",
                "base": "model:dummy_model",
                "optimization_object": "model",
                "action": "preview-yaml",
                "max_attempts": 3,
            },
        )
        assert preview["preview"] is True
        assert "max_attempts: 3" in preview["content"]

        created = core.create_experiment(
            tmp_path,
            {
                "name": "dummy-exp",
                "base": "model:dummy_model",
                "optimization_object": "model",
                "max_attempts": 3,
            },
        )
        assert created["path"] == "model:dummy-exp"
        with pytest.raises(core.LabError) as exists_exc:
            core.create_experiment(
                tmp_path,
                {
                    "name": "dummy-exp",
                    "base": "model:dummy_model",
                    "optimization_object": "model",
                    "max_attempts": 3,
                },
            )
        assert exists_exc.value.code == "EXPERIMENT_EXISTS"

        dry = core.start_run(tmp_path, {"run_name": "run-1", "experiment": "model:dummy-exp", "dry_run": True})
        assert dry["dry_run"] is True and dry["ready"] is True

        with pytest.raises(core.LabError) as confirm_exc:
            core.start_run(tmp_path, {"run_name": "run-1", "experiment": "model:dummy-exp", "dry_run": False})
        assert confirm_exc.value.code == "CONFIRM_REQUIRED"

        started = core.start_run(
            tmp_path,
            {"run_name": "run-1", "experiment": "model:dummy-exp", "dry_run": False, "confirm": True},
        )
        assert started["dry_run"] is False and started["job"]["kind"] == "model"

        # Config drift without resume=True must fail closed.
        core.create_experiment(
            tmp_path,
            {
                "name": "dummy-exp",
                "base": "model:dummy_model",
                "optimization_object": "model",
                "max_attempts": 5,
                "overwrite": True,
            },
        )
        with pytest.raises(core.LabError) as drift_exc:
            core.start_run(
                tmp_path,
                {"run_name": "run-1", "experiment": "model:dummy-exp", "dry_run": False, "confirm": True},
            )
        assert drift_exc.value.code == "RUN_EXISTS"

        resumed = core.start_run(
            tmp_path,
            {
                "run_name": "run-1",
                "experiment": "model:dummy-exp",
                "dry_run": False,
                "confirm": True,
                "resume": True,
            },
        )
        assert resumed["resumed"] is True

        detail = core.describe_run(tmp_path, "run-1")
        assert detail["config"]["scenario"] == "dummy_model"
        assert detail["config"]["primary_metric"] == "val_acc"
        assert detail["phase"]["custom_stage"] == "dummy_sft"
        assert detail["model_resume"] is True
        assert detail["metrics"]["val"] == {"val_acc": 0.75}

        listed = core.discover_runs(tmp_path)
        assert listed[0]["name"] == "run-1"
        assert listed[0]["has_archive"] is True
    finally:
        local_model.unregister_runner("dummy-local-model")


def test_local_model_module_thread_safe_and_standalone_dispatch(tmp_path):
    """_local_model_module() caches per file thread-safely and _self_module() tolerates anonymous module execution."""
    core_path = PROJECT / "corsi/lab/tools/rsi_lab_core.py"
    spec = importlib.util.spec_from_file_location("anon_rsi_lab_core_test", core_path)
    core = importlib.util.module_from_spec(spec)
    # Intentionally omit sys.modules registration to exercise _self_module() fallback.
    spec.loader.exec_module(core)
    assert spec.name not in sys.modules

    rows, warnings = core.list_model_templates(tmp_path)
    assert rows == [] and warnings == []

    with ThreadPoolExecutor(max_workers=4) as pool:
        loaded = list(pool.map(lambda _i: core._local_model_module(), range(8)))
    assert len({id(mod) for mod in loaded}) == 1
    assert loaded[0].__name__ in sys.modules
