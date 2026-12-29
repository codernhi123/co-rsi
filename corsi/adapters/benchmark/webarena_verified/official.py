# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run with the isolated WebArena-Verified interpreter, without importing CORSI."""

import hashlib
import json
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

VERSION = "1.2.3"
DATA_SHA = "d65275660814663375028e9017e1f929e3c38321041b125795e2713b52243d30"
EVALUATOR_SHA = "35c3385b1db4b3378657589f95f50defd4234bd36e5b93d44733fd561b01db4e"


def select_tasks(dataset, task_ids, allowed, expected_digest):
    if not task_ids or not set(task_ids).issubset(allowed):
        raise ValueError("Empty or reserved selection")
    data = dataset.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_digest:
        raise ValueError("WebArena-Verified dataset changed")
    selected = {}
    wanted = set(task_ids)
    for row in json.loads(data):
        key = row["task_id"]
        if key in wanted:
            if key in selected or row["sites"] != ["shopping_admin"]:
                raise ValueError("Duplicate or unsupported task")
            selected[key] = row
    if selected.keys() != wanted:
        raise ValueError("Unknown task")
    return [selected.get(key) for key in task_ids]


def prepare(task_ids):
    from webarena_verified.types.data import TaskSubset
    from webarena_verified.types.task import WebArenaVerifiedTask
    from webarena_verified.utils import get_package_assets_path

    directory = get_package_assets_path() / "dataset"
    allowed = TaskSubset.from_file(directory / "subsets/webarena-verified-non-hard.json")
    if allowed.checksum != "fbcb54c3840da61c9a7369fc454c4c4dcabe22c52f96ff3d0cb2587ddce03af0":
        raise ValueError("Unexpected non-hard subset")
    rows = select_tasks(directory / "webarena-verified.json", task_ids, allowed.task_ids, DATA_SHA)
    for row in rows:
        WebArenaVerifiedTask.model_validate(row)
    return rows


def evaluate(request, directory):
    from webarena_verified.api.internal.data_reader import WebArenaVerifiedDataReader
    from webarena_verified.api.internal.evaluator import WebArenaVerifiedEvaluator
    from webarena_verified.types.config import WebArenaVerifiedConfig
    from webarena_verified.types.data import TaskSubset
    from webarena_verified.types.task import WebArenaVerifiedTask
    from webarena_verified.types.tracing import NetworkTrace

    row = request["task"]
    task = WebArenaVerifiedTask.model_validate(row)
    source = directory / "task.json"
    source.write_text(json.dumps([row]), encoding="utf-8")
    config = WebArenaVerifiedConfig(
        test_data_file=source, environments={"shopping_admin": {"urls": [request["site_url"]]}}
    )
    if config.test_data_file != source:
        raise ValueError("Unexpected dataset fallback")
    reader = WebArenaVerifiedDataReader(config, subset=TaskSubset.from_tasks([task]))
    har = directory / "network.har"
    har.write_text(json.dumps(request["har"]), encoding="utf-8")
    trace = NetworkTrace.from_har(har)
    if not trace.evaluation_events:
        raise ValueError("Missing browser evidence")
    report = WebArenaVerifiedEvaluator(config=config, reader=reader).evaluate_task(
        task_id=task.task_id, agent_response=request["response"], network_trace=trace
    )
    return dict(
        task_id=report.task_id,
        revision=report.task_revision,
        status=report.status,
        score=report.score,
        version=report.webarena_verified_version,
        evaluator=report.webarena_verified_evaluator_checksum,
        checks=[item.status for item in report.evaluators_results],
    )


def main():
    from webarena_verified.core.utils.checksum import compute_evaluator_checksum

    if version("webarena-verified") != VERSION:
        raise RuntimeError("Unexpected WebArena-Verified version")
    if compute_evaluator_checksum() != EVALUATOR_SHA:
        raise RuntimeError("Unexpected WebArena-Verified evaluator")
    request = json.load(sys.stdin)
    if "task_ids" in request:
        output = prepare(request["task_ids"])
    else:
        with TemporaryDirectory() as root:
            output = evaluate(request, Path(root))
    json.dump(output, sys.stdout, allow_nan=False)


if __name__ == "__main__":
    main()
