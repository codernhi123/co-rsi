# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify standalone Dockerfiles, deterministic archives, example fetch CLI, and workspace_quickstart."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile

import pytest

from corsi import __version__
from corsi.adapters.benchmark.local_command import LocalCommandBenchmark
from corsi.adapters.target.command import LocalCommandTarget
from corsi.application.catalog.fetch import fetch_example, safe_extract_tar_gz
from corsi.cli import main as cli_main
from corsi.contracts.benchmark import Task
from scripts.build_example_archives import build_all
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def _make_tar_gz(entries: list[tuple[str, bytes | None, str]]) -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                archive.addfile(info)
            else:
                payload = data or b""
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
    return gzip.compress(stream.getvalue(), mtime=0)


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


def test_build_example_archives_check_and_reproducibility(tmp_path):
    checked = build_all(output_dir=tmp_path / "unused", version=__version__, check_only=True)
    assert "workspace_quickstart" in checked["checked"]

    first_dir = tmp_path / "out1"
    second_dir = tmp_path / "out2"
    m1 = build_all(output_dir=first_dir, version="0.1.0", selected=["workspace_quickstart"])
    m2 = build_all(output_dir=second_dir, version="0.1.0", selected=["workspace_quickstart"])

    archive_name = m1["examples"]["workspace_quickstart"]["archive"]
    assert archive_name == "corsi-example-workspace_quickstart-0.1.0.tar.gz"
    assert (first_dir / archive_name).read_bytes() == (second_dir / archive_name).read_bytes()
    assert m1["examples"]["workspace_quickstart"]["sha256"] == m2["examples"]["workspace_quickstart"]["sha256"]
    sums = (first_dir / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert f"{m1['examples']['workspace_quickstart']['sha256']}  {archive_name}" in sums


def test_cli_example_list_show_fetch_and_security_guards(tmp_path, capsys):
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

    archive_dir = tmp_path / "releases"
    build_all(output_dir=archive_dir, version="0.1.0", selected=["workspace_quickstart"])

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
                str(archive_dir),
                "--format",
                "json",
            ]
        )
        == 0
    )
    fetched = json.loads(capsys.readouterr().out)
    assert fetched["required_files_verified"] is True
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
                "--version",
                "0.1.0",
                "--source",
                str(archive_dir),
                "--format",
                "json",
            ]
        )
        == 2
    )
    capsys.readouterr()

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
                str(archive_dir),
                "--force",
                "--format",
                "json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # SHA-256 mismatch is rejected before unpacking
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        fetch_example(
            "workspace_quickstart",
            dest=tmp_path / "bad-sha",
            version="0.1.0",
            source=str(archive_dir),
            expected_sha256="0" * 64,
        )

    # Path traversal and symlink tar entries are rejected
    traversal = _make_tar_gz([("workspace_quickstart/../../escape.txt", b"oops", "file")])
    with pytest.raises(ValueError, match="Path traversal"):
        safe_extract_tar_gz(traversal, tmp_path / "trav", expected_prefix="workspace_quickstart")

    symlink_tar = _make_tar_gz([("workspace_quickstart/leak", None, "symlink")])
    with pytest.raises(ValueError, match="Forbidden link"):
        safe_extract_tar_gz(symlink_tar, tmp_path / "sym", expected_prefix="workspace_quickstart")


def test_fetched_workspace_quickstart_plans_and_scores_out_of_repo(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "dummy-key-for-offline-eval")
    archive_dir = tmp_path / "releases"
    build_all(output_dir=archive_dir, version="0.1.0", selected=["workspace_quickstart"])
    workspace = tmp_path / "ws-demo"
    fetch_example(
        "workspace_quickstart",
        dest=workspace,
        version="0.1.0",
        source=str(archive_dir),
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
