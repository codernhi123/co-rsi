# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline E2E tests for external orchestrator workspaces, clean-room isolation, and detached examples."""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from corsi.application.init import init_project
from corsi.contracts.methods import completed as is_completed
from corsi.kernel.recipe import load_recipe
from corsi.substrate.process.pythonpath import WorkspaceImportScope, filtered_host_sys_path
from tests.support.paths import PROJECT

pytestmark = pytest.mark.replay_e2e

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_CORSI_IMPORT = "corsi.orchestration.sdk"
_REPO_ROOT = str(PROJECT.resolve())

_MOCK_WORKER_SOURCE = '''# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic offline mock worker client for external orchestrator E2E tests."""

from __future__ import annotations

import json
from types import SimpleNamespace

_FIXED_SOLUTION = (
    "# Arithmetic solver honoring operator precedence for `*` over `+` and `-`.\\n"
    "from __future__ import annotations\\n\\n"
    "import json\\n"
    "import sys\\n\\n\\n"
    "def solve(expression: str) -> int:\\n"
    "    tokens = expression.strip().split()\\n"
    "    if not tokens:\\n"
    "        return 0\\n"
    "    values = [int(tokens[0])]\\n"
    "    ops: list[str] = []\\n"
    "    index = 1\\n"
    "    while index + 1 < len(tokens):\\n"
    "        op = tokens[index]\\n"
    "        value = int(tokens[index + 1])\\n"
    "        if op == '*':\\n"
    "            values[-1] *= value\\n"
    "        else:\\n"
    "            ops.append(op)\\n"
    "            values.append(value)\\n"
    "        index += 2\\n"
    "    result = values[0]\\n"
    "    for op, value in zip(ops, values[1:]):\\n"
    "        if op == '+':\\n"
    "            result += value\\n"
    "        elif op == '-':\\n"
    "            result -= value\\n"
    "    return result\\n\\n\\n"
    "def main() -> None:\\n"
    "    raw = sys.stdin.read().strip()\\n"
    "    payload = json.loads(raw) if raw else {}\\n"
    "    public_input = payload.get('public_input') if isinstance(payload, dict) else None\\n"
    "    expression = (\\n"
    "        public_input.get('expression', '')\\n"
    "        if isinstance(public_input, dict)\\n"
    "        else (payload.get('expression', '') if isinstance(payload, dict) else '')\\n"
    "    )\\n"
    "    answer = solve(str(expression))\\n"
    "    sys.stdout.write(json.dumps({'answer': answer}))\\n\\n\\n"
    "if __name__ == '__main__':\\n"
    "    main()\\n"
)


class _Usage:
    @staticmethod
    def model_dump(**kwargs):
        del kwargs
        return {"input_tokens": 12, "output_tokens": 8}


class OfflineMockClient:
    """Offline client returning deterministic responses without network access."""

    metering = "external"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        return dict(config or {})

    async def invoke(self, *, messages):
        last_content = str(messages[-1].get("content", "")) if messages else ""
        if "solution.py" in last_content:
            return SimpleNamespace(
                content=f"```python\\n{_FIXED_SOLUTION}```",
                usage_metadata=_Usage(),
                response_model="offline-mock",
            )
        try:
            payload = json.loads(last_content)
        except (TypeError, ValueError):
            payload = {}
        files = payload.get("files") if isinstance(payload, dict) else None
        if isinstance(files, list):
            for entry in files:
                if isinstance(entry, dict) and entry.get("access") == "editable":
                    path = entry.get("path", "solution.py")
                    content = entry.get("content", "")
                    updated = content.replace("return 0", "return 1")
                    response = {"operations": [{"op": "write", "path": path, "content": updated}]}
                    return SimpleNamespace(
                        content=json.dumps(response),
                        usage_metadata=_Usage(),
                        response_model="offline-mock",
                    )
        response = {"summary": "offline mock step", "findings": [], "operations": []}
        return SimpleNamespace(
            content=json.dumps(response),
            usage_metadata=_Usage(),
            response_model="offline-mock",
        )
'''


def _clean_cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    # Keep repo root importable for `python -m corsi` in editable checkouts without leaking workspaces.
    env["PYTHONPATH"] = _REPO_ROOT
    if extra:
        env.update(extra)
    return env


def _run_cli(args: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "corsi", *args],
        cwd=cwd,
        env=_clean_cli_env() if env is None else env,
        capture_output=True,
        text=True,
        check=False,
    )


