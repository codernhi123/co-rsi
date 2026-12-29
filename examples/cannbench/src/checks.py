# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-owned CANNBench source delivery checks for the generic Filter."""
from pathlib import PurePosixPath

from corsi.contracts.models import Decision


def check_artifact(parent, candidate, diff, rollout, ctx, *, validation=None, benchmark_tool_receipts=()):
    from corsi.adapters.benchmark.cannbench.tools import delivery_source_digest

    receipts = tuple(benchmark_tool_receipts or ())
    results = [(r["name"], r["public"], r["sequence"]) for r in receipts if r["status"] == "ok"]
    source_digest = delivery_source_digest(candidate.files)
    final = [(name, row, sequence) for name, row, sequence in results
             if row.get("delivery_source_sha256") == source_digest
             and row.get("build_status") == "passed" and row.get("correctness_status") == "passed"]
    if validation == "public":
        if not any(name == "benchmark_validate_public" and row.get("complete")
                   and row.get("operator_matches") for name, row, _ in final):
            return Decision(
                False, "Final source requires a passing complete public correctness receipt"
            )
    elif validation == "ablation":
        source_changed = any(parent.files.get(p) != candidate.files.get(p)
                             for p in parent.files.keys() | candidate.files.keys()
                             if p not in {"project/DELIVERY.md", "delivery.json"})
        if source_changed:
            comparisons = [seq for name, row, seq in results
                           if name == "benchmark_compare_sources" and row.get("verdict") == "PASS"
                           and row.get("build_status") == "passed"]
            if not comparisons:
                return Decision(
                    False, "Implementation requires a successful independent A/B comparison"
                )
            if not any(
                name == "benchmark_profile" and seq > min(comparisons) for name, _, seq in final
            ):
                return Decision(
                    False, "Final source requires a passing public-case correctness receipt"
                )
    elif validation is not None:
        raise ValueError("Unknown CANNBench Filter validation policy")
    if candidate.snapshot_id == parent.snapshot_id:
        return Decision(True, "No source change")
    required = ("project/build.sh", "project/setup.py", "project/cann_bench/__init__.py")
    missing = [name for name in required if not candidate.files.get(name)]
    if missing:
        return Decision(False, "Missing: " + ", ".join(missing))
    changed = {p for p in parent.files.keys() | candidate.files.keys()
               if parent.files.get(p) != candidate.files.get(p)}
    if any(not p.startswith("project/") and p != "delivery.json" for p in changed):
        return Decision(False, "Source delivery changed a non-project path")
    binaries = {".so", ".o", ".a", ".whl", ".run", ".pyc"}
    if any(PurePosixPath(p).suffix in binaries or
           any(part in ("build", "dist", "__pycache__") for part in PurePosixPath(p).parts)
           for p in changed):
        return Decision(False, "Deliver source, not build artifacts")
    if not changed - {"delivery.json", "project/DELIVERY.md"}:
        return Decision(False, "No source change beyond delivery notes")
    return Decision(True, "Source project delivered; platform verifies next")
