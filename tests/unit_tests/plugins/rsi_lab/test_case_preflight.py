# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local checks for Agent case cards."""

import json

import pytest

from tests.support.rsi_lab import lab as lab


def test_bootstrap_keeps_live_preflight_out_of_catalog(lab, monkeypatch):
    api, core, root = lab
    catalog = {"success": True, "experiments": [{"path": "demo", "backend": "agent"}]}
    monkeypatch.setattr(core, "build_catalog", lambda root, force: catalog)
    checks = []

    def images(args, timeout):
        checks.append(args)
        return ""

    monkeypatch.setattr(core, "docker_text", images)
    light = api.dispatch("GET", "/api/bootstrap", {"light": "1"}, default_root=str(root))
    assert light["catalog_pending"] and not checks
    full = api.dispatch("GET", "/api/bootstrap", default_root=str(root))
    check = full["experiments"][0]["preflight"]
    assert not checks and check["docker_required"] is False and check["docker"] is None
    assert check["missing_images"] == []
    assert "settings" not in catalog and "preflight" not in catalog["experiments"][0]


def test_paper_host_requires_a_user_connection_and_ignores_inherited_judge(lab, monkeypatch):
    _, core, root = lab
    monkeypatch.setenv("CORSI_JUDGE_API_KEY", "unused")
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setattr(core, "_docker_bin", lambda: "docker")
    monkeypatch.setattr(core, "_paper_config_path", lambda *_: root / "paper.yaml")
    monkeypatch.setattr(core, "_paper_pipeline", lambda *_: [dict(step="run", log="test.log")])
    launched = []
    monkeypatch.setattr(core, "launch_pipeline", lambda *args, env: launched.append(env))
    request = dict(
        run_name="paper-test", experiment=str(core.WORKSPACE_CONFIGS / "paper" / "test.yaml"),
        dry_run=False, confirm=True,
    )
    with pytest.raises(core.LabError, match="模型管理"):
        core.start_run(root, request)
    assert not launched
    core.save_model_env(root, dict(api_key="test", base_url="http://127.0.0.1:1", model="local"))
    core.start_run(root, request)
    assert launched[0]["CORSI_MODEL_ENV_FILE"] == str(core.model_env_path(root))
    assert not {"CORSI_JUDGE_API_KEY", "OPENAI_API_KEY"}.intersection(launched[0])


def test_preflight_reads_live_images_without_changing_catalog(lab, monkeypatch):
    _, core, root = lab
    rows = [dict(path="example", backend="agent", case_images=["worker:local"] * 2)]
    outputs = iter([None, "", "runner:latest\nworker:local\n"])
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: next(outputs))

    def check():
        return core.case_preflight(root, rows, {"image": "runner"})[0]["preflight"]

    offline = check()
    assert not offline["docker"] and not offline["missing_images"]
    assert check()["missing_images"] == ["runner", "worker:local"]
    assert check() == dict(docker=True, docker_required=True, missing_images=[], missing_environment=[])
    assert "preflight" not in rows[0]


def test_swebench_grading_requires_docker_without_a_runner_image(lab, monkeypatch):
    api, core, root = lab
    rows = [dict(path="custom.yaml", benchmark="swebench", backend="jiuwenswarm")]
    monkeypatch.setattr(core, "build_catalog", lambda root, force: {"experiments": rows})
    outputs = iter([None, ""])
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: next(outputs))

    def check():
        data = api.dispatch("GET", "/api/bootstrap", default_root=str(root))
        return data["experiments"][0]["preflight"]

    offline = check()
    assert offline["grading_requires_docker"] and offline["docker_required"]
    assert offline["docker"] is False
    assert offline["grading_image_policy"] == "on_demand"
    rows[0]["local_grading_images"] = True
    online = check()
    assert online["docker"] is True and online["missing_images"] == []
    assert online["grading_image_policy"] == "local"


def test_mixed_catalog_only_probes_container_cases_once(lab, monkeypatch):
    _, core, root = lab
    rows = [
        dict(backend="liteagent", case_images=["worker:local"]),
        dict(backend="liteagent"),
        dict(backend="agent", runtime_image="runner"),
        dict(optimization_objects=["artifact"], runner="cannbench-product"),
    ]
    calls = []
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: calls.append(args))
    checks = [row["preflight"] for row in core.case_preflight(root, rows, {})]
    assert len(calls) == 1
    assert [check["docker_required"] for check in checks] == [True, False, True, True]
    assert [check["docker"] for check in checks] == [False, None, False, False]


