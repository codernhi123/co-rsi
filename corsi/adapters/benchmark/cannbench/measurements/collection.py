"""Public CANNBot-style baseline evidence without inventing missing counters."""

import csv
import hashlib
import io
import json

from corsi.adapters.shared.project_bundle import digest
from corsi.substrate.json_io import write_json_atomic


def has_metrics(profiles, group):
    for metric in profiles:
        if metric.get("metric_group") != group or not metric.get("available"):
            continue
        if group == "timing" or (metric.get("counters_available") and metric.get("counters")):
            return True
    return False


def export_collection(benchmark, source_cache, result, data, policy):
    feedback = result["public_feedback"]
    profiler = feedback.get("profiler", {})
    collected = "measurements" in profiler
    groups = benchmark.config["profiling"].get("metric_groups", []) if collected else []
    measurements = profiler.get("measurements", [])
    cases = []
    for case in feedback["cases"]:
        profiles = [m for m in measurements if m.get("case_id") == case.get("case_id")]
        cases.append(
            dict(
                case_id=case.get("case_id"),
                inputs=case.get("inputs", {}),
                correctness=case.get("accuracy", {}),
                status=case.get("status"),
                total_us=None if case.get("perf_collection_failed") else case.get("elapsed_us"),
                kernels=case.get("kernels", []),
                profiles=profiles,
                missing_metrics=[g for g in groups if not has_metrics(profiles, g)],
                MBU=None,
                MFU=None,
                cost_bound=None,
                ceiling_us=None,
                headroom_us=None,
            )
        )
    collection = dict(
        schema="corsi-cannbot-collection-v1",
        operator=feedback.get("operator"),
        project_sha256=digest(data),
        runtime_id=benchmark.runtime_id,
        grader_id=benchmark.grader_id,
        cases=cases,
        representative_cases=profiler.get("representative_cases", []),
        protocol=dict(
            formal="official CANNBench; complete public suite",
            timing_unit="us",
            kernel_composition="target kernels only, when exported; not inferred from elapsed",
            diagnostic=dict(
                collection="automatic" if collected else "not_collected; analysis probes on demand",
                warmup=1,
                repeat=3,
                metric_groups=groups,
                cache_policy="inherited scorer policy; clearing is not independently attested",
            ),
            hardware_peak=None,
            frequency=None,
            loaded_binary_identity=None,
        ),
        device_assignment=feedback.get("device_assignment"),
        gaps=[
            "Hardware peaks, byte/FLOP costs and binary loading attestation are not inferred.",
            "Deep profiling is on demand; use analysis probes for required cases/groups.",
            "No intra-kernel timeline is projected; kernel-duration sums are not wall time.",
        ],
    )
    profile_report = {k: v for k, v in profiler.items() if k != "reused"}
    identity = hashlib.sha256(
        json.dumps(dict(collection=collection, profiler=profile_report), sort_keys=True).encode()
    ).hexdigest()
    folder = benchmark.directory / "collections" / identity
    folder.mkdir(parents=True, exist_ok=True)
    for name, content in (("collection.json", collection), ("profile-report.json", profile_report)):
        path = folder / name
        if path.exists():
            if json.loads(path.read_text()) != content:
                raise ValueError("Archived collection changed")
        else:
            write_json_atomic(path, content)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(["case_id", "total_us", "status", "kernel_count", "missing_metrics"])
    for case in cases:
        writer.writerow(
            [case["case_id"], case["total_us"], case["status"], len(case["kernels"]), ",".join(case["missing_metrics"])]
        )
    path = folder / "performance.csv"
    csv_data = stream.getvalue().encode("utf-8")
    if path.exists():
        if path.read_bytes() != csv_data:
            raise ValueError("Archived performance table changed")
    else:
        path.write_bytes(csv_data)
    feedback["collection"] = collection
    for name in ("collection.json", "profile-report.json", "performance.csv"):
        path = folder / name
        result["artifacts"].append(
            dict(
                path=path.relative_to(benchmark.directory).as_posix(),
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        )