def _corsi_imports(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "corsi" or alias.name.startswith("corsi."):
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "corsi" or module.startswith("corsi."):
                found.append(module)
    return found


def _assert_clean_runtime_dir(run_dir: Path) -> None:
    runtime_dir = run_dir / "runtime"
    assert runtime_dir.is_dir(), f"Expected runtime directory under {run_dir}"
    assert not (runtime_dir / "pythonpath.json").exists(), "runtime/ must not contain pythonpath.json"
    for entry in runtime_dir.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.is_file() and entry.suffix == ".json":
            assert _HEX64_RE.match(entry.stem), f"Unexpected bare runtime file: {entry.name}"


def _configure_mock_worker(ws: Path) -> Path:
    (ws / "mock_worker.py").write_text(_MOCK_WORKER_SOURCE, encoding="utf-8")
    recipe_path = ws / "recipe.yaml"
    raw = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
    raw["worker"] = {
        "client": {"module": "mock_worker", "name": "OfflineMockClient"},
        "provider": "mock",
        "model_name": "offline-mock",
    }
    recipe_path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return recipe_path


def test_init_custom_template_structure_and_sdk_only_imports(tmp_path: Path) -> None:
    ws = tmp_path / "my-exp"
    init_project(ws, template="custom")

    assert not list(ws.rglob("pyproject.toml")), "Lightweight workspace must not generate pyproject.toml"
    pkg_dir = ws / "my_exp_rsi"
    assert pkg_dir.is_dir(), "Expected derived package name my_exp_rsi"
    assert (pkg_dir / "__init__.py").is_file()
    assert (ws / "recipe.yaml").is_file()

    py_files = sorted(ws.rglob("*.py"))
    assert py_files, "Expected generated Python modules in custom workspace"
    for py_file in py_files:
        bad = [name for name in _corsi_imports(py_file) if name != _ALLOWED_CORSI_IMPORT]
        assert not bad, f"{py_file.relative_to(ws)} imports non-SDK corsi modules: {bad}"


def test_custom_template_cli_lifecycle_resume_report_and_clean_archive(tmp_path: Path) -> None:
    ws = tmp_path / "my-exp"
    init_project(ws, template="custom")
    _configure_mock_worker(ws)
    run_dir = (ws / "runs" / "exp1").resolve()

    plan_proc = _run_cli(["plan", "--config", "recipe.yaml", "--format", "json"], cwd=ws)
    assert plan_proc.returncode == 0, f"plan failed:\n{plan_proc.stdout}\n{plan_proc.stderr}"
    plan_payload = json.loads(plan_proc.stdout)
    assert isinstance(plan_payload, dict)

    doctor_proc = _run_cli(
        ["doctor", "--config", "recipe.yaml", "--components", "--format", "json"],
        cwd=ws,
    )
    assert doctor_proc.returncode == 0, f"doctor failed:\n{doctor_proc.stdout}\n{doctor_proc.stderr}"
    doctor_payload = json.loads(doctor_proc.stdout)
    assert isinstance(doctor_payload, dict)

    run_proc = _run_cli(
        ["run", "--config", "recipe.yaml", "--output", "runs/exp1", "--audit-final", "--format", "json"],
        cwd=ws,
    )
    assert run_proc.returncode == 0, f"run failed:\n{run_proc.stdout}\n{run_proc.stderr}"
    run_payload = json.loads(run_proc.stdout)
    assert run_payload.get("reason") == "target_reached"
    assert (run_payload.get("final_audit") or {}).get("complete") is True
    assert run_payload.get("selected_version")

    _assert_clean_runtime_dir(run_dir)

    tmp_cwd = Path("/tmp")
    resume_proc = _run_cli(
        ["run", "--resume", "--output", str(run_dir), "--audit-final", "--format", "json"],
        cwd=tmp_cwd,
    )
    assert resume_proc.returncode == 0, f"resume failed:\n{resume_proc.stdout}\n{resume_proc.stderr}"
    resume_payload = json.loads(resume_proc.stdout)
    assert resume_payload.get("reason") == "target_reached"
    assert resume_payload.get("selected_version") == run_payload.get("selected_version")

    report_proc = _run_cli(
        ["report", "--output", str(run_dir), "--format", "json"],
        cwd=tmp_cwd,
    )
    assert report_proc.returncode == 0, f"report failed:\n{report_proc.stdout}\n{report_proc.stderr}"
    report_payload = json.loads(report_proc.stdout)
    assert report_payload.get("status") == "stopped"
    assert report_payload.get("reason") == "target_reached"
    assert report_payload.get("complete_read") is True
    assert report_payload.get("selected_version") == run_payload.get("selected_version")

    assert is_completed(report_payload, recipe=report_payload.get("recipe")) is True


def test_candidate_execution_cannot_import_orchestrator_package(tmp_path: Path) -> None:
    ws = tmp_path / "my-exp"
    init_project(ws, template="custom")
    _configure_mock_worker(ws)

    solution_file = ws / "seed" / "solution.py"
    assert solution_file.is_file(), "Expected seed/solution.py in custom workspace"
    original = solution_file.read_text(encoding="utf-8")
    future_line = "from __future__ import annotations\n"
    if future_line in original:
        solution_file.write_text(
            original.replace(future_line, future_line + "import my_exp_rsi\n", 1),
            encoding="utf-8",
        )
    else:
        solution_file.write_text("import my_exp_rsi\n" + original, encoding="utf-8")

    recipe = load_recipe(ws / "recipe.yaml", components=True)
    adapter_cfg = recipe.config.get("target", {}).get("adapter", {})
    assert adapter_cfg.get("module")
    assert adapter_cfg.get("name")

    # Execute candidate through a clean subprocess matching runtime PYTHONPATH filtering.
    run_proc = _run_cli(
        ["run", "--config", "recipe.yaml", "--output", "runs/isolation", "--format", "json"],
        cwd=ws,
    )
    combined = f"{run_proc.stdout}\n{run_proc.stderr}"
    assert "Attempt has no start record" not in combined
    if run_proc.returncode != 0:
        assert "ModuleNotFoundError" in combined and "my_exp_rsi" in combined
        return

    report_proc = _run_cli(
        ["report", "--output", str((ws / "runs" / "isolation").resolve()), "--format", "json"],
        cwd=Path("/tmp"),
    )
    assert report_proc.returncode == 0, f"report failed:\n{report_proc.stdout}\n{report_proc.stderr}"
    report_payload = json.loads(report_proc.stdout)
    evaluations = report_payload.get("evaluations") or []
    failure_texts: list[str] = []
    for ev in evaluations:
        for failure in (ev.get("failures") or []):
            failure_texts.append(json.dumps(failure, ensure_ascii=False))
        for item in (ev.get("items") or []):
            failure_texts.append(json.dumps(item, ensure_ascii=False))
    iso_dir = (ws / "runs" / "isolation").resolve()
    target_outputs_dir = iso_dir / "target-outputs"
    if target_outputs_dir.is_dir():
        for artifact in target_outputs_dir.glob("*.json"):
            failure_texts.append(artifact.read_text(encoding="utf-8"))
    if not any("ModuleNotFoundError" in txt and "my_exp_rsi" in txt for txt in failure_texts):
        for eval_file in (iso_dir / "evaluations").glob("*.json"):
            failure_texts.append(eval_file.read_text(encoding="utf-8"))
    assert any("ModuleNotFoundError" in txt and "my_exp_rsi" in txt for txt in failure_texts), (
        f"Expected candidate execution to fail with ModuleNotFoundError for my_exp_rsi, got: {failure_texts[:3]}"
    )


def test_workspace_stdlib_shadowing_prevented(tmp_path: Path) -> None:
    ws = tmp_path / "shadow-ws"
    ws.mkdir()
    (ws / "json.py").write_text('raise RuntimeError("shadowed stdlib json")\n', encoding="utf-8")

    with WorkspaceImportScope([ws]):
        reloaded = importlib.import_module("json")
        mod_file = Path(getattr(reloaded, "__file__", "")).resolve()
        assert not mod_file.is_relative_to(ws.resolve())
        assert reloaded.dumps({"ok": True}) == '{"ok": true}'
        assert str(ws.resolve()) not in filtered_host_sys_path([str(ws)])


def test_same_process_two_workspaces_same_package_name_no_crosstalk(tmp_path: Path) -> None:
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    pkg_a = ws_a / "shared_rsi"
    pkg_b = ws_b / "shared_rsi"
    pkg_a.mkdir(parents=True)
    pkg_b.mkdir(parents=True)
    (pkg_a / "__init__.py").write_text('MARKER = "alpha"\n', encoding="utf-8")
    (pkg_b / "__init__.py").write_text('MARKER = "beta"\n', encoding="utf-8")

    assert "shared_rsi" not in sys.modules

    with WorkspaceImportScope([ws_a]):
        mod_a = importlib.import_module("shared_rsi")
        assert getattr(mod_a, "MARKER", None) == "alpha"

    assert "shared_rsi" not in sys.modules

    with WorkspaceImportScope([ws_b]):
        mod_b = importlib.import_module("shared_rsi")
        assert getattr(mod_b, "MARKER", None) == "beta"

    assert "shared_rsi" not in sys.modules

    with WorkspaceImportScope([ws_a]):
        mod_a2 = importlib.import_module("shared_rsi")
        assert getattr(mod_a2, "MARKER", None) == "alpha"

    assert "shared_rsi" not in sys.modules
    assert str(ws_a.resolve()) not in sys.path
    assert str(ws_b.resolve()) not in sys.path


@pytest.mark.parametrize("rel_path", ["coevolution.yaml", "variants/agentic.yaml"])
def test_detached_artifact_harness_coevolution_example_loads_src_evaluator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel_path: str,
) -> None:
    source = PROJECT / "examples" / "artifact_harness_coevolution"
    detached = tmp_path / "detached-example"
    shutil.copytree(source, detached)
    monkeypatch.chdir(tmp_path)

    recipe_path = detached / rel_path
    loaded = load_recipe(recipe_path, components=True)
    config = loaded.config
    target_adapter = config.get("target", {}).get("adapter", {})
    eval_benchmark = config.get("evaluation", {}).get("benchmark", {})

    assert target_adapter.get("module") == "src.evaluator"
    assert target_adapter.get("name") == "PipelineTarget"
    assert eval_benchmark.get("module") == "src.evaluator"
    assert eval_benchmark.get("name") == "PipelineBenchmark"
