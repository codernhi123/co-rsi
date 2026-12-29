# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the 6 ACP slimming architectural red-line rules in agent_lint."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.paths import git_executable

ROOT = Path(__file__).resolve().parents[2]
CHECK_PATH = ROOT / "scripts/agent_lint/check.py"

RETIRED_BROKER_PATHS = (
    "corsi/adapters/target/harness",
    "corsi/substrate/sandbox/broker.py",
    "corsi/substrate/sandbox/broker.yaml",
    "corsi/substrate/sandbox/local_broker.py",
    "corsi/substrate/sandbox/service.py",
    "corsi/adapters/shared/broker_task.py",
    "corsi/adapters/shared/experiment_broker.py",
    "corsi/harness/transport/sdk.py",
    "corsi/kernel/dispatch/broker_env.py",
    "corsi/application/broker_environment.py",
    "corsi/adapters/worker/container.py",
    "corsi/adapters/worker/jiuwenswarm/session.py",
    "corsi/adapters/worker/continuous_session/container.py",
    "corsi/adapters/worker/continuous_session/sandbox_session.py",
    "corsi/harness/codex/runtime/run_agent.py",
    "corsi/adapters/benchmark/games/werewolf/context/game/codex_conversation.py",
    "corsi/adapters/benchmark/games/werewolf/context/game/codex_text_gateway.py",
)


