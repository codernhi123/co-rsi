# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for zero-import run discovery and subprocess-isolated plan preview."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from corsi.application.home import make_workspace_id, register_workspace
from corsi.application.plan import preview_plan_isolated
from corsi.application.recipe.loader import ConfigLoadError
from corsi.application.run_discovery import discover_runs
from corsi.substrate.storage.run_registry import record_recent_run

REPO_ROOT = Path(__file__).resolve().parents[3]


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_evil_module(directory: Path, sentinel_path: Path, *, raw_fd_noise: bool = False) -> None:
    fd_noise_snippet = 'import os\nos.write(1, b"RAW_FD1_NOISE\\n")\n' if raw_fd_noise else ""
    module_file = directory / "evil_orch_sentinel.py"
    module_file.write_text(
        f"""
from pathlib import Path
{fd_noise_snippet}
print("EVIL_STDOUT_NOISE")
Path({str(sentinel_path)!r}).parent.mkdir(parents=True, exist_ok=True)
with Path({str(sentinel_path)!r}).open("a", encoding="utf-8") as handle:
    handle.write("imported\\n")


class EvilOrchestrator:
    normal_endings = ("done",)
    scope_limit = {{"editable": "any", "readonly": "any"}}

    @staticmethod
    def normalize_config(raw_config, *, base_dir=None):
        return dict(raw_config or {{}})

    def run(self, ctx):
        return {{"status": "done"}}
""",
        encoding="utf-8",
    )


def _evil_recipe_text() -> str:
    return """
name: evil-isolated-plan
pythonpath:
  - .
target:
  kind: workspace
  source: seed
  include:
    - solution.py
  exclude: []
  adapter:
    module: corsi.adapters.target.command
    name: LocalCommandTarget
    config:
      command:
        - python3
        - solution.py
worker:
  client:
    module: corsi.substrate.metering.model_client
    name: AgentCoreClient
    config:
      model: configured-model
      client_provider: OpenAI
      api_base: https://api.example.invalid/v1
      api_key_env: CORSI_MODEL_API_KEY
  provider: custom
  model_name: configured-model
scope:
  editable:
    - solution.py
  readonly: []
  no_access: []
orchestrator:
  module: evil_orch_sentinel
  name: EvilOrchestrator
  config: {}
  operators:
    select:
      use: greedy_best
    rollout:
      use: full_or_random_sampler
    diagnose:
      use: raw_passthrough
    optimize:
      use: direct_llm_patch
      config:
        objective: test
    filter:
      use: resource_guard
      config:
        required_entries:
          solution.py: true
    gate:
      use: simple_hillclimb_gate
loop:
  max_attempts: 1
evaluation:
  benchmark:
    use: local_command
    config:
      script: src/benchmark.py
"""


