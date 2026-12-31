# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Core archive-copy and snapshot loading invariants for RSI Lab."""

import json

import pytest

from tests.support.rsi_lab import RecordBuilder
from tests.support.rsi_lab import lab as lab


def test_branch_detail_uses_verified_bindings_and_public_benchmark_fields(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/branch")
    config = dict(
        target=dict(adapter=dict(name="LocalTarget", config=dict(backend="liteagent", environment="hidden-value"))),
        worker=dict(client=dict(name="AgentClient", config=dict(backend="codex"))),
        evaluation=dict(benchmark=dict(name="SearchQA"), primary_metric="correct"),
        scope=dict(editable=["skills/main/SKILL.md"]),
        loop=dict(max_attempts=4),
        orchestrator=dict(use="default"),
    )
    run.runtime("recipe:identity", dict(config=config))
    run.runtime("branch:import", dict(start_round=2))
    run.fact("checkpoint_imported", metadata=dict(branched_from=dict(checkpoint_id="round:1")))
    event = run.runtime(
        "recipe:benchmark",
        dict(
            schema_version=2,
            tasks=[dict(split=split, public_input="hidden-task") for split in ("train", "train", "val", "test")],
            conditions=dict(primary_metric="f1", metrics=dict(correct=dict(label="Correct"))),
        ),
    )
    detail = core.describe_run(root, "branch")
    data = detail["config"]
    assert detail["source_checkpoint"] == "round:1"
    assert data["scenario"] == "SearchQA"
    assert data["counts"] == dict(train=2, val=1, test=1)
    assert data["primary_metric"] == "correct" and data["metric_definitions"]["correct"]["label"] == "Correct"
    assert data["target"] == "liteagent" and data["worker"] == "codex"
    assert data["scope"] == "可编辑：skills/main/SKILL.md"
    assert data["method"] == "default"
    assert "hidden-value" not in json.dumps(detail) and "hidden-task" not in json.dumps(detail)
    (run.directory / event["artifacts"][0]["path"]).write_text("{}")
    damaged = core.describe_run(root, "branch")
    assert not damaged["config"]["counts"]
    assert "digest mismatch" in damaged["archive_error"]


def test_all_run_layouts_stay_within_the_selected_workspace(lab, tmp_path):
    api, core, root = lab
    official = core.models.storage.frontend_archive(core.models.storage.official_workspace())
    RecordBuilder(official / "elsewhere/run").call("official")
    private = tmp_path / "unregistered/run"
    RecordBuilder(private).call("unregistered")
    local = root / "local_runs"
    RecordBuilder(local / "mine/experiment/run").call("mine")
    (local / "alias").symlink_to(private.parent, target_is_directory=True)
    (local / "nested").mkdir()
    (local / "nested/run").symlink_to(private, target_is_directory=True)
    (local / "linked-file").mkdir()
    (local / "linked-file/archive.jsonl").symlink_to(private / "archive.jsonl")

    result = api.dispatch("GET", "/api/runs", query={"root": str(root), "scope": "all"})

    assert result["success"]
    assert {row["run_name"] for row in result["runs"]} == {"mine"}
    overview = api.dispatch("GET", "/api/runs", query={"root": str(root), "light": "1"})
    assert overview["success"]
    assert {row["name"] for row in overview["runs"]} == {"mine"}


def test_record_list_attaches_matching_summary_without_opening_the_task_file(lab):
    api, core, root = lab
    run = RecordBuilder(root / "local_runs/branch/run")
    config = dict(evaluation=dict(benchmark=dict(name="SearchQA"), primary_metric="reward"))
    run.fact(
        "runtime_recorded",
        metadata=dict(key="recipe:identity"),
        artifacts=[run.reference(dict(config=config), core.RECIPE_IDENTITY)],
    )
    run.runtime("recipe:benchmark", dict(schema_version=2, tasks=[dict(split="val")], conditions={}))
    query = dict(root=str(root), stopped="1", summary="1")
    first = api.dispatch("GET", "/api/runs", query={**query, "light": "1"})
    assert first["summary_pending"] and "summary" not in first["runs"][0]
    before = core.records._prepared_metrics.cache_info().misses
    result = api.dispatch("GET", "/api/runs", query=query)
    (row,) = result["runs"]
    assert row["name"] == "branch"
    assert row["summary"]["config"]["scenario"] == "SearchQA"
    assert row["summary"]["config"]["primary_metric"] == "reward"
    assert core.records._prepared_metrics.cache_info().misses == before


def test_frozen_run_does_not_infer_a_worker_from_the_planner(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/frozen/run")
    run.runtime("recipe:identity", dict(config=dict(loop=dict(max_attempts=0), worker=dict(backend="codex"))))
    config = core.describe_run(root, "frozen")["config"]
    assert config["scope"] == "冻结评估（不可编辑）"
    assert "worker" not in config


def test_detail_exposes_latest_committed_round_without_loading_checkpoint_state(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/source/run")
    for number in (2, 1):
        run.fact("checkpoint_committed", metadata=dict(checkpoint_id=f"round:{number}", completed_round=number))
    run.fact("attempt_started", attempt_id="attempt-2")
    detail = core.describe_run(root, "source")
    assert detail["latest_checkpoint"] == dict(source_run_id="experiment", checkpoint_id="round:2", completed_round=2)


def test_windows_catalog_uses_local_reader_but_keeps_component_work_isolated(lab, monkeypatch):
    _, core, root = lab
    source = root / "corsi/kernel/checkpoint/catalog.py"
    source.parent.mkdir(parents=True)
    source.touch()
    directory = root / "local_runs/source/run"
    monkeypatch.setattr(core.sys, "platform", "win32")
    queries = []

    def local_reader(workspace, script, action, path, *, payload):
        queries.append((workspace, action, path))
        return dict(result=dict(checkpoints=[], candidates=[]))

    monkeypatch.setattr(core, "framework_json", local_reader)
    assert core._checkpoint_query(root, "list", directory, {})["result"]["checkpoints"] == []
    with pytest.raises(core.LabError, match="Docker"):
        core._checkpoint_query(root, "preview", directory, {})
    with pytest.raises(core.LabError, match="Docker"):
        core._checkpoint_query(root, "create", directory, {})
    assert queries == [(root, "list", directory)]


def test_windows_branch_dry_run_uses_archive_root_and_does_not_launch(lab, monkeypatch):
    _, core, root = lab
    run = root / "local_runs" / "branch"
    identity = run / core.RECIPE_IDENTITY
    identity.parent.mkdir(parents=True)
    cfg = {"target": {"adapter": {"config": {"container_image": "local"}}}}
    identity.write_text(json.dumps({"config": cfg}), encoding="utf-8")
    monkeypatch.setattr(core, "_image_python", lambda image: "python")
    monkeypatch.setattr(core, "launch_pipeline", lambda *args: pytest.fail("unexpected launch"))
    preview = core._resume_windows_branch(root, "branch", run, {"image": "corsi-liteagent:latest"}, None)
    argv = preview["commands"][0]["argv"]
    assert preview["dry_run"] and "--resume" in argv
    assert argv[argv.index("--output") + 1] == "/work"
    with pytest.raises(core.LabError, match="confirm=true"):
        core._resume_windows_branch(root, "branch", run, {"dry_run": False, "image": "corsi-liteagent:latest"}, None)


def test_windows_branch_reuses_saved_model_file(lab, monkeypatch):
    _, core, root = lab
    run = root / "local_runs" / "branch"
    identity = run / core.RECIPE_IDENTITY
    identity.parent.mkdir(parents=True)
    identity.write_text(json.dumps({"config": {"worker": None}}), encoding="utf-8")
    original = root / "original.env"
    original.write_text("MODEL_NAME=original\n", encoding="utf-8")
    monkeypatch.setattr(core, "launch_pipeline", lambda *args: None)
    payload = dict(dry_run=False, confirm=True, env_file=str(original), image="corsi-liteagent:latest")
    core._resume_windows_branch(root, "branch", run, payload, None)
    job = core.read_jobs(root)["jobs"]["branch"]
    (root / ".env").write_text("MODEL_NAME=other\n", encoding="utf-8")
    preview = core._resume_windows_branch(root, "branch", run, {}, job)
    assert core._execution_names("branch", job, None) == [preview["commands"][0]["container"]]
    assert core.docker_mount(original, "/run/model.env", readonly=True) in preview["commands"][0]["argv"]
    original.unlink()
    with pytest.raises(core.LabError, match="模型凭证文件不存在"):
        core._resume_windows_branch(root, "branch", run, {}, job)


def mark_archive_copy(run, status):
    stat = (run.directory / "archive.jsonl").stat()
    (run.directory / ".rsi-lab-archive-copy.json").write_text(
        json.dumps(
            dict(
                kind="archive-copy",
                status=status,
                archive_signature=[stat.st_size, stat.st_mtime_ns],
            )
        ),
        encoding="utf-8",
    )


def test_light_list_does_not_treat_old_logs_or_job_flags_as_live(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/old/run")
    run.fact("run_started")
    log = run.directory / "logs/runtime.log"
    log.parent.mkdir()
    log.write_text(json.dumps(dict(event="run_entered", time="2026-12-01T00:00:00Z")))
    core.lab_state_dir(root).mkdir(parents=True, exist_ok=True)
    (core.lab_state_dir(root) / "jobs.json").write_text(json.dumps(dict(jobs=dict(old=dict(status="running")))))
    (row,) = core.discover_runs(root, overview_only=True)
    assert row["status"] == "unknown" and row["live"] is False


@pytest.mark.parametrize("status", ["archived", "completed"])
def test_imported_snapshot_labels_agree_and_expire_when_archive_changes(lab, status):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/imports/old")
    run.fact("run_started")
    if status == "completed":
        run.runtime("run:finished", dict(reason="attempt_limit"))
    mark_archive_copy(run, status)
    def _assert_discovered(light):
        (row,) = core.discover_runs(root, overview_only=light)
        assert row["status"] == status and row["live"] is False
        assert row["execution"]["source"] == "archive_copy"

    _assert_discovered(True)
    _assert_discovered(False)
    assert core.describe_run(root, "imports/old")["status"] == status
    assert not core._terminal_display_path(root, "imports/old").exists()
    run.fact("attempt_started", attempt_id="new-attempt")
    assert core._archive_copy_execution(run.directory) is None
    assert core.discover_runs(root, overview_only=True)[0]["status"] == "unknown"


@pytest.mark.parametrize("metadata", [[], {"kind": "archive-copy", "status": "running"}])
def test_invalid_copy_metadata_is_not_execution_evidence(lab, metadata):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/imports/old")
    run.fact("run_started")
    (run.directory / ".rsi-lab-archive-copy.json").write_text(json.dumps(metadata))
    assert core._archive_copy_execution(run.directory) is None
