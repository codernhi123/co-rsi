# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dispatch a deterministic training program through the isolated Worker probe entry."""

import os
import shutil
import subprocess
import sys
from pathlib import Path


def dispatch(argv):
    from corsi.adapters.worker.agentic.workswarm_tools import discover

    endpoint = argv[argv.index("--corsi-stage-tools") + 1]
    assert [tool["name"] for tool in discover(endpoint)] == ["benchmark_practice"]
    state = Path(argv[argv.index("--state-dir") + 1])
    probe = state / "tetris-training-probe.py"
    shutil.copyfile(__file__, probe)
    os.execv(sys.executable, [sys.executable, *argv, "--probe", str(probe)])


def train():
    workspace = Path.cwd()
    [own_directory] = (workspace / "agents").iterdir()
    role = own_directory.name
    modes = {"distillation": "distill", "self-play": "self-play"}
    if role not in modes:
        return
    policy = own_directory / "policy.mjs"
    evidence = own_directory / "training"
    trainer = workspace / "context/tools/tetris_arena/learning.py"
    engine = workspace / "context/game/engine.js"
    training = evidence / "train"
    mode = modes[role]
    command = [
        sys.executable,
        "-B",
        str(trainer),
        mode,
        "--policy",
        str(policy),
        "--engine",
        str(engine),
        "--output",
        str(training),
        "--seed",
        "17001",
        "--episodes",
        "1",
        "--epochs",
        "1",
    ]
    if mode == "distill":
        command.extend(["--teacher", str(policy)])
    subprocess.run(command, check=True)
    trained_policy = training / "policy.mjs"
    subprocess.run(
        [
            sys.executable,
            "-B",
            str(trainer),
            "probe",
            "--policy",
            str(trained_policy),
            "--engine",
            str(engine),
            "--output",
            str(evidence / "probe"),
            "--seed",
            "17002",
            "--episodes",
            "1",
        ],
        check=True,
    )
    shutil.copyfile(trained_policy, policy)


if __name__ == "__main__":
    if sys.argv[1:2] == ["-m"]:
        dispatch(sys.argv[1:])
    else:
        train()
