# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed runner inside the isolated NPU probe container (stdlib only).

build.sh builds the minimal Ascend C extension; run.py defines run(device),
which synchronizes its own device work and returns metrics plus a local verdict.
The probe is authored by an Agent: its assertions and timing are not certified.
"""

import importlib.util
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

UNITS = {"us", "ns", "cycles", "bytes", "fraction", "count"}


def validate_manifest(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "hypothesis", "metrics"}
        or value["schema_version"] != 1
    ):
        raise ValueError("Expected experiment schema_version=1, hypothesis, metrics")
    if not isinstance(value["hypothesis"], str) or not 1 <= len(value["hypothesis"]) <= 1000:
        raise ValueError("Expected a bounded hypothesis")
    metrics = value["metrics"]
    if not isinstance(metrics, dict) or not 1 <= len(metrics) <= 16:
        raise ValueError("Expected 1..16 named numeric metrics")
    if any(
        not isinstance(k, str)
        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", k)
        or not isinstance(unit, str)
        or unit not in UNITS
        for k, unit in metrics.items()
    ):
        raise ValueError("Invalid metric name or unit")
    return value


def project_samples(samples, manifest):
    manifest = validate_manifest(manifest)
    if not isinstance(samples, list) or len(samples) != 3:
        raise ValueError("Expected three measurement samples")
    values = {k: [] for k in manifest["metrics"]}
    passed = True
    for sample in samples:
        if (
            not isinstance(sample, dict)
            or set(sample) != {"metrics", "passed"}
            or not isinstance(sample["passed"], bool)
        ):
            raise ValueError("run(device) must return exactly metrics and boolean passed")
        if not isinstance(sample["metrics"], dict) or set(sample["metrics"]) != set(values):
            raise ValueError("Sample metrics do not match the manifest")
        passed = passed and sample["passed"]
        for name, value in sample["metrics"].items():
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("Expected finite nonnegative numbers")
            values.setdefault(name, []).append(value)
    return dict(
        available=True,
        diagnostic_only=True,
        provenance="agent_authored_microprobe",
        verdict="PASS" if passed else "FAIL",
        verdict_scope="probe assertions only; not official correctness",
        warmup=1,
        repeat=3,
        metrics=[
            dict(
                name=k,
                unit=manifest["metrics"][k],
                median=statistics.median(v),
                minimum=min(v),
                maximum=max(v),
            )
            for k, v in values.items()
        ],
    )


DEFAULT_BUILD_TIMEOUT_SECONDS = 300


def resolve_build_timeout(raw):
    """Resolve the build timeout from an env value, tolerating malformed input.

    ``subprocess.run(timeout=...)`` treats any value <= 0 as already expired, so a
    zero or negative override would abort the build instantly and report a bogus
    ``experiment_build_timeout``. Reject those and fall back to the default, the
    same way non-numeric input is handled.
    """
    try:
        value = int(raw) if raw is not None else DEFAULT_BUILD_TIMEOUT_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_BUILD_TIMEOUT_SECONDS
    if value <= 0:
        return DEFAULT_BUILD_TIMEOUT_SECONDS
    return value


def execute(project, output, device):
    project, output = Path(project), Path(output)
    manifest = validate_manifest(json.loads((project / "experiment.json").read_text()))
    # Only fixed entry names. No caller-provided shell command or host paths.
    # The one accepted env input is CANNBUILD_BUILD_TIMEOUT, which the caller
    # (measure_experiment) injects into the container via --env after normalising
    # and capping it against the experiment budget; it is re-validated here
    # because this script can also be invoked directly inside the image.
    bash = shutil.which("bash")
    if bash is None:
        raise FileNotFoundError("bash executable not found")
    build_timeout = resolve_build_timeout(os.environ.get("CANNBUILD_BUILD_TIMEOUT"))
    try:
        build = subprocess.run(
            [Path(bash).absolute(), "build.sh"], cwd=project, check=False, timeout=build_timeout
        )
    except subprocess.TimeoutExpired:
        output.write_text(
            json.dumps(
                dict(available=False, reason="experiment_build_timeout", verdict="NO_VERDICT")
            )
        )
        return
    if build.returncode:
        output.write_text(json.dumps(dict(available=False, reason="experiment_build_failed", verdict="NO_VERDICT")))
        return
    os.chdir(project)
    # Project-local helpers are a fallback after the runner's existing imports.
    sys.path.append(str(Path.cwd()))
    spec = importlib.util.spec_from_file_location("corsi_microprobe", project / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    warmup = module.run(device)  # excluded from timing statistics, not assertions
    project_samples([warmup] * 3, manifest)
    result = project_samples([module.run(device) for _ in range(3)], manifest)
    if not warmup["passed"]:
        result["verdict"] = "FAIL"
    output.write_text(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    try:
        execute(sys.argv[1], sys.argv[2], int(sys.argv[3]))
    except Exception:
        Path(sys.argv[2]).write_text(
            json.dumps(
                dict(
                    available=False,
                    reason="experiment_execution_or_contract_failed",
                    verdict="NO_VERDICT",
                )
            )
        )
