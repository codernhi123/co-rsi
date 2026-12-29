# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import json

import pytest

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation")
def test_gepa_attempt_records_duplicate_without_evaluating_candidate(tmp_path):
    from corsi.kernel.assembly import create_run
    from corsi.kernel.dispatch.worker import decode
    from corsi.kernel.recipe import normalize_recipe
    from corsi.report.reporting import read_report
    from tests.support.gepa_window import make_gepa_config

    config = make_gepa_config(tmp_path)
    config["loop"]["max_attempts"] = 1
    config["worker"]["client"]["name"] = "DuplicateModel"
    directory = tmp_path / "run"
    recipe = normalize_recipe(config, base_dir=tmp_path)
    with create_run(recipe, run_dir=directory) as run:
        kernel = run._kernel
        root = run.root_id
        attempt = "attempt-0"
        result = run.run()
        node = run.candidates()[1]
        candidate = kernel.snapshots.load(node["snapshot_id"])
        assert candidate.parent_id == node["parent_snapshot_id"] == root
        assert candidate.files["prompts/system.md"].content == b"root\r\n"
        filter_identity = decode(kernel.journal.get(f"call:{attempt}:filter:identity")["input"])
        assert filter_identity["mutation"]["snapshot_id"] == candidate.snapshot_id
        assert filter_identity["candidate_values"] == {"prompts/system.md": "root"}
        assert filter_identity["reference_values"] == [{"prompts/system.md": "root"}]
        assert node["status"] == "rejected_filter"
        assert node["reason"] == "duplicate_instruction"
        assert "filter" in node["stages"] and "gate" not in node["stages"]
        terminal = kernel.archive.get(f"{attempt}:terminal")["event"]
        assert terminal["candidate"]["snapshot_id"] == candidate.snapshot_id
        assert kernel.journal.get(f"call:{attempt}:gate:identity") is None
        assert result["metric_calls"] == 3
        assert [version["snapshot_id"] for version in kernel.archive.accepted_versions()] == [root]
        assert result["selected_version"] == root

    calls = (directory / "target-calls.jsonl").read_text().splitlines()
    assert len(calls) == 3
    assert {(row["snapshot"], row["task"]) for row in map(json.loads, calls)} == {
        (root, "g0"),
        (root, "g1"),
        (root, "train"),
    }
    assert {
        (e["evaluation_id"], e["snapshot_id"], e["split"], e["planned"]) for e in read_report(directory)["evaluations"]
    } == {("baseline", root, "val", 2), ("attempt-0:train", root, "train", 1)}