def test_artifact_checks_auxiliary_image_and_reports_names_only(lab, monkeypatch):
    _, core, root = lab
    folder = root / "examples" / "demo"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "rsi-lab-artifact.yaml"
    path.write_text(
        "runtime_image: localhost:5000/demo\n"
        "required_environment: [DEMO_KEY, DEMO_URL]\n"
        "environment_fallbacks: {DEMO_KEY: DEMO_DEFAULT}\n"
        "docker_images: [paper-tex:min]\n",
        encoding="utf-8",
    )
    (folder / "recipe.yaml").write_text("{}", encoding="utf-8")
    (folder / "plugin-runtime.Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (root / ".env").write_text("DEMO_DEFAULT=private-value\n", encoding="utf-8")
    monkeypatch.delenv("DEMO_URL", raising=False)
    monkeypatch.delenv("DEMO_KEY", raising=False)
    monkeypatch.setattr(core, "_artifact_templates", lambda root: ({"artifact:demo": (root, path)}, []))
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: "localhost:5000/demo:latest")
    rows = [dict(path="artifact:demo", optimization_objects=["artifact"])]
    check = core.case_preflight(root, rows, {})[0]["preflight"]
    assert check["missing_images"] == ["paper-tex:min"]
    assert "build" not in check
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: "")
    missing = core.case_preflight(root, rows, {})[0]["preflight"]
    assert missing["build"] == "docker build -f examples/demo/plugin-runtime.Dockerfile -t localhost:5000/demo ."
    assert check["missing_environment"] == ["DEMO_KEY", "DEMO_URL"]
    assert "private-value" not in json.dumps(check)
    path.unlink()
    assert core.case_preflight(root, rows, {})[0]["preflight"]["unknown"]


def test_catalog_probes_docker_once_per_refresh(lab, monkeypatch):
    import subprocess

    from corsi.application import doctor

    _, core, root = lab
    commands = []
    probes = [{"kind": "binary", "name": "docker"}]
    entries = {
        name: dict(recipe=name, preflight_probes=probes, readiness_tier="container_image")
        for name in ("demo", "demo2")
    }
    rows = [dict(path=name, benchmark=name, backend="agent") for name in entries]
    for name in entries:
        (root / name).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(core, "_example_source", lambda root: root)

    def docker_info(args, **kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 1 if len(commands) == 1 else 0, stdout="28")

    monkeypatch.setattr(core, "_official_cases", lambda root: {"examples": entries})
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/bin/docker")
    monkeypatch.setattr(doctor.subprocess, "run", docker_info)
    first = core.case_preflight(root, rows, {})
    assert len(commands) == 1 and all(row["preflight"]["issues"] for row in first)
    second = core.case_preflight(root, rows, {})
    assert len(commands) == 2 and not any(row["preflight"]["issues"] for row in second)


def test_worker_preflight_matches_launch_without_writing_credentials(lab, monkeypatch):
    _, core, root = lab
    models = core.models
    worker = dict(id="editor", version="v1", api_key="private", base_url="https://example.org", model="editor")
    config = dict(revision="rev", default_id="default", roles={"worker": {"profile": "editor"}}, profiles=[worker])
    folder = models.directory(root)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "connections.json").write_text(json.dumps(config), encoding="utf-8")
    manifest = {"recipe_environment": {"worker.model": "MODEL_NAME"}, "required_environment": ["WORKER_API_KEY"]}
    path, values = models.preview_artifact_environment(root, manifest)
    assert path is None and not list(folder.rglob("*.env"))
    manifest["execution_mode"] = "os_light"
    mode = {"preflight_probes": [{"kind": "env", "var": "CORSI_MODEL_API_KEY"}]}
    entry = {"execution_modes": {"os_light": mode}}
    monkeypatch.setattr(core, "_official_cases", lambda root: {"examples": {"demo": entry}})
    monkeypatch.setattr(core, "_artifact_templates", lambda root: ({"artifact:demo": (root, folder)}, []))
    monkeypatch.setattr(core, "_load_artifact_template", lambda *args, **kwargs: (None, manifest))
    result = core.case_preflight(root, [dict(path="artifact:demo")], {})[0]["preflight"]
    assert not result["issues"] and not result["missing_environment"]
    assert "private" not in json.dumps(result) and not list(folder.rglob("*.env"))
    preview, keys = core._artifact_environment(path, manifest, overrides=values)
    actual, _ = core._artifact_environment(models.artifact_environment(root, {}, manifest), manifest)
    assert keys == ["MODEL_NAME", "WORKER_API_KEY"]
    assert all(preview[key] == actual[key] for key in keys)
    assert preview["MODEL_NAME"] == "editor"


