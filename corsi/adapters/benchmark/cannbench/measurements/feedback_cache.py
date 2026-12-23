"""Run-local reuse of verified shared-public-suite feedback for diagnosis only."""

import copy
import hashlib
import io
import json
import math
import tarfile
import uuid

from corsi.adapters.benchmark.cannbench.benchmark import read_regular
from corsi.contracts.models import validate_relative_path
from corsi.substrate.json_io import load_json_strict, write_json_atomic


def cache_path(benchmark, task, data):
    # Materializing the same snapshot changes gzip and tar timestamps. Compare
    # source paths, executable bits and contents, not transport metadata.
    digest = hashlib.sha256()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        all_members = archive.getmembers()
        for member in all_members:
            if not (member.isfile() or member.isdir()):
                raise ValueError("Non-regular source entry in feedback bundle")
            if member.name.rstrip("/") not in ("", "."):
                validate_relative_path(member.name.rstrip("/"))
        members = sorted((m for m in all_members if m.isfile()), key=lambda m: m.name)
        names = set()
        for member in members:
            validate_relative_path(member.name)
            if member.name in names:
                raise ValueError("Duplicate source path in feedback bundle")
            names.add(member.name)
            digest.update(member.name.encode() + b"\0" + str(member.mode & 0o111).encode() + b"\0")
            digest.update(hashlib.sha256(archive.extractfile(member).read()).digest())
    identity = dict(
        source=digest.hexdigest(),
        run=benchmark.run_id,
        runtime=benchmark.runtime_id,
        grader=benchmark.grader_id,
        revision=benchmark.revision,
        operator=task.public_input["spec_dir"],
    )
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return benchmark.directory / "public-feedback-cache" / (key + ".json")


def complete(result):
    feedback = result.get("public_feedback", {})
    counts, cases = feedback.get("counts", {}), feedback.get("cases", [])
    total = counts.get("total_cases", 0)
    return (
        total > 0
        and counts.get("passed_cases") == total
        and counts.get("failed_cases") == 0
        and len(cases) == total
        and result.get("scores", {}).get("correct") == 1
        and isinstance(result.get("scores", {}).get("score"), (int, float))
        and math.isfinite(result["scores"]["score"])
        and all(
            c.get("status") == "success" and c.get("elapsed_us", 0) > 0 and not c.get("perf_collection_failed")
            for c in cases
        )
    )


def store(path, result):
    if complete(result):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, result)


def reuse(benchmark, path, project):
    try:
        result = load_json_strict(path.read_text(encoding="utf-8"))
        if not complete(result):
            return None
        for reference in result["artifacts"]:
            raw = read_regular(benchmark.directory, reference["path"])
            if hashlib.sha256(raw).hexdigest() != reference["sha256"]:
                return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    result = copy.deepcopy(result)
    proof = dict(
        policy="same-run-shared-public-suite",
        source_cache=path.name,
        source_sha256=project["sha256"],
        source_artifacts=result["artifacts"],
    )
    receipt = path.parent / ("reuse-" + uuid.uuid4().hex + ".json")
    write_json_atomic(receipt, proof)
    result["artifacts"][0] = project
    result["artifacts"].append(
        dict(
            path=receipt.relative_to(benchmark.directory).as_posix(),
            sha256=hashlib.sha256(receipt.read_bytes()).hexdigest(),
        )
    )
    result["public_feedback"]["reuse"] = proof
    return result
