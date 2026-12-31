# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for catalog 4-tier readiness metadata and read-only preflight_example."""

from __future__ import annotations

import shutil
import subprocess
import sys

import pytest
import yaml

from corsi.application import doctor
from corsi.application.catalog.catalog import (
    READINESS_TIERS,
    get_example,
    list_examples,
    list_examples_with_tiers,
)
from scripts.release_preflight import validate_catalog_examples
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit

VALID_EXECUTION_MODES = frozenset({"os_light", "container", "specialized_hw"})
VALID_PROBE_KINDS = frozenset(
    {"python_version", "binary", "python_module", "env", "env_path_exists", "file_exists", "docker_image", "harness_ready"}
)


def test_catalog_entries_have_valid_tier_metadata():
    entries = list_examples_with_tiers(root=PROJECT)
    assert len(entries) >= 31
    names = {item["name"] for item in entries}
    for expected in (
        "configured_judge",
        "humanevalplus_judge",
        "mind2web",
        "ppteval",
        "target_bridge",
        "webarena_verified",
    ):
        assert expected in names

    assert {item["name"] for item in list_examples(maturity="GA", root=PROJECT)} == {
        "hello_world",
        "searchqa",
        "aime",
        "workspace_quickstart",
    }

    for entry in entries:
        assert entry["readiness_tier"] in READINESS_TIERS, entry["name"]
        assert entry["default_execution_mode"] in VALID_EXECUTION_MODES, entry["name"]
        platforms = entry["supported_platforms"]
        assert isinstance(platforms, list) and platforms, entry["name"]
        assert isinstance(entry["smoke_profile"], str) and entry["smoke_profile"], entry["name"]
        probes = entry["preflight_probes"]
        assert isinstance(probes, list) and probes, entry["name"]
        for probe in probes:
            assert isinstance(probe, dict), entry["name"]
            assert probe.get("kind") in VALID_PROBE_KINDS, (entry["name"], probe)


def test_list_examples_with_tiers_filters_and_validation():
    zero_names = {item["name"] for item in list_examples_with_tiers(readiness_tier="zero_container", root=PROJECT)}
    assert {
        "hello_world",
        "searchqa",
        "aime",
        "gpqa",
        "workspace_quickstart",
        "artifact_harness_coevolution",
        "kitchen_coop",
        "tank_arena",
        "tetris_group",
        "werewolf_arena",
    }.issubset(zero_names)

    sheet = get_example("spreadsheetbench", root=PROJECT)
    assert sheet["readiness_tier"] == "container_image"
    assert sheet["default_execution_mode"] == "container"

    with pytest.raises(ValueError, match="Unknown readiness_tier"):
        list_examples_with_tiers(readiness_tier="invalid_tier", root=PROJECT)


def test_workbuddy_office_preflight_requires_docker(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "docker" else "/usr/bin/" + name)
    result = doctor.preflight_example("workbuddy_office", root=PROJECT, env={})
    assert result["readiness_tier"] == "container_image"
    assert result["execution_mode"] == "container"
    assert not result["runnable"]
    assert any(check["id"] == "probe.binary.docker" and check["status"] == "fail" for check in result["checks"])
    assert "workbuddy-office-agent:local" in result["missing_setup_hint"]


def test_game_probe_and_engine_share_node_without_mutating_host_path(monkeypatch, tmp_path):
    import os

    from corsi.substrate.process import node_runtime

    def executable(directory):
        binary = tmp_path / directory / "node"
        binary.parent.mkdir()
        binary.write_text("#!/bin/sh\necho v22.13.0\n", encoding="utf-8")
        binary.chmod(0o755)
        return binary

    system, wheel, override = (executable(name) for name in ("system", "wheel", "override"))
    monkeypatch.setenv("PATH", str(system.parent))
    monkeypatch.delenv("CORSI_NODE", raising=False)
    monkeypatch.setattr(node_runtime, "_installed_node", lambda: wheel)
    filtered = {"PATH": str(system.parent), "LANG": "C"}
    # Remove the selected runtime and check fallback in the same environment.
    for expected in (wheel, override, system):  # test-lint: allow-loop
        if expected == override:
            monkeypatch.setenv("CORSI_NODE", str(override))
        if expected == system:
            monkeypatch.delenv("CORSI_NODE")
            wheel.unlink()
        result = doctor.preflight_example("tank_arena", root=PROJECT)
        check = next(c for c in result["checks"] if c["id"] == "probe.binary.node")
        env = node_runtime.game_environment(filtered)
        assert check["status"] == "pass"
        assert check["evidence"]["path"] == shutil.which("node", path=env["PATH"]) == str(expected)
        assert filtered["PATH"] == os.environ["PATH"] == str(system.parent)
        assert set(env) == set(filtered)

    system.unlink()
    missing_node = doctor.preflight_example("tank_arena", root=PROJECT)
    assert not missing_node["runnable"]
    node_check = next(c for c in missing_node["checks"] if c["id"] == "probe.binary.node")
    assert "corsi[games]" in node_check["reason"]
    assert "CORSI_NODE" in node_check["reason"]
    with pytest.raises(FileNotFoundError, match=r"corsi\[games\]"):
        node_runtime.game_environment(filtered)


def test_preflight_example_workspace_quickstart_without_docker(monkeypatch):
    def _no_docker(name):
        if name == "docker":
            return None
        return "/usr/bin/" + name

    def _forbid_subprocess(*args, **kwargs):
        raise AssertionError("preflight_example must not invoke subprocess for zero_container examples")

    monkeypatch.setattr(shutil, "which", _no_docker)
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    result = doctor.preflight_example("workspace_quickstart", root=PROJECT, env={})
    assert result["schema_version"] == 1
    assert result["operation"] == "preflight_example"
    assert result["example_id"] == "workspace_quickstart"
    assert result["readiness_tier"] == "zero_container"
    assert result["default_execution_mode"] == "os_light"
    assert result["runnable"] is True
    assert result["missing_setup_hint"] is None


