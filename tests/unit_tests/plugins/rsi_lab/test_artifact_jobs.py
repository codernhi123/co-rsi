# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Core operator catalog, curve projection, archive tolerance, and protocol invariants."""

import importlib.util
import json
import shutil

import pytest
import yaml

from corsi.orchestration.registry import builtin_registry
from tests.support.paths import PROJECT


@pytest.fixture
def artifact_api():
    script = PROJECT / "plugins/rsi-lab/tools/rsi_lab_api.py"
    spec = importlib.util.spec_from_file_location("artifact_api_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        yield module
    finally:
        module.load_ownership().release_all()


@pytest.fixture
def artifact_workspace(tmp_path):
    """Requests must acquire their own Lab lock even while the checkout serves a live UI."""
    for folder in ("corsi", "examples/paper_refinement", "examples/cannbench"):
        shutil.copytree(PROJECT / folder, tmp_path / folder, ignore=shutil.ignore_patterns("__pycache__", ".venv*"))
    shutil.copyfile(PROJECT / "pyproject.toml", tmp_path / "pyproject.toml")
    return tmp_path


def test_paper_template_uses_catalog_and_preserves_legacy_layout(artifact_api, tmp_path):
    core = artifact_api.load_core()
    catalog = tmp_path / core.OFFICIAL_CASES
    catalog.parent.mkdir(parents=True)
    assert core._paper_template(tmp_path).as_posix() == "examples/paper_refinement/recipe.yaml"
    catalog.write_text("examples:\n  paper_refinement:\n    recipe: examples/paper/alternative.yaml\n")
    assert core._paper_template(tmp_path).as_posix() == "examples/paper/alternative.yaml"
    catalog.write_text("examples:\n  paper_refinement:\n    recipe: examples/../outside.yaml\n")
    with pytest.raises(core.LabError, match="案例目录"):
        core._paper_template(tmp_path)


def test_operator_catalog_lists_every_registered_operator_in_supported_stages(artifact_api, artifact_workspace):
    catalog = artifact_api.dispatch("GET", "/api/bootstrap", query={"refresh": "true"}, default_root=str(artifact_workspace))
    assert catalog["success"], catalog
    stages = {"select", "rollout", "diagnose", "optimize", "filter", "gate"}
    expected = {(entry.stage, entry.name): entry for entry in builtin_registry().list() if entry.stage in stages}
    rows = catalog["operators"]
    keys = [(row["stage"], row["name"]) for row in rows]
    assert len(set(keys)) == len(keys)
    registered = {(row["stage"], row["name"]): row for row in rows if row["registered"]}
    assert registered.keys() == expected.keys()
    for key, row in registered.items():
        entry = expected[key]
        assert row["file"] == entry.module.rsplit(".", 1)[-1] + ".py"
        assert row["class"] == entry.implementation
    for key in (
        ("diagnose", "artifact_agent_diagnoser"),
        ("optimize", "artifact_agent"),
        ("optimize", "artifact_single_agent"),
    ):
        assert registered[key]["summary"]


def test_group_curves_use_each_round_parent_for_rejected_and_failed_roles(artifact_api):
    records = artifact_api.load_core().records
    evaluations = [
        dict(evaluation_id="baseline", metrics={"a.rank": 3.5, "b.rank": 3.5}),
        dict(evaluation_id="attempt-0-agent-a:group-val", metrics={"a.rank": 1.5}),
        dict(evaluation_id="attempt-0-agent-b:group-val", metrics={"b.rank": 5.0}),
        dict(evaluation_id="attempt-1-group:baseline", metrics={"a.rank": 2.0, "b.rank": 4.0}),
    ]
    rounds = [
        dict(round=0, decisions={"a": dict(status="promoted"), "b": dict(status="rejected_gate")}),
        dict(round=1, decisions={"a": dict(status="failed"), "b": dict(status="no_change")}),
    ]
    curves = records.group_series(evaluations, rounds, "a.rank")
    assert [[p["score"] for p in row["points"]] for row in curves] == [
        [3.5, 1.5, 2.0],
        [3.5, 3.5, 4.0],
    ]
    assert curves[1]["points"][1]["candidate_score"] == 5.0


def test_paper_artifacts_skip_malformed_archive_lines(artifact_api, tmp_path):
    from corsi.contracts.models import FileState
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

    for directory in ("examples", "corsi"):
        (tmp_path / directory).mkdir(parents=True)
    run = tmp_path / "local_runs/paper/run"
    (run.parent / "logs").mkdir(parents=True)
    store = SnapshotStore(run, FileRules(lambda _: True, "test"))
    before_snapshot = store.save(build_snapshot({"main.tex": FileState(b"draft\n")}))
    after_snapshot = store.save(build_snapshot({"main.tex": FileState(b"revised\n")}, parent=before_snapshot))
    before, after = before_snapshot.snapshot_id, after_snapshot.snapshot_id

    def snapshot_event(snapshot_id):
        return json.dumps(
            {
                "event": {
                    "kind": "snapshot_recorded",
                    "record_id": snapshot_id,
                    "snapshot": {"snapshot_id": snapshot_id},
                }
            }
        )

    (run / "archive.jsonl").write_text(
        "\n".join(
            [
                snapshot_event(before),
                "{invalid",
                '[{"event": {}}]',
                '{"event": ["legacy"]}',
                '{"version": 1}',
                snapshot_event(after),
                "",
            ]
        ),
        encoding="utf-8",
    )

    response = artifact_api.dispatch(
        "GET", "/api/artifact", query={"root": str(tmp_path), "name": "paper", "view": "list"}
    )
    assert response["success"], response
    assert [item["id"] for item in response["snapshots"]] == [before, after]
    assert [item["file_count"] for item in response["snapshots"]] == [1, 1]
    assert response["snapshots"][1]["changes"] == [{"path": "main.tex", "kind": "modified", "added": 1, "removed": 1}]


def test_single_method_preserves_task_protocols(artifact_api, artifact_workspace):
    core = artifact_api.load_core()
    methods = core.list_method_templates(artifact_workspace)
    assert next(m for m in methods if m["id"] == "artifact_single")["operators"]["optimize"] == "artifact_agent"
    result = artifact_api.dispatch(
        "POST",
        "/api/experiment",
        body=dict(
            root=str(artifact_workspace),
            base="artifact:paper_refinement",
            name="single-parity-preview",
            method="artifact_single",
            optimization_object="artifact",
            action="preview-yaml",
        ),
    )
    assert result["success"], result
    recipe = yaml.safe_load(result["content"])
    baseline, manifest = core._load_artifact_template(artifact_workspace / "examples/paper_refinement/rsi-lab-artifact.yaml")
    original = core._artifact_recipe(baseline, manifest, {})
    assert recipe["evaluation"] == original["evaluation"]
    bindings = recipe["orchestrator"]["operators"]
    assert bindings["filter"]["use"] == "task_function_filter"
    assert bindings["filter"]["config"]["parameters"]["max_diff_ratio"] == 0.3
    assert bindings["gate"]["use"] == "task_function_gate"
    assert bindings["gate"]["config"]["function"]["module"] == "examples.paper_refinement.src.gate"
    # Selecting the existing method preserves its task-owned stage bindings.
    for stage in ("diagnose", "optimize"):
        assert bindings[stage] == original["orchestrator"]["operators"][stage]
    runner = core._cannbench_runner()
    value = runner.configuration(core, artifact_workspace, dict(method="artifact_single"))
    assert value["operators"]["diagnose"] == "artifact_agent_diagnoser"
    assert value["operators"]["optimize"] == "artifact_agent"
    assert runner.OPERATORS["gate"] == "task_function_gate"
