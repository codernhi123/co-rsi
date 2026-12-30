# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Opt-in Linux Office rule parity. Requires proot, pinned WorkBuddy and pytest/openpyxl.

Set WB_OFFICE_ROOT to the extracted official dataset root and run with -m live_env.
The guest uses only a disposable root and system libraries. Use trusted inputs only:
proot redirects paths, it is not a security boundary for arbitrary candidate code.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.workbuddy_office.verifier import verify
from corsi.substrate.sandbox.payload import pack_directory_paths, safe_extract_tar

pytestmark = [
    pytest.mark.live_env,
    pytest.mark.skipif(
        not os.getenv("WB_OFFICE_ROOT") or not sys.platform.startswith("linux"),
        reason="requires Linux and WB_OFFICE_ROOT",
    ),
]


class _Guest:
    def __init__(self, root, candidate):
        self.root = root
        shutil.copytree(candidate, root / "workspace")
        (root / "tmp").mkdir()
        (root / "dev").mkdir()
        (root / "logs").mkdir()

    def run(self, argv, timeout=120):
        cmd = ["proot", "-r", str(self.root), "-w", "/workspace"]
        for mount in ("/usr", "/bin", "/lib", "/lib64", "/dev/null", "/dev/urandom", "/dev/random"):
            if Path(mount).exists():
                cmd.extend(["-b", mount])
        cmd.extend(["-b", f"{sys.prefix}:/python"])
        env = dict(
            PATH=os.environ["PATH"],
            HOME="/tmp",
            LANG="C.UTF-8",
            PYTHONDONTWRITEBYTECODE="1",
            LD_LIBRARY_PATH=os.environ.get("LD_LIBRARY_PATH", ""),
        )
        result = subprocess.run(
            [*cmd, "/usr/bin/env", "PATH=/python/bin:/usr/bin:/bin", *argv],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode not in (0, 2):
            pytest.fail(f"Guest failed: {result.stderr[-1000:]} {result.stdout[-1000:]}")
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr, timed_out=False)

    async def exec(self, handle, argv, *, command_id, timeout_sec):
        return self.run(argv, timeout_sec)

    async def copy_in(self, handle, raw, dest):
        assert dest == "/"
        safe_extract_tar(raw, self.root)

    async def copy_out(self, handle, paths):
        return pack_directory_paths(self.root, paths), {}

    def score(self):
        return json.loads((self.root / "logs/verifier/score.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("partial", [False, True])
def test_official_rule_parity(tmp_path, partial):
    from workbuddy_bench import judge

    task = Path(os.environ["WB_OFFICE_ROOT"]) / "tasks/analyst-forecast-extract-L3-018"
    candidate = tmp_path / "candidate"
    with tarfile.open(task / "environment/workspace.tar.gz") as archive:
        archive.extractall(candidate, filter="data")
    output = candidate / "output"
    output.mkdir(exist_ok=True)
    if partial:
        (output / "analyst_forecast_extract.json").write_text("{}", encoding="utf-8")
    direct = _Guest(tmp_path / "direct", candidate)
    bridge = _Guest(tmp_path / "bridge", candidate)
    shutil.copytree(task / "tests", direct.root / "tests")
    local = tmp_path / "dataset"
    shutil.copytree(task.parents[1] / "shared", local / "shared")
    shutil.copyfile(task.parents[1] / "dataset.toml", local / "dataset.toml")
    shutil.copytree(task / "tests", local / "tasks" / task.name / "tests")
    shutil.copyfile(task / "task.toml", local / "tasks" / task.name / "task.toml")
    contract = judge.load_verifier_contract(local / "tasks" / task.name)
    registry = judge.load_verifier_registry(judge.RegistryBuildContext(contract=contract))
    context = judge.EvaluationContext(dataset_id=contract.dataset_id, task_id=task.name)
    spec = registry.plan_builder(context).judges[0]
    direct.run(["bash", "-c", "mkdir -p /logs/verifier; touch /logs/verifier/agent.patch"])
    raw = direct.run(
        ["env", *(f"{k}={v}" for k, v in spec.config["env"].items()), "bash", "-c", spec.config["command"]]
    )
    assert raw.exit_code == 2  # Missing XLSX: extractor failed after producing a valid rule payload.
    expected = direct.score()
    result = asyncio.run(verify(bridge, "stage-b", task, scoring="rules", judge_model=None, timeout=120))
    actual = bridge.score()
    for field in ("tests_passed", "tests_total", "test_status", "test_pass_rate"):
        assert actual[field] == expected[field]
    assert expected["tests_total"] == 4
    assert expected["tests_passed"] == (2 if partial else 0)
    assert result["score"] == result["rules_score"] == expected["test_pass_rate"]
    assert result["evidence"]["missing"]
    assert result["judge_score"] is None and not result["usage"]
