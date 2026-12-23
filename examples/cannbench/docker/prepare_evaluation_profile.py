"""Prepare a separate CANNBench entry exposing its existing case-batch option.

Never edit a checkout used by a running experiment. The generated profile keeps
the upstream input restoration, correctness checks and scoring implementations.
Pro outer workers use that same restored-input path; unsupported inner-isolated
and distributed paths remain rejected.
"""

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Unsupported CANNBench entry: expected one {old!r}")
    return text.replace(old, new, 1)


def patch_entry(text):
    text = replace_once(text, "PROCESSES_PER_CARD=2", "PROCESSES_PER_CARD=2\nMAX_CASES_PER_TASK_UNIT=64")
    text = replace_once(
        text,
        "        --processes-per-card)",
        """        --max-cases-per-task-unit)
            if [[ $# -lt 2 || ! "$2" =~ ^[1-9][0-9]*$ ]]; then
                log_error "--max-cases-per-task-unit requires a positive integer" >&2
                exit 2
            fi
            MAX_CASES_PER_TASK_UNIT="$2"
            shift 2
            ;;
        --processes-per-card)""",
    )
    old = '            CMD_ARGS+=(--processes-per-card "${PROCESSES_PER_CARD}")'
    return replace_once(
        text, old, old + '\n            CMD_ARGS+=(--max-cases-per-task-unit "${MAX_CASES_PER_TASK_UNIT}")'
    )


def patch_order(text):
    old = "    cases_by_operator: Dict[str, List] = defaultdict(list)\n    for case in cases:"
    new = """    # Keep storage families together to reduce independent PyPTO JIT modules.
    # This only reorders case specs; identities, inputs and verdicts are unchanged.
    half_types = {"float16", "bfloat16", "int16", "uint16"}
    cases = sorted(cases, key=lambda case: (
        0 if case.dtypes and all(t in half_types for t in case.dtypes) else 1,
        0 if case.dtypes and all(t in {"int8", "uint8"} for t in case.dtypes) else 1,
        case.case_num))
    cases_by_operator: Dict[str, List] = defaultdict(list)
    for case in cases:"""
    return replace_once(text, old, new)


def patch_pro_restoration(text):
    """Permit the existing restored profiler inside an outer-isolated worker.

    Outer workers disable the inner pickle runner and already execute through
    OpRunner/RestoredCall. The blanket outer-worker rejection prevents that
    implementation from running at all. Keep the inner-runner and MC2 guards:
    neither forwards the restoration/validation lifecycle to its child.
    """
    old = """        if (getattr(self.config, "perf_restore_inputs", True)
                and self.config.enable_profiler) and (
            (case.attrs or {}).get("mc2_distributed", False)
            or self._pypto_pro_jit_isolation
            or getattr(self.config, "pypto_pro_outer_case_isolation", False)
        ):"""
    new = """        # Outer Pro workers already route through OpRunner/RestoredCall.
        # Only inner pickle isolation and distributed execution lack that path.
        if (getattr(self.config, "perf_restore_inputs", True)
                and self.config.enable_profiler) and (
            (case.attrs or {}).get("mc2_distributed", False)
            or self._pypto_pro_jit_isolation
        ):"""
    return replace_once(text, old, new)


def prepare(source, output, *, case_order="source"):
    """Create a new profile; reject incompatible source and existing output.

    Code is copied and task/assets are linked to the original pinned checkout,
    which must remain available. No active checkout is modified.
    """
    source, output = Path(source).resolve(), Path(output).resolve()
    if output == source or source in output.parents:
        raise ValueError("Profile output must be outside the source checkout")
    entry = source / "scripts/run_evaluation.sh"
    staged = source / "src/kernel_eval/staged_eval.py"
    patched_entry = patch_entry(entry.read_text(encoding="utf-8"))
    original_staged = staged.read_text(encoding="utf-8")
    evaluator = source / "src/kernel_eval/eval/evaluator.py"
    patched_evaluator = patch_pro_restoration(evaluator.read_text(encoding="utf-8"))
    if case_order not in ("source", "storage_width"):
        raise ValueError("Unknown case order")
    patched_staged = patch_order(original_staged) if case_order == "storage_width" else original_staged
    output.mkdir(parents=True, exist_ok=False)
    for name in ("scripts", "src"):
        shutil.copytree(source / name, output / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    excluded = {"scripts", "src", ".git", ".venv", ".corsi-runtime", "output", "extra-info", "reports", ".pytest_cache"}
    for item in source.iterdir():
        if item.name not in excluded:
            (output / item.name).symlink_to(item, target_is_directory=item.is_dir())
    changes = {}
    for relative, content in (
        ("scripts/run_evaluation.sh", patched_entry),
        ("src/kernel_eval/staged_eval.py", patched_staged),
        ("src/kernel_eval/eval/evaluator.py", patched_evaluator),
    ):
        target = output / relative
        before = hashlib.sha256(target.read_bytes()).hexdigest()
        target.write_bytes(content.encode("utf-8"))
        changes[relative] = dict(before=before, after=hashlib.sha256(target.read_bytes()).hexdigest())
    manifest = dict(
        source=str(source),
        case_order=case_order,
        changes=changes,
        parameters="--max-cases-per-task-unit, --processes-per-card, --warmup, --repeat",
    )
    (output / "corsi-evaluation-profile.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case-order", choices=["source", "storage_width"], default="source")
    args = parser.parse_args()
    json.dump(prepare(args.source, args.output, case_order=args.case_order), sys.stdout, indent=2)
