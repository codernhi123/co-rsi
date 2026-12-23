"""The profile forwards settings through the real shell entry to CANNBench."""

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name == "nt", reason="The verifier shell runs on Linux")
@pytest.mark.parametrize("batch_size", [5, 10])
def test_profile_shell_forwards_batch_size_and_repeat(tmp_path, batch_size):
    source = Path(__file__).resolve().parents[5] / "examples/cannbench/docker/prepare_evaluation_profile.py"
    spec = importlib.util.spec_from_file_location("evaluation_profile", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    script = """#!/bin/bash
set -e
log_error() { echo "$@"; }
PROCESSES_PER_CARD=2
REPEAT=5
while [[ $# -gt 0 ]]; do
    case "$1" in
        --processes-per-card)
            PROCESSES_PER_CARD="$2"; shift 2;;
        --repeat)
            REPEAT="$2"; shift 2;;
        *) exit 2;;
    esac
done
CMD_ARGS=(staged-eval)
            CMD_ARGS+=(--processes-per-card "${PROCESSES_PER_CARD}")
CMD_ARGS+=(--repeat "$REPEAT")
python -m kernel_eval.staged_eval "${CMD_ARGS[@]:1}"
"""
    entry = tmp_path / "run_evaluation.sh"
    entry.write_text(module.patch_entry(script))
    python = tmp_path / "python"
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    python.chmod(0o755)
    result = subprocess.run(
        [
            "/bin/bash",
            str(entry),
            "--max-cases-per-task-unit",
            str(batch_size),
            "--processes-per-card",
            "1",
            "--repeat",
            "3",
        ],
        env=dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"]),
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        "-m",
        "kernel_eval.staged_eval",
        "--processes-per-card",
        "1",
        "--max-cases-per-task-unit",
        str(batch_size),
        "--repeat",
        "3",
    ]


@pytest.mark.parametrize(
    "outer,inner,distributed,rejected",
    [
        (False, False, False, False),  # C and other ordinary workers
        (True, False, False, False),  # Pro's real outer eval-child worker
        (False, True, False, True),  # Legacy inner pickle runner remains unsupported
        (True, False, True, True),  # MC2 is not enabled by the Pro fix
    ],
)
def test_pro_outer_worker_reaches_restored_profiler(outer, inner, distributed, rejected):
    from types import SimpleNamespace

    source = Path(__file__).resolve().parents[5] / "examples/cannbench/docker/prepare_evaluation_profile.py"
    spec = importlib.util.spec_from_file_location("evaluation_profile", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    method = """def evaluate_case(self, case):
        if (getattr(self.config, "perf_restore_inputs", True)
                and self.config.enable_profiler) and (
            (case.attrs or {}).get("mc2_distributed", False)
            or self._pypto_pro_jit_isolation
            or getattr(self.config, "pypto_pro_outer_case_isolation", False)
        ):
            return "unsupported"
        return self.op_runner.run_ai_op()
"""
    calls = []

    def run_restored():
        calls.append("restored")
        return "restored_io_v2"

    worker = SimpleNamespace(
        config=SimpleNamespace(perf_restore_inputs=True, enable_profiler=True, pypto_pro_outer_case_isolation=outer),
        _pypto_pro_jit_isolation=inner,
        op_runner=SimpleNamespace(run_ai_op=run_restored),
    )
    namespace = {}
    exec(compile(module.patch_pro_restoration(method), "profile-evaluator", "exec"), namespace)
    value = namespace["evaluate_case"](worker, SimpleNamespace(attrs={"mc2_distributed": distributed}))
    assert value == ("unsupported" if rejected else "restored_io_v2")
    assert calls == ([] if rejected else ["restored"])
