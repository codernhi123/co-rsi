# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Inspect committed reports without making incomplete evidence eligible for selection."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from corsi.contracts.validation import InvalidEvaluationResult
from corsi.substrate.storage.evaluation_evidence import verified_evaluation_facts, verified_managed_report
from tests.support.evaluation import run, setup

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("complete", [True, False])
def test_committed_facts_and_formal_selection(tmp_path, complete):
    evaluator, target, _, facts = setup()
    target.requires_usage = not complete
    report = run(evaluator, task_ids=["0"])
    assert report["complete"] is complete
    artifacts = []
    for index, fact in enumerate(facts):
        path = tmp_path / f"{index}.json"
        payload = json.dumps(fact).encode()
        path.write_bytes(payload)
        artifacts.append(dict(path=path.name, sha256=hashlib.sha256(payload).hexdigest()))
    event = dict(
        run_id=report["run_id"], evaluation_id=report["evaluation_id"], purpose=report["split"],
        snapshot=dict(snapshot_id=report["snapshot_id"]), artifacts=artifacts,
        metadata=dict(report_path=artifacts[-1]["path"]),
    )
    archive = SimpleNamespace(directory=tmp_path)
    assert verified_evaluation_facts(archive, event) == (facts[0], report)
    if complete:
        assert verified_managed_report(archive, event) == report
    else:
        with pytest.raises(InvalidEvaluationResult, match="requires a complete"):
            verified_managed_report(archive, event)
    event["evaluation_id"] = "other"
    with pytest.raises(InvalidEvaluationResult, match="differs from its plan"):
        verified_evaluation_facts(archive, event)