def test_preflight_example_reports_missing_probes_read_only(tmp_path, monkeypatch):
    catalog_dir = tmp_path / "corsi" / "application" / "catalog"
    catalog_dir.mkdir(parents=True)
    catalog_doc = {
        "schema_version": 1,
        "examples": {
            "missing_bin": {
                "name": "missing_bin",
                "readiness_tier": "zero_container",
                "default_execution_mode": "os_light",
                "supported_platforms": ["linux", "darwin"],
                "smoke_profile": "offline_smoke",
                "preflight_probes": [
                    {"kind": "binary", "name": "definitely_missing_corsi_bin"},
                ],
                "setup_command": "install missing bin",
            },
            "missing_mod_and_env": {
                "name": "missing_mod_and_env",
                "readiness_tier": "local_venv",
                "default_execution_mode": "os_light",
                "supported_platforms": ["linux", "darwin"],
                "smoke_profile": "recipe_smoke",
                "preflight_probes": [
                    {"kind": "python_module", "module": "definitely_missing_corsi_module"},
                    {"kind": "env", "var": "REQUIRED_CORSI_TEST_ENV"},
                    {"kind": "file_exists", "path": "missing/venv/bin/python"},
                ],
                "setup_command": "create venv and export REQUIRED_CORSI_TEST_ENV",
            },
        },
    }
    (catalog_dir / "catalog.yaml").write_text(yaml.safe_dump(catalog_doc), encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "linux")

    res_bin = doctor.preflight_example("missing_bin", root=tmp_path, env={})
    assert res_bin["runnable"] is False
    assert res_bin["missing_setup_hint"] == "install missing bin"
    assert any(c["id"] == "probe.binary.definitely_missing_corsi_bin" and c["status"] == "fail" for c in res_bin["checks"])

    res_mod = doctor.preflight_example("missing_mod_and_env", root=tmp_path, env={})
    assert res_mod["runnable"] is False
    assert res_mod["missing_setup_hint"] == "create venv and export REQUIRED_CORSI_TEST_ENV"
    statuses = {c["id"]: c["status"] for c in res_mod["checks"]}
    assert statuses["probe.python_module.definitely_missing_corsi_module"] == "fail"
    assert statuses["probe.env.REQUIRED_CORSI_TEST_ENV"] == "fail"
    assert statuses["probe.file_exists.missing/venv/bin/python"] == "fail"


def test_preflight_example_container_checks_docker_daemon(tmp_path, monkeypatch):
    catalog_dir = tmp_path / "corsi" / "application" / "catalog"
    catalog_dir.mkdir(parents=True)
    catalog_doc = {
        "schema_version": 1,
        "examples": {
            "container_case": {
                "name": "container_case",
                "readiness_tier": "container_image",
                "default_execution_mode": "container",
                "supported_platforms": ["linux", "darwin"],
                "smoke_profile": "container_smoke",
                "preflight_probes": [{"kind": "binary", "name": "docker"}],
                "setup_command": "start docker daemon",
            },
        },
    }
    (catalog_dir / "catalog.yaml").write_text(yaml.safe_dump(catalog_doc), encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name, path=None: "/usr/bin/docker" if name == "docker" else None)

    calls = []

    class _FakeCompleted:
        def __init__(self, returncode, stdout):
            self.returncode = returncode
            self.stdout = stdout

    def _fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("timeout")))
        return _FakeCompleted(0, "27.1.1\n")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    ok = doctor.preflight_example("container_case", root=tmp_path, env={})
    assert ok["runnable"] is True
    assert calls == [(["/usr/bin/docker", "info", "--format", "{{.ServerVersion}}"], 5)]

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: _FakeCompleted(1, ""))
    bad = doctor.preflight_example("container_case", root=tmp_path, env={})
    assert bad["runnable"] is False
    assert bad["missing_setup_hint"] == "start docker daemon"


def test_preflight_example_platform_mismatch(tmp_path, monkeypatch):
    catalog_dir = tmp_path / "corsi" / "application" / "catalog"
    catalog_dir.mkdir(parents=True)
    catalog_doc = {
        "schema_version": 1,
        "examples": {
            "linux_only": {
                "name": "linux_only",
                "readiness_tier": "specialized_hw",
                "default_execution_mode": "specialized_hw",
                "supported_platforms": ["linux"],
                "smoke_profile": "hardware_only",
                "preflight_probes": [{"kind": "python_version", "min_version": "3.11"}],
                "setup_command": "run on linux host",
            },
        },
    }
    (catalog_dir / "catalog.yaml").write_text(yaml.safe_dump(catalog_doc), encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "darwin")
    res = doctor.preflight_example("linux_only", root=tmp_path, env={})
    assert res["runnable"] is False
    assert res["missing_setup_hint"] == "run on linux host"
    assert any(c["id"] == "platform" and c["status"] == "fail" for c in res["checks"])


def test_validate_catalog_examples_covers_all_fetch_entries():
    checked = validate_catalog_examples(root=PROJECT)
    all_fetch = {item["name"] for item in list_examples(distribution="fetch", root=PROJECT)}
    assert set(checked) == all_fetch


@pytest.mark.parametrize("game", ["kitchen_coop", "tank_arena", "tetris_group", "werewolf_arena"])
def test_game_manifests_use_os_light_without_runtime_images(game):
    manifest_path = PROJECT / "examples" / game / "rsi-lab-artifact.yaml"
    doc = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert doc.get("execution_mode") == "os_light", game
    assert "runtime_image" not in doc, game
    assert "runtime_python" not in doc, game
    if game in ("kitchen_coop", "tank_arena", "tetris_group"):
        assert doc.get("runtime_limits") == {"memory": "6g", "cpus": 4, "pids": 1024}, game