def test_case_preflight_matches_path_prefix_and_propagates_setup_command(lab, monkeypatch):
    _, core, root = lab
    entry = {
        "path": "examples/swebench",
        "readiness_tier": "container_image",
        "preflight_probes": [
            {"kind": "binary", "name": "node"},
            {"kind": "binary", "name": "npu-smi"},
            {"kind": "python_module", "module": "missing_test_pkg_xyz"},
        ],
        "setup_command": "docker info && corsi example fetch swebench",
    }
    monkeypatch.setattr(core, "_official_cases", lambda _: {"examples": {"swebench": entry}})
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: None)
    monkeypatch.setattr(
        core,
        "example_preflight",
        lambda *args, **kwargs: {
            "readiness_tier": "container_image",
            "checks": [
                {"id": "probe.binary.node", "status": "fail", "required": True, "reason": "no node", "evidence": {}},
                {
                    "id": "probe.binary.npu-smi",
                    "status": "fail",
                    "required": True,
                    "reason": "Required binary not found on PATH: npu-smi",
                    "evidence": {"binary": "npu-smi"},
                },
                {
                    "id": "probe.python_module.missing_test_pkg_xyz",
                    "status": "fail",
                    "required": True,
                    "reason": "missing",
                    "evidence": {"module": "missing_test_pkg_xyz"},
                },
            ],
            "missing_setup_hint": "docker info && corsi example fetch swebench",
        },
    )
    row = dict(path="examples/swebench/jiuwenswarm-baseline-smoke.yaml", backend="jiuwenswarm", benchmark="swebench")
    check = core.case_preflight(root, [row], {})[0]["preflight"]
    assert check["setup_command"] == "docker info && corsi example fetch swebench"
    assert any("pip install 'corsi[games]'" in issue and "CORSI_NODE" in issue for issue in check["issues"])
    assert "缺少必需命令：npu-smi" in check["issues"]
    assert any("missing_test_pkg_xyz" in issue for issue in check["issues"])


def test_host_swebench_launch_defaults_git_cache(lab, monkeypatch):
    from corsi.lab.harnesses import Registry
    from tests.support.paths import PROJECT

    _, core, root = lab
    monkeypatch.delenv("CORSI_GIT_WORKSPACE_ARTIFACTS", raising=False)
    monkeypatch.delenv("CORSI_SWEBENCH_WORKSPACE_ARTIFACTS", raising=False)
    registry = Registry(root, core, lambda _: None)
    template = PROJECT / "examples/swebench/jiuwenswarm-component-smoke.yaml"
    (root / "recipe.yaml").write_bytes(template.read_bytes())
    monkeypatch.setattr(registry, "validate_experiment", lambda config: None)
    launched = []
    monkeypatch.setattr(core, "launch_pipeline", lambda *args, env: launched.append(env))
    token = core.models.registry.set(registry)
    try:
        request = dict(experiment="recipe.yaml", run_name="trial", steps=["prepare"], dry_run=False, confirm=True)
        result = core.start_run(root, request)
        cache = root / "local_runs/.rsi_lab/git-workspaces"
        assert cache.is_dir() and result["job"]["git_workspace_store"] == str(cache)
        assert launched[0]["CORSI_GIT_WORKSPACE_ARTIFACTS"] == str(cache)
        monkeypatch.setenv("CORSI_SWEBENCH_WORKSPACE_ARTIFACTS", str(root))
        core.start_run(root, dict(request, run_name="legacy"))
        assert "CORSI_GIT_WORKSPACE_ARTIFACTS" not in launched[1]
        assert launched[1]["CORSI_SWEBENCH_WORKSPACE_ARTIFACTS"] == str(root)
    finally:
        core.models.registry.reset(token)


def test_old_model_file_is_only_used_by_explicit_reference(lab):
    from corsi.lab.acp_planner import AcpPlannerDriver, PlanningError

    _, core, root = lab
    legacy = core.models.directory(root) / "model.env"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("OPENAI_API_KEY=old\nOPENAI_BASE_URL=http://localhost\nMODEL_NAME=old\n", encoding="utf-8")
    driver = AcpPlannerDriver(root, core)
    row = dict(path="example", backend="liteagent")
    assert core.case_preflight(root, [row], {})[0]["preflight"]["needs_connection"]
    assert core.resolve_env_file(root) is None
    assert core.resolve_env_file(root, {"env_file": str(legacy)}) == legacy
    assert not core.models.settings_view(root, core.read_settings(root))["profiles"]
    with pytest.raises(PlanningError, match="尚未配置模型"):
        driver._resolve_model_env("liteagent", "", {})
    core.save_model_env(root, dict(api_key="new", base_url="http://127.0.0.1:1", model="local"))
    assert driver._resolve_model_env("liteagent", "", {})["OPENAI_API_KEY"] == "new"
    assert not core.case_preflight(root, [row], {})[0]["preflight"]["needs_connection"]
    assert core.resolve_env_file(root) != legacy
    assert "OPENAI_API_KEY=old" in legacy.read_text(encoding="utf-8")