def _load_check():
    spec = importlib.util.spec_from_file_location("agent_lint_check_acp", CHECK_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


check = _load_check()


@pytest.mark.unit
def test_acp_no_vendor_sdk_import_flags_code_and_pyproject(tmp_path: Path) -> None:
    _write(
        tmp_path / "corsi/harness/bad.py",
        "\n".join(
            [
                "import openai_codex",
                "from claude_agent_sdk import query",
                "import deepseek_harness_sdk.client",
                "from codex_cli_bin import run",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path / "pyproject.toml",
        "\n".join(
            [
                "[project]",
                'dependencies = ["openai-codex>=1.0", "PyYAML>=6"]',
                "[project.optional-dependencies]",
                'claude = ["claude_agent_sdk[cli]>=0.2"]',
                'dsh = ["deepseek-harness-sdk==0.1.0"]',
            ]
        )
        + "\n",
    )

    issues = check.vendor_sdk_import_diagnostics(tmp_path)
    assert len(issues) == 7
    assert all("ACP_NO_VENDOR_SDK_IMPORT" in item for item in issues)
    assert any("openai_codex" in item for item in issues)
    assert any("claude_agent_sdk" in item for item in issues)
    assert any("deepseek_harness_sdk" in item for item in issues)
    assert any("codex_cli_bin" in item for item in issues)
    assert any("pyproject.toml" in item and "openai-codex" in item for item in issues)
    assert any("pyproject.toml" in item and "claude_agent_sdk" in item for item in issues)
    assert any("pyproject.toml" in item and "deepseek-harness-sdk" in item for item in issues)


@pytest.mark.unit
def test_acp_no_vendor_sdk_import_allows_clean_repo(tmp_path: Path) -> None:
    _write(tmp_path / "corsi/harness/good.py", "import json\nfrom corsi.contracts import acp\n")
    _write(
        tmp_path / "pyproject.toml",
        '[project]\ndependencies = ["openai>=3", "mcp>=1.28"]\n',
    )
    assert check.vendor_sdk_import_diagnostics(tmp_path) == []


@pytest.mark.unit
def test_container_no_framework_base_flags_dockerfile_and_wheel_force_include(tmp_path: Path) -> None:
    _write(
        tmp_path / "containers/liteagent.Dockerfile",
        "\n".join(
            [
                "FROM python:3.12-slim AS liteagent",
                "FROM framework AS codex",
                "from --platform=linux/amd64 FRAMEWORK:latest AS pi",
            ]
        )
        + "\n",
    )
    _write(tmp_path / "containers/helper.sh", "#!/bin/sh\n")
    _write(tmp_path / "corsi/extra.Dockerfile", "FROM scratch\n")
    _write(
        tmp_path / "pyproject.toml",
        "\n".join(
            [
                "[tool.hatch.build.targets.wheel.force-include]",
                '"docker/Dockerfile" = "containers/liteagent.Dockerfile"',
            ]
        )
        + "\n",
    )

    issues = check.container_no_framework_base_diagnostics(tmp_path)
    assert len(issues) == 5
    assert all("CONTAINER_NO_FRAMEWORK_BASE" in item for item in issues)
    assert any("liteagent.Dockerfile:2" in item for item in issues)
    assert any("liteagent.Dockerfile:3" in item for item in issues)
    assert any("containers/helper.sh" in item for item in issues)
    assert any("corsi/extra.Dockerfile" in item for item in issues)
    assert any("pyproject.toml:2" in item for item in issues)


@pytest.mark.unit
def test_container_no_framework_base_allows_clean_dockerfile_and_wheel(tmp_path: Path) -> None:
    _write(
        tmp_path / "containers/liteagent.Dockerfile",
        "FROM python:3.12-slim AS liteagent\n",
    )
    _write(tmp_path / "containers/README.md", "# Containers\n")
    _write(
        tmp_path / "pyproject.toml",
        '[tool.hatch.build.targets.wheel.force-include]\n"a.txt" = "corsi/assets/a.txt"\n',
    )
    assert check.container_no_framework_base_diagnostics(tmp_path) == []


@pytest.mark.unit
def test_zero_corsi_in_container_flags_exec_patterns_relay_and_bridges(tmp_path: Path) -> None:
    _write(
        tmp_path / "corsi/harness/transport/bad.py",
        "\n".join(
            [
                'CMD_TUPLE = ("python3", "-m", "corsi.adapters.foo")',
                'CMD_LIST = ["python3", "-m", "corsi.harness.bar"]',
                'CMD_STR = "python3 -m corsi.substrate.sandbox.mcp_relay"',
            ]
        )
        + "\n",
    )
    _write(
        tmp_path / "corsi/substrate/sandbox/mcp_relay.py",
        'STANDALONE_FIFO_RELAY_SCRIPT = """\nimport corsi.contracts\nfrom corsi import foo\n"""\n',
    )
    _write(
        tmp_path / "bridges/relay.py",
        "import corsi\nfrom corsi.substrate import util\n",
    )

    issues = check.zero_corsi_in_container_diagnostics(tmp_path)
    assert all("ZERO_CORSI_IN_CONTAINER" in item for item in issues)
    assert any("corsi.adapters.foo" in item for item in issues)
    assert any("corsi.harness.bar" in item for item in issues)
    assert any("-m corsi" in item and "bad.py:3" in item for item in issues)
    assert any("STANDALONE_FIFO_RELAY_SCRIPT" in item and "corsi.contracts" in item for item in issues)
    assert any("STANDALONE_FIFO_RELAY_SCRIPT" in item and "corsi.foo" in item for item in issues)
    assert any("bridges/relay.py" in item for item in issues)


@pytest.mark.unit
def test_zero_corsi_in_container_allows_pure_stdlib_relay_and_bridge(tmp_path: Path) -> None:
    _write(
        tmp_path / "corsi/harness/transport/good.py",
        'CMD = ("codex-acp", "--stdio")\n',
    )
    _write(
        tmp_path / "corsi/substrate/sandbox/mcp_relay.py",
        'STANDALONE_FIFO_RELAY_SCRIPT = """\nimport os\nimport sys\n"""\n',
    )
    _write(
        tmp_path / "bridges/relay.py",
        "import json\nimport sys\n",
    )
    assert check.zero_corsi_in_container_diagnostics(tmp_path) == []


@pytest.mark.unit
def test_acp_unified_harness_contract_flags_bad_registry_and_specs(tmp_path: Path) -> None:
    _write(
        tmp_path / "corsi/harness/registry.py",
        "\n".join(
            [
                "class Harness:",
                "    session_driver: str | None = None",
                "HARNESSES = {",
                '    "legacy": Harness(',
                '        transport="sdk",',
                '        container_entry="x:y",',
                '        broker_worker="z:w",',
                '        workspace_entry="a:b",',
                "    ),",
                "}",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path / "corsi/harness/transport/specs.py",
        "\n".join(
            [
                "def build_acp_spawn_spec(backend, *, home_dir):",
                "    env = {}",
                "    if backend:",
                '        env["HOME"] = str(home_dir)',
                "    return env",
            ]
        )
        + "\n",
    )

    issues = check.acp_unified_harness_contract_diagnostics(tmp_path)
    assert len(issues) == 6
    assert all("ACP_UNIFIED_HARNESS_CONTRACT" in item for item in issues)
    assert any("session_driver" in item for item in issues)
    assert any("transport" in item and "sdk" in item for item in issues)
    assert any("container_entry" in item for item in issues)
    assert any("broker_worker" in item for item in issues)
    assert any("workspace_entry" in item for item in issues)
    assert any("build_acp_spawn_spec" in item and "HOME" in item for item in issues)


@pytest.mark.unit
def test_acp_unified_harness_contract_flags_rebound_env_and_missing_fn(tmp_path: Path) -> None:
    _write(
        tmp_path / "corsi/harness/transport/specs.py",
        "\n".join(
            [
                "def build_acp_spawn_spec(backend, *, home_dir):",
                '    env = {"HOME": str(home_dir)}',
                "    env = {}",
                "    return env",
            ]
        )
        + "\n",
    )
    issues = check.acp_unified_harness_contract_diagnostics(tmp_path)
    assert len(issues) == 1
    assert "ACP_UNIFIED_HARNESS_CONTRACT" in issues[0]

    _write(tmp_path / "corsi/harness/transport/specs.py", "def other():\n    return {}\n")
    issues = check.acp_unified_harness_contract_diagnostics(tmp_path)
    assert len(issues) == 1
    assert "ACP_UNIFIED_HARNESS_CONTRACT" in issues[0]
    assert "build_acp_spawn_spec" in issues[0]


@pytest.mark.unit
def test_acp_unified_harness_contract_allows_valid_registry_and_specs(tmp_path: Path) -> None:
    _write(
        tmp_path / "corsi/harness/registry.py",
        "\n".join(
            [
                "HARNESSES = {",
                '    "a": Harness(transport="acp"),',
                '    "b": Harness(transport="command"),',
                "}",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path / "corsi/harness/transport/specs.py",
        "\n".join(
            [
                "def build_acp_spawn_spec(backend, *, home_dir):",
                '    env = {"HOME": str(home_dir)}',
                "    return env",
            ]
        )
        + "\n",
    )
    assert check.acp_unified_harness_contract_diagnostics(tmp_path) == []


@pytest.mark.unit
@pytest.mark.parametrize("rel_path", RETIRED_BROKER_PATHS)  # test-lint: allow-large-table (all 17 retired broker paths must be flagged)
def test_retired_broker_paths_flags_filesystem_presence(tmp_path: Path, rel_path: str) -> None:
    target = tmp_path / rel_path
    if rel_path.endswith((".py", ".yaml")):
        _write(target, "# retired\n")
    else:
        target.mkdir(parents=True, exist_ok=True)
    issues = check.retired_directory_diagnostics(tmp_path)
    assert any("RETIRED_BROKER_PATHS" in item and rel_path in item for item in issues)


@pytest.mark.unit
def test_retired_broker_paths_respects_unstaged_delete_and_flags_tracked(tmp_path: Path) -> None:
    rel = "corsi/harness/transport/sdk.py"
    target = _write(tmp_path / rel, "# retired\n")
    subprocess.run([git_executable(), "init", "-q", tmp_path], check=True)
    subprocess.run([git_executable(), "-C", tmp_path, "add", rel], check=True)
    issues = check.retired_directory_diagnostics(tmp_path)
    assert any("RETIRED_BROKER_PATHS" in item and rel in item for item in issues)
    target.unlink()
    assert check.retired_directory_diagnostics(tmp_path) == []


@pytest.mark.unit
def test_retired_broker_paths_allows_clean_repo(tmp_path: Path) -> None:
    assert check.retired_directory_diagnostics(tmp_path) == []


@pytest.mark.unit
def test_zero_image_default_recipe_flags_retired_aliases(tmp_path: Path) -> None:
    _write(
        tmp_path / "corsi/application/recipe/resolver.py",
        'DEFAULT_IMG = "corsi-corsi:latest"\n',
    )
    _write(
        tmp_path / "examples/demo/a.yaml",
        "\n".join(
            [
                "a: corsi-codex:latest",
                "b: corsi-claude:1",
                "c: corsi-dsh:0.2",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path / "examples/demo/b.yml",
        "\n".join(
            [
                "d: corsi-pi:latest",
                "e: ghcr.io/org/corsi-jiuwenswarm:arm64",
            ]
        )
        + "\n",
    )

    issues = check.zero_image_default_recipe_diagnostics(tmp_path)
    assert len(issues) == 6
    assert all("ZERO_IMAGE_DEFAULT_RECIPE" in item for item in issues)
    for alias in ("corsi-corsi", "corsi-codex", "corsi-claude", "corsi-dsh", "corsi-pi", "corsi-jiuwenswarm"):
        assert any(alias in item for item in issues)


@pytest.mark.unit
def test_zero_image_default_recipe_allows_clean_images(tmp_path: Path) -> None:
    _write(tmp_path / "corsi/application/recipe/resolver.py", 'IMG = "python:3.12-slim"\n')
    _write(tmp_path / "examples/demo/a.yaml", "container_image: corsi-custom-env:latest\n")
    assert check.zero_image_default_recipe_diagnostics(tmp_path) == []


@pytest.mark.unit
def test_real_repo_runs_all_six_rules() -> None:
    assert check.vendor_sdk_import_diagnostics(ROOT) == []
    assert check.container_no_framework_base_diagnostics(ROOT) == []
    assert check.zero_corsi_in_container_diagnostics(ROOT) == []
    assert check.acp_unified_harness_contract_diagnostics(ROOT) == []
    assert check.retired_directory_diagnostics(ROOT) == []
    assert check.zero_image_default_recipe_diagnostics(ROOT) == []


@pytest.mark.unit
def test_arch_only_cli_invokes_all_six_slimming_rules(tmp_path: Path) -> None:
    copied_check = tmp_path / "scripts/agent_lint/check.py"
    _write(copied_check, CHECK_PATH.read_text(encoding="utf-8"))
    _write(tmp_path / "corsi/bad.py", "import openai_codex\n")
    _write(tmp_path / "containers/liteagent.Dockerfile", "FROM framework AS codex\n")
    _write(tmp_path / "bridges/relay.py", "import corsi\n")
    _write(tmp_path / "corsi/harness/registry.py", 'HARNESSES = {"x": Harness(transport="sdk")}\n')
    _write(tmp_path / "corsi/harness/transport/sdk.py", "# retired\n")
    _write(tmp_path / "examples/demo/run.yaml", "container_image: corsi-codex:latest\n")

    result = subprocess.run(
        [sys.executable, str(copied_check), "--arch-only"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    combined = result.stdout + result.stderr
    for rule_id in (
        "ACP_NO_VENDOR_SDK_IMPORT",
        "CONTAINER_NO_FRAMEWORK_BASE",
        "ZERO_CORSI_IN_CONTAINER",
        "ACP_UNIFIED_HARNESS_CONTRACT",
        "RETIRED_BROKER_PATHS",
        "ZERO_IMAGE_DEFAULT_RECIPE",
    ):
        assert rule_id in combined, f"Expected {rule_id} in --arch-only output:\n{combined}"


@pytest.mark.unit
def test_linter_hardening_catches_bypasses(tmp_path: Path) -> None:
    # Dynamic import + PEP 735 dependency-groups
    _write(
        tmp_path / "corsi/dyn.py",
        'import importlib\nm = importlib.import_module("openai_codex")\nn = __import__("claude_agent_sdk.client")\n',
    )
    _write(
        tmp_path / "pyproject.toml",
        '[dependency-groups]\ndev = ["deepseek-harness-sdk>=0.1"]\n',
    )
    sdk_issues = check.vendor_sdk_import_diagnostics(tmp_path)
    assert len(sdk_issues) == 3

    # f-string / bare `corsi` / non-constant STANDALONE_FIFO_RELAY_SCRIPT
    _write(
        tmp_path / "corsi/harness/transport/dyn_exec.py",
        'MOD = "foo"\nCMD = f"python3 -m corsi.{MOD}"\nARGS = ("python3", "-m", "corsi")\n',
    )
    _write(
        tmp_path / "corsi/substrate/sandbox/mcp_relay.py",
        'STANDALONE_FIFO_RELAY_SCRIPT = "a" + "b"\n',
    )
    zero_issues = check.zero_corsi_in_container_diagnostics(tmp_path)
    assert len(zero_issues) == 3

    # Dataclass default transport + non-HARNESSES Harness() call + env.pop("HOME") / early return
    _write(
        tmp_path / "corsi/harness/registry.py",
        'class Harness:\n    transport: str = "sdk"\ndef mk():\n    return Harness(transport="sdk")\n',
    )
    _write(
        tmp_path / "corsi/harness/transport/specs.py",
        'def build_acp_spawn_spec(flag):\n    env = {}\n    if flag:\n        return env\n'
        '    env["HOME"] = "/tmp"\n    env.pop("HOME", None)\n    return env\n',
    )
    contract_issues = check.acp_unified_harness_contract_diagnostics(tmp_path)
    assert len(contract_issues) == 3

    # Retired image alias inside corsi/ and plugins/
    _write(tmp_path / "corsi/demo.py", 'DEFAULT_IMG = "corsi-codex:latest"\n')
    _write(tmp_path / "plugins/demo.yaml", "image: corsi-pi:latest\n")
    image_issues = check.zero_image_default_recipe_diagnostics(tmp_path)
    assert len(image_issues) == 2
