# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the CANNBench binding through the normal lab entry points."""

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

from tests.support.paths import PROJECT

TOOLS = PROJECT / "plugins/rsi-lab/tools"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cannbench_lab_test", TOOLS / "rsi_lab_core.py")
    core = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, core)
    spec.loader.exec_module(core)
    root = tmp_path / "platform"
    scenario = root / "examples/cannbench"
    (scenario / "config").mkdir(parents=True)
    shutil.copyfile(
        PROJECT / "examples/cannbench/config/operator_options.json",
        scenario / "config/operator_options.json",
    )
    (root / "corsi/application/catalog").mkdir(parents=True, exist_ok=True)
    (root / "corsi/application/catalog/official_cases.json").write_text(
        json.dumps(
            {
                "artifacts": {
                    "cannbench": "examples/cannbench/rsi-lab-artifact.yaml"
                },
            }
        )
    )
    (scenario / "rsi-lab-artifact.yaml").write_text(
        "runner: cannbench-product\ntitle: CANNBench\ndescription: Source optimization\n",
        encoding="utf-8",
    )
    (scenario / "grading.ssh.yaml").write_text("eval: {timeout: 180}\n", encoding="utf-8")
    selections = {
        "select": "greedy_best",
        "rollout": "full_or_random_sampler",
        "diagnose": "artifact_agent_diagnoser",
        "optimize": "artifact_agent",
        "filter": "task_function_filter",
        "gate": "task_function_gate",
    }
    (scenario / "config/operator_options.json").write_text(
        json.dumps({stage: {name: None} for stage, name in selections.items()})
    )
    monkeypatch.setattr(core, "docker_text", lambda *_, **__: "sha256:" + "a" * 64)
    monkeypatch.setattr(core, "_docker_bin", lambda: "docker")
    monkeypatch.setattr(core, "_inspect_controlled", lambda _: [])
    for key in ("CORSI_CANNBENCH_PASSWORD",):
        monkeypatch.delenv(key, raising=False)
    return core, root


def _register(core, root, rounds=1):
    return core.create_artifact_experiment(
        root,
        dict(
            base="artifact:cannbench",
            name="cann-test",
            max_attempts=rounds,
            overwrite=True,
        ),
    )


def test_catalog_and_preflight_keep_missing_scene_visible(lab):
    core, root = lab
    rows, errors = core.list_artifact_templates(root)
    assert not errors and rows[0]["runner"] == "cannbench-product"
    assert rows[0]["operator"] == "level1/exp" and "INITIAL_PROJECT" in rows[0]["missing"]
    exp = _register(core, root)["path"]
    request = dict(experiment=exp, run_name="cann-test", env_file=str(root / "untrusted.env"))
    plan = core.start_run(root, dict(request, dry_run=True))
    assert not plan["ready"] and "INITIAL_PROJECT" in plan["commands"][0]["display"]
    assert not core.local_runs_dir(root).exists() or not (core.local_runs_dir(root) / "cann-test").exists()
    with pytest.raises(core.LabError, match="缺少运行依赖"):
        core.start_run(root, dict(request, dry_run=False, confirm=True))


def test_launch_is_idempotent_and_detail_uses_public_projection(lab, monkeypatch):
    core, root = lab
    profile = root / "examples/cannbench/docker"
    profile.mkdir(parents=True)
    (profile / ".env.rsi-lab").write_text(
        "CANNBENCH_ROOT=bench\nCANN_RESOURCES_ROOT=res\nMODEL_CONFIG_DIR=model\n"
        "SSH_KNOWN_HOSTS=hosts\nINITIAL_PROJECT=initial.tar.gz\n",
        encoding="utf-8",
    )
    (profile / "credentials.env").write_text("CORSI_CANNBENCH_PASSWORD=never-public\n", encoding="utf-8")
    for folder in (
        "bench/tasks/level1/exp",
        "res",
        "model",
        "examples/cannbench/knowledge",
        "corsi",
    ):
        (root / folder).mkdir(parents=True, exist_ok=True)
    scene_files = (
        "optimize_operator.py",
        "src/optimize_operator.py", "src/checks.py", "src/gate.py",
        "knowledge/build_bundle.py", "knowledge/knowledge_query.py",
        "config/operators.yaml", "task/task.json", "task/KNOWLEDGE.md",
        "task/DIAGNOSIS.md", "task/IMPLEMENT.md",
    )
    for name in ("model/config.yaml", "hosts", "initial.tar.gz",
        *("examples/cannbench/" + p for p in scene_files)):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("fixture", encoding="utf-8")
    commands = []
    monkeypatch.setattr(core, "launch_pipeline", lambda *args: commands.append(args))
    exp = _register(core, root)["path"]
    request = dict(experiment=exp, run_name="cann-test", dry_run=False, confirm=True)
    act = core.start_run(root, request)
    assert len(commands) == 1 and act["job"]["kind"] == "artifact"
    argv = commands[0][2][0]["argv"]
    assert "/var/run/docker.sock" not in " ".join(argv)
    assert any("/opt/corsi/examples/cannbench/optimize_operator.py" in item for item in argv)
    assert core.docker_mount(
        root / "examples/cannbench/src", "/opt/corsi/examples/cannbench/src", readonly=True,
    ) in argv
    assert any("/opt/corsi/examples/cannbench/knowledge" in item for item in argv)
    assert "never-public" not in str(act) + str(argv)
    assert commands[0][3]["CORSI_CANNBENCH_PASSWORD"] == "never-public"
    assert all(f"/work{suffix}" in " ".join(argv) for suffix in ("",))

    monkeypatch.setattr(core, "_inspect_controlled", lambda _: [{"State": {"Running": True}}])
    duplicate = core.start_run(root, request)
    assert duplicate["job"]["containers"] == act["job"]["containers"] and len(commands) == 1
    _register(core, root, rounds=3)
    with pytest.raises(core.LabError, match="运行配置已变化"):
        core.start_run(root, request)

    run_root = Path(act["job"]["run_root"])
    (run_root / "logs").mkdir()
    (run_root / "cannbench-public/state.json").write_text(
        json.dumps(
            dict(
                run_id="saved-run",
                result=dict(selected_version="a" * 64),
                evaluations=[
                    dict(snapshot_id="a" * 64, split="val", metrics={"score": 1.2, "correct": 1.0}, complete=True),
                    dict(snapshot_id="b" * 64, split="val", metrics={"score": 7}, complete=True),
                ],
            )
        ),
        encoding="utf-8",
    )
    detail = core.describe_run(root, "cann-test")
    assert detail["config"]["scenario"] == "cannbench"
    assert detail["config"]["primary_metric"] == "score"
    assert detail["metrics"]["val"] == {"score": 1.2, "correct": 1.0}
    assert detail["result"]["selected_version"] == "a" * 64
