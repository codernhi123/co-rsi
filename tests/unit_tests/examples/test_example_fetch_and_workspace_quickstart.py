# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify standalone Dockerfiles, Git sparse example fetch CLI, fallbacks, and workspace_quickstart."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from corsi.adapters.benchmark.local_command import LocalCommandBenchmark
from corsi.adapters.target.command import LocalCommandTarget
from corsi.application.catalog import fetch as fetch_mod
from corsi.application.catalog.fetch import fetch_example, resolve_fetch_ref
from corsi.cli import main as cli_main
from corsi.contracts.benchmark import Task
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def _make_example_git_repo(repo_dir: Path, *, tag: str = "v0.1.0", omit_file: str | None = None) -> str:
    git_bin = shutil.which("git")
    assert git_bin is not None
    repo_dir.mkdir(parents=True, exist_ok=True)
    ws_dst = repo_dir / "examples" / "workspace_quickstart"
    shutil.copytree(PROJECT / "examples" / "workspace_quickstart", ws_dst)
    if omit_file:
        (ws_dst / omit_file).unlink()
    env = dict(os.environ)
    for git_var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(git_var, None)
    env["GIT_AUTHOR_NAME"] = "Test User"
    env["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
    env["GIT_COMMITTER_NAME"] = "Test User"
    env["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
    subprocess.run([git_bin, "init", "-q"], cwd=repo_dir, env=env, check=True)
    subprocess.run([git_bin, "symbolic-ref", "HEAD", "refs/heads/develop"], cwd=repo_dir, env=env, check=True)
    subprocess.run(
        [git_bin, "config", "uploadpack.allowTipSHA1InWant", "true"], cwd=repo_dir, env=env, check=True
    )
    subprocess.run(
        [git_bin, "config", "uploadpack.allowReachableSHA1InWant", "true"], cwd=repo_dir, env=env, check=True
    )
    subprocess.run(
        [git_bin, "config", "uploadpack.allowAnySHA1InWant", "true"], cwd=repo_dir, env=env, check=True
    )
    subprocess.run([git_bin, "add", "examples"], cwd=repo_dir, env=env, check=True)
    subprocess.run([git_bin, "commit", "-q", "-m", "add workspace_quickstart"], cwd=repo_dir, env=env, check=True)
    subprocess.run([git_bin, "tag", tag], cwd=repo_dir, env=env, check=True)
    return subprocess.run(
        [git_bin, "rev-parse", "HEAD"],
        cwd=repo_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class _MemoryPrepareContext:
    def __init__(self):
        self.files: dict[str, bytes] = {}

    def _write(self, path: str, payload: bytes) -> dict[str, str]:
        self.files[path] = payload
        return {"path": path, "sha256": hashlib.sha256(payload).hexdigest()}

    def write_bytes(self, path: str, value: bytes) -> dict[str, str]:
        return self._write(path, value)

    def write_json(self, path: str, value: object) -> dict[str, str]:
        return self._write(path, json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8"))


class _MemoryRunContext:
    def __init__(self, artifacts: dict[str, bytes]):
        self.artifacts = dict(artifacts)

    def read_artifact(self, reference: dict[str, str]) -> bytes:
        return self.artifacts[reference["path"]]

    def write_artifact(self, path: str, value: bytes) -> dict[str, str]:
        self.artifacts[path] = value
        return {"path": path, "sha256": hashlib.sha256(value).hexdigest()}


@pytest.mark.parametrize("case", ["kitchen_coop", "tank_arena", "tetris_group", "werewolf_arena"])
def test_standalone_examples_place_dockerfiles_under_docker_subdirectory(case):
    case_dir = PROJECT / "examples" / case
    assert (case_dir / "docker" / "Dockerfile").is_file()
    assert not (case_dir / "plugin-runtime.Dockerfile").exists()
    assert not (case_dir / "Dockerfile").exists()
    assert (case_dir / "recipe-local.yaml").is_file()
    assert (case_dir / "recipe-container.yaml").is_file()
    assert not (case_dir / "recipe-liteagent.yaml").exists()
    assert not (case_dir / "recipe.yaml").exists()


def test_resolve_fetch_ref_handles_dev_release_override_and_conflict(monkeypatch):
    monkeypatch.setattr(fetch_mod, "__version__", "0.2.0.dev0")
    assert resolve_fetch_ref() == "develop"
    assert resolve_fetch_ref(version="0.1.0") == "v0.1.0"
    assert resolve_fetch_ref(version="v0.1.1") == "v0.1.1"
    assert resolve_fetch_ref(ref="main") == "main"

    monkeypatch.setattr(fetch_mod, "__version__", "0.1.0")
    assert resolve_fetch_ref() == "v0.1.0"

    with pytest.raises(ValueError, match="Cannot specify both --version and --ref"):
        resolve_fetch_ref(version="0.1.0", ref="develop")


def test_cli_example_list_show_fetch_git_sparse_and_guards(tmp_path, capsys):
    assert cli_main(["example", "list", "--maturity", "GA", "--format", "json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert {item["name"] for item in listed["examples"]} == {
        "hello_world",
        "searchqa",
        "aime",
        "workspace_quickstart",
    }

    assert cli_main(["example", "show", "workspace_quickstart", "--format", "json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["maturity"] == "GA"
    assert shown["distribution"] == "fetch"
    assert shown["target_kind"] == "workspace"

    repo_dir = tmp_path / "upstream-repo"
    commit_sha = _make_example_git_repo(repo_dir, tag="v0.1.0")

    dest = tmp_path / "fetched"
    assert (
        cli_main(
            [
                "example",
                "fetch",
                "workspace_quickstart",
                "--dest",
                str(dest),
                "--version",
                "0.1.0",
                "--source",
                str(repo_dir),
                "--format",
                "json",
            ]
        )
        == 0
    )
    fetched = json.loads(capsys.readouterr().out)
    assert fetched["required_files_verified"] is True
    assert fetched["ref"] == "v0.1.0"
    assert fetched["commit"] == commit_sha
    assert not (dest / ".git").exists()
    assert (dest / "recipe.yaml").is_file()
    assert (dest / "seed" / "solution.py").is_file()
    assert (dest / "src" / "benchmark.py").is_file()

    # Overwrite guard rejects non-empty directory unless --force is passed
    assert (
        cli_main(
            [
                "example",
                "fetch",
                "workspace_quickstart",
                "--dest",
                str(dest),
                "--ref",
                "develop",
                "--source",
                str(repo_dir),
                "--format",
                "json",
            ]
        )
        == 2
    )
    capsys.readouterr()

    # Exact commit SHA + --force overwrite succeeds
    assert (
        cli_main(
            [
                "example",
                "fetch",
                "workspace_quickstart",
                "--dest",
                str(dest),
                "--ref",
                commit_sha,
                "--source",
                str(repo_dir),
                "--force",
                "--format",
                "json",
            ]
        )
        == 0
    )
    refetched = json.loads(capsys.readouterr().out)
    assert refetched["commit"] == commit_sha

    # Invalid ref fails cleanly without leaving destination directory
    bad_dest = tmp_path / "bad-ref"
    with pytest.raises(RuntimeError, match="Failed to fetch ref"):
        fetch_example("workspace_quickstart", dest=bad_dest, ref="no-such-ref", source=str(repo_dir))
    assert not bad_dest.exists()


def test_fetch_falls_back_when_filter_is_unsupported(tmp_path, monkeypatch):
    repo_dir = tmp_path / "upstream-repo"
    commit_sha = _make_example_git_repo(repo_dir, tag="v0.1.0")
    real_run = subprocess.run
    seen_fetch_args: list[list[str]] = []

    def fake_run(argv, *args, **kwargs):
        if "fetch" in argv:
            seen_fetch_args.append(list(argv))
            if "--filter=blob:none" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    returncode=128,
                    stdout="",
                    stderr="fatal: server does not support --filter=blob:none",
                )
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(fetch_mod.subprocess, "run", fake_run)
    dest = tmp_path / "fallback-ws"
    result = fetch_example("workspace_quickstart", dest=dest, version="0.1.0", source=str(repo_dir))
    assert result["commit"] == commit_sha
    assert len(seen_fetch_args) == 2
    assert "--filter=blob:none" in seen_fetch_args[0]
    assert "--filter=blob:none" not in seen_fetch_args[1]
    assert (dest / "recipe.yaml").is_file()


def test_fetch_reports_clear_error_when_git_missing(tmp_path, monkeypatch):
    repo_dir = tmp_path / "upstream-repo"
    _make_example_git_repo(repo_dir, tag="v0.1.0")
    monkeypatch.setattr(fetch_mod.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="Git executable not found in PATH"):
        fetch_example("workspace_quickstart", dest=tmp_path / "no-git", version="0.1.0", source=str(repo_dir))


def test_fetch_local_dir_symlink_and_required_files_guards(tmp_path):
    plain_dir = tmp_path / "plain-local"
    shutil.copytree(PROJECT / "examples" / "workspace_quickstart", plain_dir)
    dest = tmp_path / "from-local"
    fetched = fetch_example("workspace_quickstart", dest=dest, source=str(plain_dir))
    assert fetched["ref"] is None
    assert fetched["commit"] is None
    assert (dest / "recipe.yaml").is_file()

    # Reject --ref / --version on non-Git local directory source
    with pytest.raises(ValueError, match="--ref and --version are only supported for Git repository sources"):
        fetch_example("workspace_quickstart", dest=tmp_path / "ref-local", ref="develop", source=str(plain_dir))
    with pytest.raises(ValueError, match="--ref and --version are only supported for Git repository sources"):
        fetch_example("workspace_quickstart", dest=tmp_path / "ver-local", version="0.1.0", source=str(plain_dir))

    # Reject symlink escaping local example directory
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    symlink_dir = tmp_path / "symlink-local"
    shutil.copytree(PROJECT / "examples" / "workspace_quickstart", symlink_dir)
    (symlink_dir / "leak.txt").symlink_to(outside)
    with pytest.raises(ValueError, match="Forbidden symlink"):
        fetch_example("workspace_quickstart", dest=tmp_path / "sym-dest", source=str(symlink_dir))

    # Missing required_files aborts without creating destination
    incomplete_repo = tmp_path / "incomplete-repo"
    _make_example_git_repo(incomplete_repo, tag="v0.1.0", omit_file="src/benchmark.py")
    incomplete_dest = tmp_path / "incomplete-dest"
    with pytest.raises(ValueError, match="missing required files"):
        fetch_example("workspace_quickstart", dest=incomplete_dest, version="0.1.0", source=str(incomplete_repo))
    assert not incomplete_dest.exists()


def test_fetch_local_worktree_copies_uncommitted_and_parent_examples_dir(tmp_path, monkeypatch):
    # Pre-tag release smoke: version is 0.1.0 with no v0.1.0 tag in the local Git repo
    repo_dir = tmp_path / "local-wt"
    _make_example_git_repo(repo_dir, tag="v0.0.1")
    marker = repo_dir / "examples" / "workspace_quickstart" / "UNCOMMITTED.txt"
    marker.write_text("live-worktree", encoding="utf-8")
    monkeypatch.setattr(fetch_mod, "__version__", "0.1.0")

    from_wt = fetch_example("workspace_quickstart", dest=tmp_path / "from-wt", source=str(repo_dir))
    assert from_wt["ref"] is None
    assert from_wt["commit"] is None
    assert (tmp_path / "from-wt" / "UNCOMMITTED.txt").read_text(encoding="utf-8") == "live-worktree"

    from_parent = fetch_example(
        "workspace_quickstart",
        dest=tmp_path / "from-parent",
        source=str(repo_dir / "examples"),
    )
    assert from_parent["ref"] is None
    assert from_parent["commit"] is None
    assert (tmp_path / "from-parent" / "UNCOMMITTED.txt").read_text(encoding="utf-8") == "live-worktree"


def test_fetch_rejects_leading_dash_option_injection(tmp_path):
    with pytest.raises(ValueError, match="must not start with '-'"):
        resolve_fetch_ref(ref="--all")
    with pytest.raises(ValueError, match="must not start with '-'"):
        resolve_fetch_ref(version="--bad")
    with pytest.raises(ValueError, match="must not start with '-'"):
        fetch_example("workspace_quickstart", dest=tmp_path / "bad-src", source="-evil")


def test_fetched_workspace_quickstart_plans_and_scores_out_of_repo(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "dummy-key-for-offline-eval")
    repo_dir = tmp_path / "upstream-repo"
    _make_example_git_repo(repo_dir, tag="v0.1.0")
    workspace = tmp_path / "ws-demo"
    fetch_example(
        "workspace_quickstart",
        dest=workspace,
        version="0.1.0",
        source=str(repo_dir),
    )

    # 1. Read-only `corsi plan` works cleanly outside the CO-RSI source repository
    assert cli_main(["plan", "--config", str(workspace / "recipe.yaml"), "--format", "json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["status"] == "planned"
    assert plan["kind"] == "workspace"
    assert plan["scope"]["editable"] == ["solution.py"]
    assert plan["evaluation"]["benchmark"] == "LocalCommandBenchmark"
    assert plan["environment"]["broker_required"] is False

    # 2. LocalCommandBenchmark + LocalCommandTarget discriminate seed vs fixed solution
    prep_ctx = _MemoryPrepareContext()
    config = LocalCommandBenchmark.resolve_config({"script": "src/benchmark.py"}, base_dir=workspace)
    prepared = LocalCommandBenchmark.prepare(config, prep_ctx)
    grader = LocalCommandBenchmark.create(prepared, _MemoryRunContext(prep_ctx.files))

    target = LocalCommandTarget(tmp_path / "target-run", {"command": ["python3", "solution.py"]})
    seed_dir = workspace / "seed"
    improved_dir = tmp_path / "improved-candidate"
    improved_dir.mkdir(parents=True)
    (improved_dir / "solution.py").write_text(
        """
import json
import sys

def normalize_records(records):
    winners = {}
    tags = {}
    for raw in records:
        if raw.get("active") is False:
            continue
        rid = str(raw.get("id", "")).strip().lower()
        name = " ".join(str(raw.get("name", "")).split())
        if not rid or not name:
            continue
        priority = int(raw.get("priority", 0))
        updated_at = str(raw.get("updated_at", "")).strip()
        cleaned = {str(t).strip().lower() for t in (raw.get("tags") or []) if str(t).strip()}
        tags.setdefault(rid, set()).update(cleaned)
        rank = (priority, updated_at)
        if rid not in winners or rank > winners[rid][0]:
            winners[rid] = (rank, {"id": rid, "name": name, "priority": priority, "updated_at": updated_at})
    out = [{**v[1], "tags": sorted(tags[k])} for k, v in winners.items()]
    out.sort(key=lambda item: (-item["priority"], item["id"]))
    return {"records": out, "count": len(out), "total_priority": sum(x["priority"] for x in out)}

payload = json.load(sys.stdin)
pub = payload.get("public_input") if isinstance(payload.get("public_input"), dict) else payload
sys.stdout.write(json.dumps(normalize_records(list(pub.get("records") or [])), ensure_ascii=False))
""".lstrip(),
        encoding="utf-8",
    )

    seed_scores = []
    fixed_scores = []
    for raw_task in prepared["tasks"]:
        task = Task(
            task_id=raw_task["task_id"],
            content_id=raw_task["content_id"],
            split=raw_task["split"],
            public_input=raw_task["public_input"],
        )
        seed_res = target.run_candidate(seed_dir, "snap-seed", task, timeout=10)
        fixed_res = target.run_candidate(improved_dir, "snap-fixed", task, timeout=10)
        seed_scores.append(grader.grade(task, seed_res, timeout=10)["scores"]["score"])
        fixed_scores.append(grader.grade(task, fixed_res, timeout=10)["scores"]["score"])

    assert sum(seed_scores) / len(seed_scores) < 1.0
    assert all(score == 1.0 for score in fixed_scores)


def test_cli_example_show_and_fetch_text_output(tmp_path, capsys):
    assert cli_main(["example", "show", "workspace_quickstart"]) == 0
    show_out = capsys.readouterr().out
    assert "Name: workspace_quickstart" in show_out
    assert "Archive:" not in show_out

    repo_dir = tmp_path / "upstream-repo"
    commit_sha = _make_example_git_repo(repo_dir, tag="v0.1.0")

    text_git_dest = tmp_path / "text-git-dest"
    assert (
        cli_main(
            [
                "example",
                "fetch",
                "workspace_quickstart",
                "--dest",
                str(text_git_dest),
                "--version",
                "0.1.0",
                "--source",
                str(repo_dir),
            ]
        )
        == 0
    )
    git_out = capsys.readouterr().out
    assert "Fetched workspace_quickstart" in git_out
    assert "destination:" in git_out
    assert "ref: v0.1.0" in git_out
    assert f"commit: {commit_sha}" in git_out
    assert "source:" in git_out
    assert "sha256:" not in git_out

    text_local_dest = tmp_path / "text-local-dest"
    assert (
        cli_main(
            [
                "example",
                "fetch",
                "workspace_quickstart",
                "--dest",
                str(text_local_dest),
                "--source",
                str(repo_dir / "examples"),
            ]
        )
        == 0
    )
    local_out = capsys.readouterr().out
    assert "destination:" in local_out
    assert "source:" in local_out
    assert "sha256:" not in local_out
    assert "ref:" not in local_out
    assert "commit:" not in local_out


def test_fetch_isolates_git_env_and_rejects_unrelated_readme_dir(tmp_path, monkeypatch):
    repo_dir = tmp_path / "upstream-repo"
    commit_sha = _make_example_git_repo(repo_dir, tag="v0.1.0")
    bogus_git_dir = tmp_path / "bogus-git-dir"
    bogus_git_dir.mkdir()
    monkeypatch.setenv("GIT_DIR", str(bogus_git_dir))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "bogus-wt"))
    dest = tmp_path / "isolated-dest"
    fetched = fetch_example("workspace_quickstart", dest=dest, version="0.1.0", source=str(repo_dir))
    assert fetched["commit"] == commit_sha
    assert (dest / "recipe.yaml").is_file()

    unrelated = tmp_path / "unrelated-project"
    unrelated.mkdir()
    (unrelated / "README.md").write_text("# unrelated\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        fetch_example("appworld", dest=tmp_path / "bad-appworld", source=str(unrelated))