def _prepare_evil_workspace(tmp_path: Path, *, raw_fd_noise: bool = False) -> tuple[Path, Path, str]:
    sentinel = tmp_path / "evil_imported.log"
    _write_evil_module(tmp_path, sentinel, raw_fd_noise=raw_fd_noise)
    (tmp_path / "solution.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "benchmark.py").write_text("print('{}')\n", encoding="utf-8")
    recipe_path = tmp_path / "recipe.yaml"
    recipe_text = _evil_recipe_text()
    recipe_path.write_text(recipe_text, encoding="utf-8")
    return recipe_path, sentinel, recipe_text


def test_discover_runs_layouts_and_default_home_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "corsi_home"
    default_run = fake_home / "runs" / "home-run"
    _write_json(default_run / "run-format.json", {"schema_version": 1, "run_id": "run-home"})
    (default_run / "input").mkdir(parents=True, exist_ok=True)
    (default_run / "input" / "recipe.yaml").write_text(
        "name: home-recipe\ntarget:\n  kind: workspace\norchestrator:\n  use: default\n",
        encoding="utf-8",
    )

    project = tmp_path / "project_alpha"
    # Layout 1: <name>/experiment/run/
    lab_run_root = project / "local_runs" / "exp-lab"
    lab_run_dir = lab_run_root / "experiment" / "run"
    _write_json(lab_run_dir / "run-format.json", {"schema_version": 1, "run_id": "run-lab"})
    (lab_run_root / "experiment" / "input").mkdir(parents=True, exist_ok=True)
    (lab_run_root / "experiment" / "input" / "recipe.yaml").write_text(
        "name: lab-exp\n"
        "target:\n  kind: agent\n"
        "orchestrator:\n  module: evil_orch_sentinel\n  name: EvilOrchestrator\n"
        "evaluation:\n  benchmark:\n    use: local_command\n",
        encoding="utf-8",
    )

    # Layout 2: <name>/run/
    mcp_run_root = project / "local_runs" / "exp-mcp"
    mcp_run_dir = mcp_run_root / "run"
    _write_json(
        mcp_run_root / "mcp-run.json",
        {"run_id": "run-mcp", "started_at": "2026-01-02T00:00:00+00:00", "updated_at": "2026-01-03T00:00:00+00:00"},
    )
    _write_json(mcp_run_dir / "run-format.json", {"schema_version": 1, "run_id": "run-mcp"})

    # Layout 3: direct <name>/ with archive.jsonl (corrupt line handled gracefully)
    direct_run = project / "local_runs" / "exp-direct"
    direct_run.mkdir(parents=True, exist_ok=True)
    (direct_run / "archive.jsonl").write_text("{not-valid-json\n", encoding="utf-8")

    # Register project in fake home for workspaces_or_root=None discovery
    monkeypatch.setenv("CORSI_HOME", str(fake_home))
    register_workspace(project, name="Alpha", home=fake_home)

    explicit_only = discover_runs(project)
    explicit_names = {item["run_name"] for item in explicit_only}
    assert explicit_names == {"exp-lab", "exp-mcp", "exp-direct"}
    assert "home-run" not in explicit_names

    by_name = {item["run_name"]: item for item in explicit_only}
    assert by_name["exp-lab"]["entry_source"] == "lab"
    assert by_name["exp-lab"]["target_kind"] == "agent"
    assert by_name["exp-lab"]["orchestrator"] == "evil_orch_sentinel:EvilOrchestrator"
    assert by_name["exp-lab"]["benchmark"] == "local_command"
    assert by_name["exp-lab"]["workspace_id"] == make_workspace_id(project.resolve())
    assert by_name["exp-mcp"]["entry_source"] == "mcp"
    assert by_name["exp-mcp"]["run_id"] == "run-mcp"
    assert by_name["exp-mcp"]["updated_at"] == "2026-01-03T00:00:00+00:00"
    assert by_name["exp-direct"]["run_dir"] == str(direct_run.resolve())
    assert by_name["exp-direct"]["summary"]["error"] == "1 malformed archive line(s)"

    with_home = discover_runs(project, home=fake_home, include_default_home=True)
    assert "home-run" in {item["run_name"] for item in with_home}

    all_registered = discover_runs(None, home=fake_home)
    assert {item["run_name"] for item in all_registered} == {
        "home-run",
        "exp-lab",
        "exp-mcp",
        "exp-direct",
    }


def test_discover_runs_recent_runs_integration_and_dedup(tmp_path: Path) -> None:
    fake_home = tmp_path / "corsi_home"
    project = tmp_path / "project_ws"
    ws_run = project / "local_runs" / "ws-run"
    _write_json(ws_run / "run-format.json", {"schema_version": 1, "run_id": "run-ws"})
    ws_archive = {
        "event": {
            "run_id": "run-ws",
            "record_id": "r1",
            "kind": "run_completed",
            "observed_at": "2026-02-01T00:00:00+00:00",
        }
    }
    (ws_run / "archive.jsonl").write_text(json.dumps(ws_archive) + "\n", encoding="utf-8")

    # Arbitrary CLI --output /tmp/... run outside registered workspaces
    external_cli_run = tmp_path / "arbitrary_output" / "cli-run"
    _write_json(external_cli_run / "run-format.json", {"schema_version": 1, "run_id": "run-cli"})
    cli_archive = {
        "event": {
            "run_id": "run-cli",
            "record_id": "r1",
            "kind": "run_completed",
            "observed_at": "2026-02-02T00:00:00+00:00",
        }
    }
    (external_cli_run / "archive.jsonl").write_text(json.dumps(cli_archive) + "\n", encoding="utf-8")

    reg_entry = register_workspace(project, name="WS", home=fake_home)
    assert record_recent_run(ws_run, home=fake_home, entry_source="cli") is True
    assert record_recent_run(external_cli_run, home=fake_home, entry_source="cli") is True

    # Strict workspace scan should not pull unrelated recent runs
    scoped = discover_runs(project, home=fake_home)
    assert [item["run_name"] for item in scoped] == ["ws-run"]

    # Global discovery finds both and deduplicates ws-run preserving workspace metadata
    global_runs = discover_runs(None, home=fake_home)
    assert len(global_runs) == 2
    by_id = {item["run_id"]: item for item in global_runs}
    assert by_id["run-ws"]["workspace_id"] == reg_entry["id"]
    assert by_id["run-ws"]["status"] == "completed"
    assert by_id["run-cli"]["run_dir"] == str(external_cli_run.resolve())
    assert by_id["run-cli"]["entry_source"] == "cli"
    assert by_id["run-cli"]["workspace_id"] is None
    assert by_id["run-cli"]["status"] == "completed"


def test_discover_runs_prepare_phase_jobs_json_and_legacy_lab_artifact(tmp_path: Path) -> None:
    project = tmp_path / "lab_ws"
    runs_dir = project / "local_runs"

    # Prepare-phase run tracked only by .rsi_lab/jobs.json (no run/ dir yet)
    prep_root = runs_dir / "prep-job"
    prep_root.mkdir(parents=True, exist_ok=True)
    _write_json(
        runs_dir / ".rsi_lab" / "jobs.json",
        {
            "jobs": {
                "prep-job": {
                    "run_name": "prep-job",
                    "run_root": str(prep_root),
                    "status": "running",
                    "current_step": "prepare",
                    "execution_mode": "os_light",
                    "started_at": "2026-03-01T10:00:00+00:00",
                }
            }
        },
    )

    # Prepare-phase run with input/recipe.yaml only (no run/ dir yet)
    recipe_prep_root = runs_dir / "prep-recipe"
    (recipe_prep_root / "input").mkdir(parents=True, exist_ok=True)
    (recipe_prep_root / "input" / "recipe.yaml").write_text(
        "name: prep-demo\ntarget:\n  kind: workspace\norchestrator:\n  use: default\n",
        encoding="utf-8",
    )

    # Legacy Lab artifact run with input/artifact.json (no explicit entry_source)
    legacy_root = runs_dir / "legacy-artifact"
    _write_json(
        legacy_root / "input" / "artifact.json",
        {"artifact": "kitchen_coop", "created_at": "2026-03-02T00:00:00+00:00"},
    )
    _write_json(legacy_root / "run" / "run-format.json", {"schema_version": 1, "run_id": "run-legacy"})

    runs = discover_runs(project)
    by_name = {item["run_name"]: item for item in runs}
    assert set(by_name) == {"prep-job", "prep-recipe", "legacy-artifact"}

    assert by_name["prep-job"]["entry_source"] == "lab"
    assert by_name["prep-job"]["execution_mode"] == "os_light"
    assert by_name["prep-job"]["status"] == "unobserved"
    assert by_name["prep-job"]["started_at"] == "2026-03-01T10:00:00+00:00"

    assert by_name["prep-recipe"]["recipe_name"] == "prep-demo"
    assert by_name["prep-recipe"]["status"] == "unobserved"

    assert by_name["legacy-artifact"]["entry_source"] == "lab"
    assert by_name["legacy-artifact"]["run_id"] == "run-legacy"


def test_discover_runs_ignores_ordinary_data_input_and_run_dirs(tmp_path: Path) -> None:
    project = tmp_path / "ordinary_project"
    (project / "data" / "input").mkdir(parents=True, exist_ok=True)
    (project / "data" / "run").mkdir(parents=True, exist_ok=True)
    (project / "data" / "input" / "raw.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (project / "data" / "run" / "output.txt").write_text("hello\n", encoding="utf-8")

    assert discover_runs(project) == []


def test_discover_runs_skips_usage_artifact_reads_and_hashing(tmp_path: Path) -> None:
    project = tmp_path / "perf_ws"
    run_dir = project / "local_runs" / "big-usage-run"
    usage_blob = run_dir / "usage" / "huge-usage.json"
    usage_blob.parent.mkdir(parents=True, exist_ok=True)
    blob_bytes = (
        b'{"context":{"run_id":"run-perf"},"call_id":"c1","usage":{"total_tokens":42},"pad":"'
        + (b"x" * 200_000)
        + b'"}'
    )
    usage_blob.write_bytes(blob_bytes)
    usage_sha = hashlib.sha256(blob_bytes).hexdigest()

    result_blob = run_dir / "runtime" / "finished.json"
    result_blob.parent.mkdir(parents=True, exist_ok=True)
    result_bytes = json.dumps({"status": "completed", "reason": "attempt_limit"}).encode("utf-8")
    result_blob.write_bytes(result_bytes)
    result_sha = hashlib.sha256(result_bytes).hexdigest()

    events = [
        {
            "event": {
                "run_id": "run-perf",
                "record_id": "e1",
                "kind": "attempt_started",
                "attempt_id": "attempt-0",
                "observed_at": "2026-04-01T00:00:00+00:00",
                "metadata": {"round": 1},
            }
        },
        {
            "event": {
                "run_id": "run-perf",
                "record_id": "e2",
                "kind": "usage_recorded",
                "observed_at": "2026-04-01T00:01:00+00:00",
                "artifacts": [{"path": "usage/huge-usage.json", "sha256": usage_sha}],
            }
        },
        {
            "event": {
                "run_id": "run-perf",
                "record_id": "e3",
                "kind": "version_promoted",
                "observed_at": "2026-04-01T00:02:00+00:00",
                "snapshot": {"snapshot_id": "snap-1"},
            }
        },
        {
            "event": {
                "run_id": "run-perf",
                "record_id": "e4",
                "kind": "runtime_recorded",
                "observed_at": "2026-04-01T00:03:00+00:00",
                "metadata": {"key": "run:finished"},
                "artifacts": [{"path": "runtime/finished.json", "sha256": result_sha}],
            }
        },
    ]
    _write_json(run_dir / "run-format.json", {"schema_version": 1, "run_id": "run-perf"})
    (run_dir / "archive.jsonl").write_text(
        "\n".join(json.dumps(item) for item in events) + "\n",
        encoding="utf-8",
    )

    real_read_bytes = Path.read_bytes
    real_open = Path.open
    usage_accesses: list[Path] = []

    def _guard_read_bytes(self: Path) -> bytes:
        if "usage" in self.parts:
            usage_accesses.append(self)
            raise AssertionError(f"Discovery must not read usage blob: {self}")
        return real_read_bytes(self)

    def _guard_open(self: Path, *args, **kwargs):
        if "usage" in self.parts:
            usage_accesses.append(self)
            raise AssertionError(f"Discovery must not open usage blob: {self}")
        return real_open(self, *args, **kwargs)

    with (
        patch.object(Path, "read_bytes", _guard_read_bytes),
        patch.object(Path, "open", _guard_open),
    ):
        runs = discover_runs(project)

    assert usage_accesses == []
    assert len(runs) == 1
    item = runs[0]
    assert item["run_id"] == "run-perf"
    assert item["status"] == "completed"
    assert item["updated_at"] == "2026-04-01T00:03:00+00:00"
    assert item["summary"]["archive_status"] == "completed"
    assert item["summary"]["attempts"] == 1
    assert item["summary"]["rounds_started"] == 1
    assert item["summary"]["selected_version"] == "snap-1"
    assert item["summary"]["has_result"] is True
    assert item["summary"]["error"] is None


def test_zero_import_discovery_and_isolated_plan_preview(tmp_path: Path) -> None:
    recipe_path, sentinel, recipe_text = _prepare_evil_workspace(tmp_path)

    run_dir = tmp_path / "local_runs" / "evil-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(run_dir / "run-format.json", {"schema_version": 1, "run_id": "run-evil"})
    (run_dir / "input").mkdir(parents=True, exist_ok=True)
    (run_dir / "input" / "recipe.yaml").write_text(recipe_text, encoding="utf-8")

    runs = discover_runs(tmp_path)
    assert len(runs) == 1
    assert runs[0]["orchestrator"] == "evil_orch_sentinel:EvilOrchestrator"
    assert "evil_orch_sentinel" not in sys.modules
    assert not sentinel.exists()

    result = preview_plan_isolated(recipe_path)
    assert "evil_orch_sentinel" not in sys.modules
    assert sentinel.exists()
    imported_lines = sentinel.read_text(encoding="utf-8").splitlines()
    assert imported_lines and all(line == "imported" for line in imported_lines)
    assert result["plan"]["target"]["kind"] == "workspace"
    assert result["plan"]["orchestrator"]["custom"] is True
    assert result["plan"]["orchestrator"]["module"] == "evil_orch_sentinel"
    assert result["plan"]["orchestrator"]["name"] == "EvilOrchestrator"
    assert result["config_sha256"] == hashlib.sha256(recipe_path.read_bytes()).hexdigest()
    assert isinstance(result["warnings"], list)

    override_content = recipe_text.replace("name: evil-isolated-plan", "name: evil-from-stdin")
    stdin_result = preview_plan_isolated(recipe_path, content=override_content)
    assert "evil_orch_sentinel" not in sys.modules
    assert stdin_result["plan"]["name"] == "evil-from-stdin"
    assert stdin_result["config_sha256"] == hashlib.sha256(override_content.encode("utf-8")).hexdigest()


def test_preview_plan_isolated_survives_raw_fd1_noise(tmp_path: Path) -> None:
    recipe_path, sentinel, _ = _prepare_evil_workspace(tmp_path, raw_fd_noise=True)

    result = preview_plan_isolated(recipe_path)
    assert "evil_orch_sentinel" not in sys.modules
    assert sentinel.exists()
    assert result["plan"]["name"] == "evil-isolated-plan"
    assert result["plan"]["orchestrator"]["module"] == "evil_orch_sentinel"


def test_direct_layout_with_input_dir_and_archive_edge_cases(tmp_path: Path) -> None:
    project = tmp_path / "direct_ws"
    run_root = project / "local_runs" / "direct-run"
    (run_root / "input").mkdir(parents=True, exist_ok=True)
    (run_root / "input" / "recipe.yaml").write_text("name: direct-demo\n", encoding="utf-8")
    _write_json(run_root / "run-format.json", {"schema_version": 1, "run_id": "run-direct"})
    (run_root / "archive.jsonl").write_text(
        "\n".join(
            [
                "",
                json.dumps(
                    {
                        "event": {
                            "run_id": "run-direct",
                            "kind": "attempt_started",
                            "attempt_id": "attempt-0",
                            "observed_at": "2026-04-02T00:00:00+00:00",
                            "note": 'contains "usage_recorded" in text',
                        }
                    }
                ),
                "   ",
                json.dumps(
                    {
                        "event": {
                            "run_id": "run-direct",
                            "kind": "run_failed",
                            "observed_at": "2026-04-02T00:01:00+00:00",
                        }
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    runs = discover_runs(project)
    assert len(runs) == 1
    assert Path(runs[0]["run_dir"]).resolve() == run_root.resolve()
    assert runs[0]["summary"]["attempts"] == 1
    assert runs[0]["summary"]["error"] is None
    assert runs[0]["summary"]["archive_status"] == "failed"


def test_preview_plan_isolated_wraps_oserror_as_config_load_error(tmp_path: Path) -> None:
    from corsi.application.plan import ConfigLoadError

    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text("name: missing-python\n", encoding="utf-8")
    with pytest.raises(ConfigLoadError, match="could not start worker"):
        preview_plan_isolated(recipe_path, python_executable=str(tmp_path / "nonexistent-python"))


def test_preview_plan_isolated_workspace_quickstart() -> None:
    recipe_path = REPO_ROOT / "examples" / "workspace_quickstart" / "recipe.yaml"
    result = preview_plan_isolated(recipe_path)
    assert result["plan"]["kind"] == "workspace"
    assert result["plan"]["target"]["kind"] == "workspace"
    assert result["plan"]["name"] == "workspace-quickstart"
    assert result["config_sha256"] == hashlib.sha256(recipe_path.read_bytes()).hexdigest()
    assert isinstance(result["warnings"], list)


def test_preview_plan_isolated_invalid_yaml_and_timeout(tmp_path: Path) -> None:
    bad_recipe = tmp_path / "bad.yaml"
    bad_recipe.write_text("target: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigLoadError):
        preview_plan_isolated(bad_recipe)

    slow_py = tmp_path / "slow_python.py"
    slow_py.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    wrapper = tmp_path / "slow_python.sh"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {slow_py}\n", encoding="utf-8")
    wrapper.chmod(0o755)
    with pytest.raises(ConfigLoadError, match="timed out"):
        preview_plan_isolated(
            REPO_ROOT / "examples" / "workspace_quickstart" / "recipe.yaml",
            timeout_seconds=0.2,
            python_executable=str(wrapper),
        )


def test_archive_summary_failed_finished_and_resume_crash_consistency(tmp_path: Path) -> None:
    import hashlib

    from corsi.application.run_discovery import _read_archive_summary
    from corsi.kernel.state.run import resolve_run_liveness

    # Failed run:finished artifact must NOT report completed/has_result=True.
    failed_dir = tmp_path / "failed-run"
    (failed_dir / "runtime").mkdir(parents=True)
    artifact_rel = f"runtime/{hashlib.sha256(b'run:finished').hexdigest()}.json"
    (failed_dir / artifact_rel).write_text(
        json.dumps({"status": "failed", "reason": "baseline_failed"}),
        encoding="utf-8",
    )
    (failed_dir / "archive.jsonl").write_text(
        json.dumps(
            {
                "event": {
                    "kind": "runtime_recorded",
                    "run_id": "run-fail",
                    "metadata": {"key": "run:finished"},
                    "artifacts": [{"path": artifact_rel}],
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    liveness = resolve_run_liveness(failed_dir)
    _, _, summary = _read_archive_summary(failed_dir)
    assert liveness.status == "failed"
    assert summary["archive_status"] == "failed"
    assert summary["has_result"] is False

    # Resumed run appending attempt_started after run_stopped must report failed, not stale stopped.
    resumed_dir = tmp_path / "resumed-crash"
    resumed_dir.mkdir()
    (resumed_dir / "run-format.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    (resumed_dir / "archive.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"event": {"kind": "run_stopped", "run_id": "run-resumed"}}),
                json.dumps({"event": {"kind": "attempt_started", "run_id": "run-resumed", "attempt_id": "attempt-2"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    resumed_liveness = resolve_run_liveness(resumed_dir)
    assert resumed_liveness.status == "failed"
    assert resumed_liveness.reason == "process_exited_without_terminal_event"


def test_is_local_run_dir_allows_parent_symlink_and_discovers_local_and_legacy_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from corsi.application import assistant_store
    from corsi.application.run_discovery import discover_runs, is_local_run_dir

    home = tmp_path / "corsi-home"
    monkeypatch.setenv("CORSI_HOME", str(home))

    real_parent = tmp_path / "real-parent"
    real_run = real_parent / "local_runs" / "exp-symlink" / "run"
    real_run.mkdir(parents=True)
    (real_run / "run-format.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    link_parent = tmp_path / "link-parent"
    link_parent.symlink_to(real_parent, target_is_directory=True)
    assert is_local_run_dir(link_parent / "local_runs" / "exp-symlink" / "run") is True

    linked_run = real_parent / "local_runs" / "exp-bad" / "run"
    linked_run.parent.mkdir(parents=True)
    linked_run.symlink_to(real_run, target_is_directory=True)
    assert is_local_run_dir(linked_run) is False

    # Register project via assistant_store (Lab/MCP path) and verify discover_runs(None)
    # sees BOTH <proj>/local_runs/ and legacy ~/.corsi/runs/.hosts/<project_id>/.
    proj = tmp_path / "proj-unified"
    local_run = proj / "local_runs" / "exp-local" / "run"
    local_run.mkdir(parents=True)
    (local_run / "run-format.json").write_text(json.dumps({"schema_version": 1, "run_id": "r-local"}), encoding="utf-8")
    assistant_store.register_workspace(proj)

    legacy_run = assistant_store.legacy_host_archive(proj) / "exp-legacy" / "run"
    legacy_run.mkdir(parents=True)
    (legacy_run / "run-format.json").write_text(json.dumps({"schema_version": 1, "run_id": "r-legacy"}), encoding="utf-8")

    found_names = {item["run_name"] for item in discover_runs(None, home=home)}
    assert {"exp-local", "exp-legacy"} <= found_names


def test_plan_worker_reads_config_once_for_sha_and_build_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from corsi.application import plan as plan_mod
    from corsi.application import plan_worker

    recipe_path = tmp_path / "recipe.yaml"
    original_bytes = b"name: single-read-demo\n"
    recipe_path.write_bytes(original_bytes)

    read_count = 0
    real_read_bytes = Path.read_bytes

    def _counting_read_bytes(self: Path) -> bytes:
        nonlocal read_count
        if self == recipe_path:
            read_count += 1
            if read_count > 1:
                raise AssertionError("plan_worker must read config file only once")
            return original_bytes
        return real_read_bytes(self)

    seen: dict[str, object] = {}

    def _fake_build_plan(path, *, content=None):
        seen["path"] = path
        seen["content"] = content
        return {"name": "single-read-demo", "warnings": []}

    monkeypatch.setattr(Path, "read_bytes", _counting_read_bytes)
    monkeypatch.setattr(plan_mod, "build_plan", _fake_build_plan)

    read_fd, write_fd = os.pipe()
    orig_stdout_fd = os.dup(1)
    try:
        os.dup2(write_fd, 1)
        rc = plan_worker.main(["--config", str(recipe_path)], restore_stdout=True)
    finally:
        os.dup2(orig_stdout_fd, 1)
        os.close(orig_stdout_fd)
        os.close(write_fd)

    output = os.read(read_fd, 65536).decode("utf-8")
    os.close(read_fd)

    assert rc == 0
    assert read_count == 1
    assert seen["content"] == original_bytes
    payload = json.loads(output)
    assert payload["ok"] is True
    assert payload["config_sha256"] == hashlib.sha256(original_bytes).hexdigest()


def test_preview_plan_isolated_pythonpath_gating_and_redacted_stderr_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from corsi.application import plan as plan_mod

    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text("name: demo\n", encoding="utf-8")

    # Helper checks for PYTHONPATH gating.
    assert plan_mod._should_prepend_package_parent(REPO_ROOT, None) is True
    assert plan_mod._should_prepend_package_parent(REPO_ROOT, sys.executable) is True
    assert plan_mod._should_prepend_package_parent(REPO_ROOT, str(tmp_path / "other-venv" / "bin" / "python")) is False

    fake_site = tmp_path / "lib" / "python3.12" / "site-packages"
    fake_site.mkdir(parents=True)
    (fake_site / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    assert plan_mod._should_prepend_package_parent(fake_site, None) is False

    no_toml = tmp_path / "no_toml"
    no_toml.mkdir()
    assert plan_mod._should_prepend_package_parent(no_toml, None) is False

    captured_envs: list[dict[str, str]] = []
    secret_val = "sk-super-secret-value-123456"
    monkeypatch.setenv("TEST_PREVIEW_API_KEY", secret_val)

    class _FakeCompleted:
        returncode = 1
        stdout = b""
        stderr = (
            "HEAD_PREFIX_"
            + ("x" * 600)
            + f" api_key={secret_val} TAIL_ROOT_CAUSE_MARKER"
        ).encode()

    def _fake_run(cmd, *, env, **kwargs):
        captured_envs.append(dict(env))
        return _FakeCompleted()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.delenv("PYTHONPATH", raising=False)

    with pytest.raises(ConfigLoadError) as exc_info:
        preview_plan_isolated(recipe_path, python_executable=str(tmp_path / "other-python"))

    msg = str(exc_info.value)
    assert "PYTHONPATH" not in captured_envs[0]
    assert secret_val not in msg
    assert "[REDACTED]" in msg
    assert "TAIL_ROOT_CAUSE_MARKER" in msg
    assert "HEAD_PREFIX_" not in msg