def test_catalog_accuracy_for_gpqa_tau_webarena_alfworld_java_mind2web_and_hello(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "docker" else "/usr/bin/" + name)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected subprocess call")),
    )

    hello = get_example("hello_world", root=PROJECT)
    assert "container" not in hello["summary"].lower()
    assert any(p.get("kind") == "env" and p.get("var") == "OPENAI_API_KEY" for p in hello["preflight_probes"])

    gpqa = doctor.preflight_example("gpqa", root=PROJECT, env={})
    assert gpqa["readiness_tier"] == "zero_container"
    assert gpqa["default_execution_mode"] == "os_light"
    assert gpqa["runnable"] is True
    assert not any(c["id"] == "probe.binary.docker" for c in gpqa["checks"])

    tau = doctor.preflight_example("tau_bench", root=PROJECT, env={})
    assert tau["runnable"] is False
    assert any(c["id"] == "probe.env_path_exists.TAU_TEST_PYTHON" and c["status"] == "fail" for c in tau["checks"])
    tau_bad = doctor.preflight_example("tau_bench", root=PROJECT, env={"TAU_TEST_PYTHON": str(tmp_path / "missing-py")})
    assert tau_bad["runnable"] is False
    tau_py = tmp_path / "tau-python"
    tau_py.write_text("", encoding="utf-8")
    tau_ready = doctor.preflight_example("tau_bench", root=PROJECT, env={"TAU_TEST_PYTHON": str(tau_py)})
    assert tau_ready["runnable"] is True

    expected_files = {
        "webarena_verified": ".venvs/webarena/bin/python",
        "alfworld": "examples/alfworld/.venvs/games.zip",
        "deep_agent_java_rsi": "examples/deep_agent_java_rsi/target/deep-agent-rsi-0.1.0.jar",
        "mind2web": ".cache/mind2web/train_10.json",
    }
    for example_id, rel_path in expected_files.items():
        entry = get_example(example_id, root=PROJECT)
        assert any(p.get("kind") == "file_exists" and p.get("path") == rel_path for p in entry["preflight_probes"]), (
            example_id,
            rel_path,
        )
        res = doctor.preflight_example(example_id, root=tmp_path, env={})
        assert res["runnable"] is False
        assert any(c["id"] == f"probe.file_exists.{rel_path}" and c["status"] == "fail" for c in res["checks"])

    werewolf_default = get_example("werewolf_arena", root=PROJECT)
    assert werewolf_default["recipe"] == "examples/werewolf_arena/recipe-local.yaml"
    assert werewolf_default["default_execution_mode"] == "os_light"
    assert werewolf_default["execution_modes"]["os_light"]["recipe"] == "examples/werewolf_arena/recipe-local.yaml"
    assert (
        werewolf_default["execution_modes"]["container"]["recipe"]
        == "examples/werewolf_arena/recipe-container.yaml"
    )
    assert werewolf_default["execution_modes"]["container"]["readiness_tier"] == "container_image"
    assert (
        werewolf_default["execution_modes"]["container"]["dockerfile"]
        == "examples/werewolf_arena/docker/Dockerfile"
    )
    with pytest.raises(ValueError, match="Unknown official example"):
        get_example("werewolf_arena_three_backends", root=PROJECT)

    container_pf = doctor.preflight_example("tank_arena", execution_mode="container", root=PROJECT, env={})
    assert container_pf["execution_mode"] == "container"
    assert container_pf["default_execution_mode"] == "os_light"
    assert container_pf["readiness_tier"] == "container_image"
    assert set(container_pf["available_execution_modes"]) == {"os_light", "container"}
    assert any(c["id"] == "example.dockerfile" and c["status"] == "pass" for c in container_pf["checks"])
    with pytest.raises(ValueError, match="Unknown execution_mode"):
        doctor.preflight_example("tank_arena", execution_mode="bogus", root=PROJECT, env={})


def test_doctor_malformed_min_version_fails_and_file_exists_uses_cwd(tmp_path, monkeypatch):
    catalog_dir = tmp_path / "corsi" / "application" / "catalog"
    catalog_dir.mkdir(parents=True)
    catalog_doc = {
        "schema_version": 1,
        "examples": {
            "bad_version": {
                "name": "bad_version",
                "readiness_tier": "zero_container",
                "default_execution_mode": "os_light",
                "supported_platforms": ["linux", "darwin"],
                "smoke_profile": "offline_smoke",
                "preflight_probes": [{"kind": "python_version", "min_version": "3.x.1"}],
                "setup_command": "fix min_version",
            },
            "cwd_file": {
                "name": "cwd_file",
                "readiness_tier": "zero_container",
                "default_execution_mode": "os_light",
                "supported_platforms": ["linux", "darwin"],
                "smoke_profile": "offline_smoke",
                "preflight_probes": [{"kind": "file_exists", "path": "local-marker.txt"}],
                "setup_command": "create local-marker.txt",
            },
        },
    }
    (catalog_dir / "catalog.yaml").write_text(yaml.safe_dump(catalog_doc), encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "linux")

    bad_ver = doctor.preflight_example("bad_version", root=tmp_path, env={})
    assert bad_ver["runnable"] is False
    assert any(c["id"] == "probe.python_version.3.x.1" and c["status"] == "fail" for c in bad_ver["checks"])

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "preflight_example", doctor.preflight_example)
    from corsi.application.catalog import catalog as catalog_mod

    monkeypatch.setattr(catalog_mod, "get_example", lambda name, root=None: catalog_doc["examples"][name])
    missing_cwd = doctor.preflight_example("cwd_file", root=None, env={})
    assert missing_cwd["runnable"] is False
    assert any(c["id"] == "probe.file_exists.local-marker.txt" and c["status"] == "fail" for c in missing_cwd["checks"])

    (tmp_path / "local-marker.txt").write_text("ok", encoding="utf-8")
    present_cwd = doctor.preflight_example("cwd_file", root=None, env={})
    assert present_cwd["runnable"] is True
    assert any(c["id"] == "probe.file_exists.local-marker.txt" and c["status"] == "pass" for c in present_cwd["checks"])


def test_private_artifact_supports_uid_base_none_and_rejects_low_int(tmp_path):
    from corsi.contracts.models import DiagnosisReport
    from corsi.orchestration.operator.optimize import private_artifact

    base_config = {
        "history_directory": "history",
        "agent": {
            "backend": "command",
            "command": sys.executable,
            "args": ["-c", "pass", "--prompt-file", "{prompt_file}"],
        },
    }
    normalized = private_artifact.PrivateArtifactAgent.normalize_config(
        {**base_config, "uid_base": None},
        base_dir=tmp_path,
    )
    assert normalized["uid_base"] is None

    with pytest.raises(ValueError, match=">=20000"):
        private_artifact.PrivateArtifactAgent.normalize_config(
            {**base_config, "uid_base": 19999},
            base_dir=tmp_path,
        )

    captured = {}

    def _fake_optimize(self, view, diagnosis, ctx, **kwargs):
        captured["private_uid"] = self.private_uid
        captured["args"] = list(self.config["agent"]["args"])
        state = tmp_path / "exec" / "state"
        state.mkdir(parents=True)
        self.history_prompt(ctx, state)
        captured["history_mode"] = (state.parent / "history").stat().st_mode & 0o777

    from dataclasses import dataclass

    @dataclass(frozen=True)
    class _FakeCtx:
        config: dict
        call_id: str

    class _FakeCandidate:
        parent_id = "p0"

        def __init__(self, files):
            self.files = dict(files)

        def list_paths(self):
            return tuple(self.files)

        def access(self, path):
            return "editable" if path.startswith("agents/r1/") else "readonly"

        def read_bytes(self, path):
            return self.files[path]

        def write_bytes(self, path, data):
            self.files[path] = data

        def delete(self, path):
            del self.files[path]

    candidate = _FakeCandidate(
        {
            "context/task.json": b'{"objective":"test","agents":[{"id":"r1","editable":["agents/r1/**"],"objective":"win"}]}',
            "agents/r1/policy.js": b"export function act(){}",
        }
    )
    agent = private_artifact.PrivateArtifactAgent(**normalized)
    orig_optimize = private_artifact.AgenticMutator.optimize
    orig_roles = private_artifact.roles
    private_artifact.AgenticMutator.optimize = _fake_optimize
    private_artifact.roles = lambda files, num_agents, access=None: [
        {"id": "r1", "editable": ["agents/r1/**"], "objective": "win"}
    ]
    try:
        agent.optimize(
            candidate,
            DiagnosisReport("p0", "{}"),
            _FakeCtx(config={"agent_id": "r1", "run_id": "run1", "num_agents": 1}, call_id="c:1"),
        )
    finally:
        private_artifact.AgenticMutator.optimize = orig_optimize
        private_artifact.roles = orig_roles

    assert captured["private_uid"] is None
    assert "--uid" not in captured["args"]
    assert captured["history_mode"] == 0o755
    # Verify non-root cleanup of history succeeds without chmod errors.
    shutil.rmtree(tmp_path / "exec")