def test_fallback_preflight_entry_covers_all_probes_and_runnable(lab, monkeypatch):
    import sys

    _, core, root = lab
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: None)
    entry = {
        "path": "examples/demo",
        "readiness_tier": "container_image",
        "default_execution_mode": "container",
        "supported_platforms": ["linux"],
        "runtime_image": "demo-runtime:local",
        "notices": ["需要本地镜像"],
        "preflight_probes": [
            {"kind": "docker_image", "arch_images": {"arm64": "py@sha256:a", "amd64": "py@sha256:b"}},
            {"kind": "file_exists", "path": "examples/demo/data.bin"},
            {"kind": "env_path_exists", "var": "DEMO_TOOL", "path_kind": "file"},
            {"kind": "harness_ready", "harness": "jiuwenswarm"},
        ],
        "setup_command": "build demo",
    }
    res = core._fallback_preflight_entry("demo", entry, root=root, env={"PATH": ""})
    assert res["runnable"] is False
    assert res["example_id"] == "demo"
    assert res["notices"] == ["需要本地镜像"]
    assert res["missing_setup_hint"] == "build demo"
    ids = {item["id"]: item["status"] for item in res["checks"]}
    assert ids["probe.docker_image.demo-runtime:local"] == "fail"
    assert ids["probe.file_exists.examples/demo/data.bin"] == "fail"
    assert ids["probe.env_path_exists.DEMO_TOOL"] == "fail"
    assert ids["probe.harness_ready.jiuwenswarm"] == "fail"

    issues = core._example_issues(res)
    assert any("demo-runtime:local" in msg for msg in issues)
    assert any("examples/demo/data.bin" in msg for msg in issues)
    assert any("DEMO_TOOL" in msg for msg in issues)
    assert any("jiuwenswarm" in msg for msg in issues)

    # Platform mismatch and reference_only both mark runnable=False.
    monkeypatch.setattr(sys, "platform", "darwin")
    ref_entry = {
        "supported_platforms": ["linux"],
        "runnable_mode": "reference_only",
        "preflight_probes": [],
    }
    ref_res = core._fallback_preflight_entry("ref", ref_entry, root=root, env={})
    assert ref_res["runnable"] is False
    ref_issues = core._example_issues(ref_res)
    assert any("不受支持" in msg for msg in ref_issues)
    assert any("参考示例" in msg for msg in ref_issues)


def test_case_preflight_matches_workspace_and_variant_recipes_by_prefix(lab, monkeypatch):
    _, core, root = lab
    entries = {
        "mbpp": {
            "path": "examples/mbpp",
            "recipe": "examples/mbpp/liteagent.yaml",
            "readiness_tier": "container_image",
            "preflight_probes": [{"kind": "docker_image", "image": "mbpp:local"}],
        },
        "swarm_rsi": {
            "path": "examples/swarm_rsi",
            "readiness_tier": "container_image",
            "preflight_probes": [{"kind": "harness_ready", "harness": "jiuwenswarm"}],
            "notices": ["需要 JiuwenSwarm"],
        },
        "mind2web": {
            "path": "examples/mind2web",
            "recipe": "examples/mind2web/recipe.yaml",
            "readiness_tier": "zero_container",
            "preflight_probes": [{"kind": "file_exists", "path": ".cache/mind2web/train_10.json"}],
        },
    }
    monkeypatch.setattr(core, "_official_cases", lambda _: {"examples": entries})
    monkeypatch.setattr(core, "_example_source", lambda _: root)
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: "")
    monkeypatch.setattr(
        core,
        "example_preflight",
        lambda r, example_id, mode=None, **kwargs: {
            "readiness_tier": entries[example_id]["readiness_tier"],
            "checks": [
                {
                    "id": f"probe.file_exists.{example_id}",
                    "status": "fail",
                    "required": True,
                    "reason": f"missing {example_id}",
                    "evidence": {"path": example_id},
                }
            ],
            "notices": entries[example_id].get("notices") or [],
            "missing_setup_hint": f"setup {example_id}",
        },
    )
    rows = [
        {"path": "examples/mbpp/liteagent-full.yaml", "backend": "liteagent", "benchmark": "mbpp"},
        {"path": "examples/swarm_rsi/jiuwenswarm-session-team-baseline-smoke.yaml", "backend": "jiuwenswarm"},
        {"path": "examples/mind2web/recipe.yaml", "benchmark": "mind2web"},
    ]
    checked = core.case_preflight(root, rows, {})
    assert all("preflight" in row for row in checked)
    assert checked[0]["preflight"]["setup_command"] == "setup mbpp"
    assert checked[1]["preflight"]["notices"] == ["需要 JiuwenSwarm"]
    assert checked[2]["preflight"]["setup_command"] == "setup mind2web"
    assert checked[2]["preflight"]["docker_required"] is False
