# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the official evaluation script from a measurement-specific source copy."""

import os
import shutil
import sys
from pathlib import Path


def stage_evaluator(source, destination, group):
    helper = Path("src/kernel_eval/eval/perf_eval.py")
    original = (source / helper).read_bytes()
    setting = b"aic_metrics=torch_npu.profiler.AiCMetrics."
    marker = setting + b"AiCoreNone"
    if original.count(marker) != 1:
        raise ValueError("Unsupported CANNBench profiler probe API")
    # The host validates the metric group against its public allowlist.
    if not group.isascii() or not group.isidentifier():
        raise ValueError("Invalid profiler metric group")

    destination.mkdir()
    for name in ("scripts", "src"):
        shutil.copytree(source / name, destination / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for entry in source.iterdir():
        if entry.name not in ("src", "scripts") and not destination.is_relative_to(entry):
            (destination / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    (destination / helper).write_bytes(original.replace(marker, setting + group.encode("ascii")))


def main():
    group, *arguments = sys.argv[1:]
    destination = Path(__file__).resolve().parent / "evaluator"
    stage_evaluator(Path.cwd(), destination, group)
    os.chdir(destination)
    env = os.environ.copy()
    paths = [str(destination / "src")]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    for bash in ("/bin/bash", "/usr/bin/bash"):
        if os.path.isfile(bash) and os.access(bash, os.X_OK):
            os.execve(bash, [bash, "scripts/run_evaluation.sh", *arguments], env)
    raise FileNotFoundError("CANNBench probes require /bin/bash or /usr/bin/bash")


if __name__ == "__main__":
    main()