def test_werewolf_local_recipe_validates_without_retired_backends_or_tmp_pool():
    recipe_path = PROJECT / "examples" / "werewolf_arena" / "recipe-local.yaml"
    raw = recipe_path.read_text(encoding="utf-8")
    assert "/tmp/werewolf-rollout-resources" not in raw
    doc = yaml.safe_load(raw)
    assert doc["target"]["adapter"]["config"]["resource_directory"] is None
    role_agents = doc["orchestrator"]["operators"]["optimize"]["config"]["role_agents"]
    assert len(role_agents) == 6
    for role_id, agent_cfg in role_agents.items():
        args = agent_cfg["args"]
        idx = args.index("--backend")
        assert args[idx + 1] == "liteagent", role_id
        assert "jiuwenswarm" not in args, role_id
        assert "codex" not in args, role_id
        assert "--resource-directory" not in args, role_id

    from corsi.kernel.recipe import normalize_recipe

    normalize_recipe(doc, base_dir=recipe_path.parent, components=False)

    manifest = yaml.safe_load((PROJECT / "examples" / "werewolf_arena" / "rsi-lab-artifact.yaml").read_text("utf-8"))
    assert manifest["recipe"] == "recipe-local.yaml"
    assert manifest["execution_mode"] == "os_light"
    assert manifest["default_execution_mode"] == "os_light"
    assert manifest["execution_modes"]["container"]["recipe"] == "recipe-container.yaml"
    assert manifest["execution_modes"]["container"]["dockerfile"] == "docker/Dockerfile"
    assert manifest["run_paths"]["target.adapter.config.resource_directory"] == "rollout-resources"


def test_chain3_fixes_native_edit_werewolf_probe_fetch_and_doctor(tmp_path, monkeypatch, capsys):
    import asyncio
    import io
    import json
    import sys

    from corsi.adapters.benchmark.games.werewolf.context.tools import probe as werewolf_probe
    from corsi.adapters.target.games.werewolf import WerewolfGame
    from corsi.adapters.worker.agentic.cli import launch, normalize_agent
    from corsi.adapters.worker.native_edit import _liteagent_editable_paths, _parse_probe_env
    from corsi.application.catalog.fetch import fetch_example
    from corsi.cli.main import main as cli_main
    from corsi.harness.liteagent.resources.tools.files import TaskFiles
    from corsi.orchestration.operator.optimize.private_artifact import PrivateArtifactAgent

    # 1. native_edit glob editable_paths works with LiteAgent TaskFiles.write_file.
    ws = tmp_path / "ws"
    (ws / "agents" / "hunter").mkdir(parents=True)
    (ws / "agents" / "hunter" / "policy.js").write_text("old", encoding="utf-8")
    spec = _liteagent_editable_paths(["agents/hunter/**"])
    assert isinstance(spec, dict)
    tf = TaskFiles(ws, spec)
    asyncio.run(tf.write_file({"path": "agents/hunter/policy.js", "content": "new"}, None))
    assert (ws / "agents" / "hunter" / "policy.js").read_text(encoding="utf-8") == "new"
    assert _parse_probe_env(["CORSI_WEREWOLF_BACKEND_OVERRIDE=liteagent"]) == {
        "CORSI_WEREWOLF_BACKEND_OVERRIDE": "liteagent"
    }
    with pytest.raises(ValueError, match="credential"):
        _parse_probe_env(["CORSI_MODEL_API_KEY=secret"])

    # 2. Werewolf probe.py propagates CORSI_WEREWOLF_BACKEND_OVERRIDE.
    seen_payloads = []
    probe_ws = tmp_path / "probe_ws"
    (probe_ws / "context").mkdir(parents=True)
    (probe_ws / "context" / "runtime.json").write_text(
        json.dumps({"decision_seconds": 5, "game_seconds": 10}),
        encoding="utf-8",
    )
    replay_path = probe_ws / "replay.json"
    replay_path.write_text(
        json.dumps({"seed": 1, "lineup": [], "winner": "good", "reason": "ok", "roles": ["good"] * 6, "events": []}),
        encoding="utf-8",
    )

    async def fake_match(payload):
        seen_payloads.append(payload)
        return {
            "replay": str(replay_path),
            "metrics": {},
            "development_metrics": {"jiuwenswarm-evidence.development_score": 1.0},
        }

    monkeypatch.chdir(probe_ws)
    monkeypatch.setenv("CORSI_ACTIVE_AGENT", "jiuwenswarm-evidence")
    monkeypatch.setenv("CORSI_WEREWOLF_BACKEND_OVERRIDE", "liteagent")
    monkeypatch.setattr(werewolf_probe, "match", fake_match)
    werewolf_probe.main(io.StringIO())
    assert seen_payloads and seen_payloads[0]["backend_override"] == "liteagent"

    # 3. WerewolfGame.finish validates lineup backends match backend_override.
    from corsi.adapters.benchmark.games.werewolf.benchmark import METRICS
    from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES
    from corsi.adapters.benchmark.games.werewolf.context.game.harness import digest, dumps, load

    order = [lane["id"] for lane in LANES]
    products = {name: load(PROJECT / "examples/werewolf_arena/seed/agents" / name) for name in order}
    roster = [{"id": name, "source": dumps(products[name])} for name in order]
    req = {
        "mode": "preview",
        "backend_override": "liteagent",
        "development": False,
        "group": {"seed": 7, "order": order},
        "roster": roster,
    }
    bad_record = {
        "seed": 7,
        "products": {name: digest(products[name]) for name in order},
        "lineup": [{"id": lane["id"], "backend": lane["backend"]} for lane in LANES],
        "evaluation_kind": "formal",
        "player_calls": 0,
        "events": [],
    }
    with pytest.raises(ValueError, match="identity mismatch"):
        WerewolfGame.finish(
            {
                "metrics": dict.fromkeys(METRICS, 0.0),
                "mode": "preview",
                "evaluation_kind": "formal",
                "identity": bad_record,
            },
            req,
            tmp_path,
        )

    # 4. PrivateArtifactAgent.session_service returns None when configured null.
    agent_op = PrivateArtifactAgent.__new__(PrivateArtifactAgent)
    agent_op.config = {"session_service": None}
    assert agent_op.session_service(ws, tmp_path, None, None) is None

    # 5. agentic/cli.py supports {python} placeholder in command.
    prompt_file = tmp_path / "p.txt"
    prompt_file.write_text("hi", encoding="utf-8")
    norm = normalize_agent(
        {"backend": "command", "command": "{python}", "args": ["-c", "print(1)", "{prompt_file}"]}
    )
    launched = launch(norm, ws, tmp_path, prompt_file, "sid")
    assert launched["argv"][0] == sys.executable

    # 6. fetch_example rejects local-only entries; CLI --distribution local works.
    local_catalog = {
        "schema_version": 1,
        "examples": {
            "local_only_demo": {
                "name": "local_only_demo",
                "title": "Local Demo",
                "distribution": "local",
                "path": "examples/local_only_demo",
            }
        },
    }
    monkeypatch.setattr("corsi.application.catalog.fetch.get_example", lambda name, root=None: local_catalog["examples"][name])
    with pytest.raises(ValueError, match="local-only"):
        fetch_example("local_only_demo", dest=tmp_path / "dest")
    assert cli_main(["example", "list", "--distribution", "local", "--format", "json"]) == 0
    local_out = json.loads(capsys.readouterr().out)
    assert isinstance(local_out["examples"], list)

    # 7. doctor._parse_version_tuple rejects non-ASCII digits and pads unequal tuples.
    assert doctor._parse_version_tuple("٣.11") is None
    assert doctor._parse_version_tuple("3.11") == (3, 11)
    assert doctor._evaluate_probe(
        {"kind": "python_version", "min_version": f"{sys.version_info[0]}.{sys.version_info[1]}"},
        base=tmp_path,
        readiness_tier="zero_container",
        active_env={},
    )["status"] == "pass"


def test_private_artifact_state_file_handles_symlinked_parent_and_archives_native_worker(tmp_path):
    import json
    from types import SimpleNamespace

    from corsi.orchestration.operator.optimize.private_artifact import PrivateArtifactAgent

    # Simulate macOS /var -> /private/var symlink above state root.
    real_root = tmp_path / "real_root"
    real_root.mkdir()
    link_root = tmp_path / "link_root"
    link_root.symlink_to(real_root)
    state = link_root / "state"
    state.mkdir()
    worker_file = state / "native-worker.json"
    worker_payload = {
        "backend": "liteagent",
        "delivery": "current_files",
        "stopped": True,
        "turns": [
            {
                "status": "completed",
                "error": None,
                "usage": {
                    "model_calls": [
                        {"usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}},
                        {"usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100}},
                    ]
                },
            }
        ],
    }
    worker_file.write_text(json.dumps(worker_payload), encoding="utf-8")
    (state / "TASK.md").write_text("task", encoding="utf-8")
    log = state / "agent.log"
    log.write_text("log", encoding="utf-8")

    # Symlink above anchor is allowed; symlinks inside anchor or on file are rejected.
    assert PrivateArtifactAgent.state_file(worker_file, state) is True
    inner_dir = state / "inner"
    inner_dir.symlink_to(real_root)
    assert PrivateArtifactAgent.state_file(inner_dir / "x.json", state) is False
    sym_file = state / "sym.json"
    sym_file.symlink_to(worker_file)
    assert PrivateArtifactAgent.state_file(sym_file, state) is False

    # archive_attempt writes native-worker.json/TASK.md/agent.log.gz and record_delivery emits native-usage.
    role_history = tmp_path / "history"
    role_history.mkdir()
    recorded = []
    agent_op = PrivateArtifactAgent.__new__(PrivateArtifactAgent)
    agent_op.role = {"id": "hunter", "editable": ["agents/hunter/**"]}
    agent_op.role_history = role_history
    agent_op.feedback = None
    agent_op.config = {"max_product_bytes": 1024 * 1024}
    ctx = SimpleNamespace(call_id="round-0:hunter", record=lambda kind, payload: recorded.append((kind, payload)))
    ws = tmp_path / "ws"
    (ws / "agents" / "hunter").mkdir(parents=True)
    (ws / "agents" / "hunter" / "policy.js").write_text("export function act(){}", encoding="utf-8")
    agent_op.record_delivery(None, {}, ws, state, log, {"status": "completed"}, ctx)

    attempt_dir = role_history / "round-0_hunter"
    assert (attempt_dir / "native-worker.json").is_file()
    assert (attempt_dir / "TASK.md").is_file()
    assert (attempt_dir / "agent.log.gz").is_file()
    assert (attempt_dir / "delivery-status.json").is_file()
    usage_events = [payload for kind, payload in recorded if kind == "native-usage"]
    assert len(usage_events) == 1
    assert usage_events[0]["input_tokens"] == 200
    assert usage_events[0]["output_tokens"] == 50
    assert usage_events[0]["total_tokens"] == 250
    assert usage_events[0]["calls"] == 2
    assert usage_events[0]["complete"] is True
    assert usage_events[0]["native_session_id"] == "round-0:hunter"


def test_game_client_stdout_only_and_native_edit_probe_mailbox(tmp_path, monkeypatch, capsys):
    import asyncio
    import json
    import sys

    from corsi.adapters.target.games import client as game_client
    from corsi.adapters.worker import native_edit

    # 1. client.py --stdout-only works without --output and defaults role from CORSI_ACTIVE_AGENT.
    root = tmp_path / "game"
    (root / "context").mkdir(parents=True)
    (root / "agents" / "hunter").mkdir(parents=True)
    (root / "agents" / "hunter" / "policy.js").write_text("policy", encoding="utf-8")
    (root / "context" / "game.json").write_text(
        json.dumps(
            {
                "players": [{"id": "hunter", "policy": "agents/hunter/policy.js"}],
                "practice": {"default_ticks": 300, "timeout_seconds": 10},
                "implementation": "unused:Game",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CORSI_ACTIVE_AGENT", "hunter")
    monkeypatch.setenv("CORSI_GAME_PROBE_MAILBOX", str(tmp_path / "mailbox"))
    monkeypatch.setattr(
        game_client,
        "practice",
        lambda source, seed, seat, ticks, timeout=180: {"complete": True, "score": 42, "decisions": [1, 2]},
    )
    monkeypatch.setattr(sys, "argv", ["probe.py", "--stdout-only"])
    game_client.main(root)
    out = capsys.readouterr().out
    assert '"score": 42' in out
    assert "decisions" not in out

    # 2. native_edit auto-wires context/probe.py --stdout-only and CORSI_GAME_PROBE_MAILBOX when probe dir exists.
    monkeypatch.delenv("CORSI_GAME_PROBE_MAILBOX", raising=False)
    ws = tmp_path / "ws"
    (ws / "context").mkdir(parents=True)
    (ws / "agents" / "hunter").mkdir(parents=True)
    (ws / "agents" / "hunter" / "policy.js").write_text("p", encoding="utf-8")
    (ws / "context" / "probe.py").write_text("print('ok')", encoding="utf-8")
    state = tmp_path / "state"
    (state / "probe").mkdir(parents=True)
    prompt_file = state / "TASK.md"
    prompt_file.write_text("improve", encoding="utf-8")

    responses = iter(['{"probe":true}', '{"done":true}'])
    captured_env = {}
    captured_argv = []

    async def fake_call_backend(*_args, **_kwargs):
        return next(responses), {"status": "completed", "error": None, "usage": {"model_calls": []}}

    async def fake_execute(self, argv, _stdin, *, cwd, env, timeout, output_limit, merge_stderr):
        captured_argv.extend(argv)
        captured_env.update(env)
        self.process = SimpleNamespace(returncode=0)
        return b'{"complete": true}', b""

    from types import SimpleNamespace

    monkeypatch.setattr(native_edit, "call_backend", fake_call_backend)
    monkeypatch.setattr(native_edit.ProcessRun, "execute", fake_execute)
    args = SimpleNamespace(
        backend="liteagent",
        workspace=ws,
        prompt_file=prompt_file,
        state_dir=state,
        agent_id="hunter",
        editable=["agents/hunter/**"],
        seconds=30.0,
        tools_file=None,
        probe_env=[],
        resource_directory=None,
        resource_slots=1,
    )
    asyncio.run(native_edit.edit(args))
    assert captured_argv[1:] == ["context/probe.py", "--stdout-only"]
    assert captured_env["CORSI_GAME_PROBE_MAILBOX"] == str(state / "probe")
    assert captured_env["CORSI_ACTIVE_AGENT"] == "hunter"


def test_native_edit_max_tokens_cli_override_and_precedence(tmp_path, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from corsi.adapters.worker import native_edit

    assert native_edit._parse_max_tokens(None) == (False, None)
    assert native_edit._parse_max_tokens("none") == (True, None)
    assert native_edit._parse_max_tokens("NULL") == (True, None)
    assert native_edit._parse_max_tokens("4096") == (True, 4096)
    with pytest.raises(ValueError, match="positive integer"):
        native_edit._parse_max_tokens("0")

    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    prompt_file = state / "TASK.md"
    prompt_file.write_text("edit", encoding="utf-8")

    seen = []

    async def fake_call(*_args, **kwargs):
        seen.append(kwargs.get("max_tokens", "<omitted>"))
        return '{"done":true}', {"status": "finished", "error": None, "usage": {"model_calls": []}}

    monkeypatch.setattr(native_edit, "call_backend", fake_call)

    def run_case(cli_max_tokens, tools_file=None):
        args = SimpleNamespace(
            backend="liteagent",
            workspace=ws,
            prompt_file=prompt_file,
            state_dir=state,
            agent_id="hunter",
            editable=["agents/hunter/**"],
            seconds=30.0,
            max_tokens=cli_max_tokens,
            tools_file=tools_file,
            probe_env=[],
            resource_directory=None,
            resource_slots=1,
        )
        asyncio.run(native_edit.edit(args))

    run_case("none")
    run_case("4096")
    (ws / "worker.json").write_text(json.dumps({"max_tokens": 2048}), encoding="utf-8")
    run_case("none", tools_file="worker.json")
    assert seen == [None, 4096, 2048]


def test_docker_image_probe_checks_kitchen_coop_and_paper_refinement(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else "/usr/bin/" + name)

    calls = []

    class _FakeCompleted:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _FakeCompleted(0, "27.1.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _FakeCompleted(1, "", "Error: No such image")
        raise AssertionError(f"Unexpected docker command: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    kitchen = doctor.preflight_example("kitchen_coop", execution_mode="container", root=PROJECT, env={})
    assert kitchen["runnable"] is False
    assert kitchen["missing_setup_hint"] == (
        "docker build -f examples/kitchen_coop/docker/Dockerfile -t corsi-kitchen-coop:local ."
    )
    assert any(
        c["id"] == "probe.docker_image.corsi-kitchen-coop:local" and c["status"] == "fail" for c in kitchen["checks"]
    )
    assert calls.count(["/usr/bin/docker", "image", "inspect", "corsi-kitchen-coop:local"]) == 1

    paper = doctor.preflight_example("paper_refinement", root=PROJECT, env={})
    assert paper["runnable"] is False
    assert "paper-tex:min" in paper["missing_setup_hint"]
    assert any(c["id"] == "probe.docker_image.paper-tex:min" and c["status"] == "fail" for c in paper["checks"])
    assert calls.count(["/usr/bin/docker", "image", "inspect", "paper-tex:min"]) == 1

    # Passing inspect marks runnable True.
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: _FakeCompleted(0, "27.1.1\n"))
    paper_ok = doctor.preflight_example("paper_refinement", root=PROJECT, env={})
    assert paper_ok["runnable"] is True
    assert paper_ok["missing_setup_hint"] is None


def test_preflight_entry_auto_evaluates_runtime_image_and_rejects_flag_image(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name, path=None: "/usr/bin/docker" if name == "docker" else None)

    calls = []

    class _FakeCompleted:
        returncode = 1
        stdout = ""

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _FakeCompleted()

    monkeypatch.setattr(subprocess, "run", _fake_run)

    implicit_entry = {
        "readiness_tier": "container_image",
        "default_execution_mode": "container",
        "supported_platforms": ["linux"],
        "runtime_image": "custom-local:v1",
        "preflight_probes": [{"kind": "python_version", "min_version": "3.11"}],
        "setup_command": "docker build -t custom-local:v1 .",
    }
    res = doctor.preflight_entry("implicit", implicit_entry, root=tmp_path, env={})
    assert res["runnable"] is False
    assert res["missing_setup_hint"] == "docker build -t custom-local:v1 ."
    assert any(c["id"] == "probe.docker_image.custom-local:v1" and c["status"] == "fail" for c in res["checks"])
    assert calls == [["/usr/bin/docker", "image", "inspect", "custom-local:v1"]]

    calls.clear()
    bad_image = doctor._evaluate_probe(
        {"kind": "docker_image", "image": "--format={{.Id}}"},
        base=tmp_path,
        readiness_tier="container_image",
        active_env={},
    )
    assert bad_image["status"] == "fail"
    assert calls == []


def test_swebench_catalog_preflight_probes_python_modules_and_git(monkeypatch):
    import importlib.util

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name, path=None: "/usr/bin/docker" if name == "docker" else None)

    class _FakeCompleted:
        returncode = 0
        stdout = "27.1.1\n"

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: _FakeCompleted())
    orig_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda mod: None if mod in {"swebench", "pyarrow", "docker"} else orig_find_spec(mod),
    )

    res = doctor.preflight_example("swebench", root=PROJECT, env={})
    assert res["runnable"] is False
    assert "corsi[swebench]" in res["missing_setup_hint"]
    statuses = {c["id"]: c["status"] for c in res["checks"]}
    assert statuses["probe.binary.git"] == "fail"
    assert statuses["probe.python_module.swebench"] == "fail"
    assert statuses["probe.python_module.pyarrow"] == "fail"
    assert statuses["probe.python_module.docker"] == "fail"


def test_node_extra_moved_and_game_recipes_cleaned_of_private_model():
    import tomllib

    pyproject = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    core_deps = pyproject["project"]["dependencies"]
    games_deps = pyproject["project"]["optional-dependencies"]["games"]
    assert not any(dep.startswith("nodejs-wheel-binaries") for dep in core_deps)
    assert games_deps == ["nodejs-wheel-binaries>=24.19.0,<25"]

    for game in ("kitchen_coop", "tank_arena", "tetris_group", "werewolf_arena"):  # test-lint: allow-loop
        assert not (PROJECT / "examples" / game / "recipe.yaml").exists(), game
        entry = get_example(game, root=PROJECT)
        assert "corsi[games]" in entry["setup_command"]
        assert "corsi[games]" in entry["execution_modes"]["os_light"]["setup_command"]

    expected_attempts = {"kitchen_coop": 3, "tank_arena": 3, "tetris_group": 1}
    for game, attempts in expected_attempts.items():
        for name in ("recipe-local.yaml", "recipe-container.yaml"):
            path = PROJECT / "examples" / game / name
            text = path.read_text(encoding="utf-8")
            assert "DeepSeek-V4.1-Flash-1017" not in text, path
            doc = yaml.safe_load(text)
            assert doc["loop"]["max_attempts"] == attempts, path

    selfplay_text = (PROJECT / "examples" / "kitchen_coop" / "selfplay.yaml").read_text(encoding="utf-8")
    assert "DeepSeek-V4.1-Flash-1017" not in selfplay_text


def test_new_preflight_probes_min_version_arch_images_harness_env_path_and_dual_anchor(tmp_path, monkeypatch):
    import platform

    from corsi.substrate.process import node_runtime

    # 1. Node min_version check: old version fails, unparseable fails, >= 22.13 passes.
    old_node = tmp_path / "old-node"
    old_node.mkdir()
    old_bin = old_node / "node"
    old_bin.write_text("#!/bin/sh\necho v20.18.1\n", encoding="utf-8")
    old_bin.chmod(0o755)
    monkeypatch.setenv("CORSI_NODE", str(old_bin))
    old_res = doctor.preflight_example("tank_arena", root=PROJECT, env={})
    assert old_res["runnable"] is False
    old_check = next(c for c in old_res["checks"] if c["id"] == "probe.binary.node")
    assert old_check["status"] == "fail"
    assert old_check["evidence"]["current"] == "20.18.1"
    assert old_check["evidence"]["min_version"] == "22.13"

    good_bin = old_node / "node-good"
    good_bin.write_text("#!/bin/sh\necho v22.13.0\n", encoding="utf-8")
    good_bin.chmod(0o755)
    assert node_runtime.read_node_version(str(good_bin)) == (22, 13, 0)
    assert node_runtime.node_version_satisfies((22, 13, 0), "22.13") is True
    assert node_runtime.node_version_satisfies((20, 18, 1), "22.13") is False

    bad_ver_bin = old_node / "node-bad"
    bad_ver_bin.write_text("#!/bin/sh\necho not-a-version\n", encoding="utf-8")
    bad_ver_bin.chmod(0o755)
    assert node_runtime.read_node_version(str(bad_ver_bin)) is None

    # 2. docker_image.arch_images selects digest for current host arch and fails unsupported arch.
    monkeypatch.setattr(shutil, "which", lambda name, path=None: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    seen_imgs = []

    class _Done:
        def __init__(self, rc, out=""):
            self.returncode = rc
            self.stdout = out

    def _fake_inspect(cmd, **kwargs):
        seen_imgs.append(cmd)
        return _Done(0, "sha256:abc\n")

    monkeypatch.setattr(subprocess, "run", _fake_inspect)
    arch_ok = doctor._evaluate_probe(
        {
            "kind": "docker_image",
            "arch_images": {"arm64": "python@sha256:arm", "amd64": "python@sha256:amd"},
        },
        base=tmp_path,
        readiness_tier="container_image",
        active_env={},
    )
    assert arch_ok["status"] == "pass"
    assert seen_imgs[-1][-1] == "python@sha256:arm"

    monkeypatch.setattr(platform, "machine", lambda: "riscv64")
    arch_bad = doctor._evaluate_probe(
        {"kind": "docker_image", "arch_images": {"arm64": "python@sha256:arm"}},
        base=tmp_path,
        readiness_tier="container_image",
        active_env={},
    )
    assert arch_bad["status"] == "fail"

    # 3. harness_ready checks CORSI_JIUWENSWARM_BIN_DIR and PATH.
    miss_h = doctor._evaluate_probe(
        {"kind": "harness_ready", "harness": "jiuwenswarm"},
        base=tmp_path,
        readiness_tier="container_image",
        active_env={"PATH": ""},
    )
    assert miss_h["status"] == "fail"
    swarm_bin = tmp_path / "swarm" / "bin"
    swarm_bin.mkdir(parents=True)
    for exe in ("jiuwenswarm-app", "jiuwenswarm-acp"):
        p = swarm_bin / exe
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)
    ok_h = doctor._evaluate_probe(
        {"kind": "harness_ready", "harness": "jiuwenswarm"},
        base=tmp_path,
        readiness_tier="container_image",
        active_env={"CORSI_JIUWENSWARM_BIN_DIR": str(swarm_bin)},
    )
    assert ok_h["status"] == "pass"

    # 4. env_path_exists validates file/dir existence and type.
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    data_file = tmp_path / "tool.py"
    data_file.write_text("", encoding="utf-8")
    assert doctor._evaluate_probe(
        {"kind": "env_path_exists", "var": "TAU_ROOT", "path_kind": "dir"},
        base=tmp_path,
        readiness_tier="local_venv",
        active_env={"TAU_ROOT": str(data_dir)},
    )["status"] == "pass"
    assert doctor._evaluate_probe(
        {"kind": "env_path_exists", "var": "TAU_ROOT", "path_kind": "dir"},
        base=tmp_path,
        readiness_tier="local_venv",
        active_env={"TAU_ROOT": str(data_file)},
    )["status"] == "fail"
    assert doctor._evaluate_probe(
        {"kind": "env_path_exists", "var": "TAU_PY", "path_kind": "file"},
        base=tmp_path,
        readiness_tier="local_venv",
        active_env={"TAU_PY": str(data_file)},
    )["status"] == "pass"

    # 5. file_exists dual anchor matches standalone fetched example directory.
    fetched = tmp_path / "fetched"
    (fetched / "target").mkdir(parents=True)
    (fetched / "target" / "app.jar").write_text("", encoding="utf-8")
    assert doctor._evaluate_probe(
        {"kind": "file_exists", "path": "examples/demo/target/app.jar"},
        base=fetched,
        readiness_tier="local_venv",
        active_env={},
        example_path="examples/demo",
    )["status"] == "pass"


@pytest.mark.parametrize("ref_id", ("configured_judge", "target_bridge", "humanevalplus_judge", "ppteval"))
def test_reference_only_examples_report_not_runnable(ref_id):
    res = doctor.preflight_example(ref_id, root=PROJECT, env={})
    assert res["runnable"] is False
    assert res["runnable_mode"] == "reference_only"
    assert any(c["id"] == "example.runnable_mode" and c["status"] == "fail" for c in res["checks"])


@pytest.mark.parametrize("online_id", ("aime", "gpqa"))
def test_online_smoke_examples_report_runnable_with_notices(online_id):
    entry = get_example(online_id, root=PROJECT)
    assert entry["smoke_profile"] == "online_smoke"
    res = doctor.preflight_example(online_id, root=PROJECT, env={})
    assert res["runnable"] is True
    assert res["notices"]
    assert "联网" in res["notices"][0]


def test_appworld_catalog_exposes_recipe_and_dual_execution_modes():
    appworld = get_example("appworld", root=PROJECT)
    assert appworld["recipe"] == "examples/appworld/experiment.yaml"
    assert appworld["runtime_image"] == "corsi-appworld-runtime:local"
    assert set(appworld["execution_modes"]) == {"container", "os_light"}


@pytest.mark.parametrize("game", ("kitchen_coop", "tank_arena", "tetris_group", "werewolf_arena"))
def test_game_recipes_load_from_detached_directory_via_pkg_context(game, tmp_path):
    from corsi.kernel.recipe import load_recipe

    dest = tmp_path / game
    shutil.copytree(PROJECT / "examples" / game, dest)
    loaded = load_recipe(dest / "recipe-local.yaml", components=False)
    assert loaded.config["target"]["context"].startswith(str(PROJECT / "corsi"))


@pytest.mark.parametrize(
    "rel",
    (
        "examples/workspace_quickstart/recipe.yaml",
        "examples/artifact_harness_coevolution/coevolution.yaml",
    ),
)
def test_zero_container_recipes_use_model_env_instead_of_placeholder(rel):
    from corsi.kernel.recipe import load_recipe

    text = (PROJECT / rel).read_text(encoding="utf-8")
    assert "api.example.invalid" not in text
    loaded = load_recipe(PROJECT / rel, components=False)
    client_cfg = loaded.config["worker"]["client"]["config"]
    assert client_cfg["api_base_env"] == "CORSI_MODEL_BASE_URL"
    assert client_cfg["model_env"] == "CORSI_MODEL_NAME"


def test_agent_core_client_supports_env_and_literal_config(tmp_path, monkeypatch):
    from corsi.substrate.metering.model_client import AgentCoreClient

    norm_env = AgentCoreClient.normalize_config(
        {
            "client_provider": "OpenAI",
            "api_key_env": "TEST_KEY",
            "api_base_env": "TEST_BASE",
            "model_env": "TEST_MODEL",
        },
        base_dir=tmp_path,
    )
    assert "api_base" not in norm_env
    assert "model" not in norm_env
    norm_lit = AgentCoreClient.normalize_config(
        {
            "client_provider": "OpenAI",
            "api_key_env": "TEST_KEY",
            "api_base": "https://example.org/v1",
            "model": "gpt-test",
        },
        base_dir=tmp_path,
    )
    assert "api_base_env" not in norm_lit
    assert "model_env" not in norm_lit
    monkeypatch.setenv("TEST_KEY", "k")
    monkeypatch.setenv("TEST_BASE", "https://example.org/v1")
    monkeypatch.setenv("TEST_MODEL", "m")
    client = AgentCoreClient(**norm_env)
    assert client.model is not None
