# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Core RSI Lab management, metering, integrity, and projection invariants."""

import hashlib
import json
import os
import shutil

import pytest

from tests.support.paths import PROJECT
from tests.support.rsi_lab import RecordBuilder, write_json_fixture
from tests.support.rsi_lab import lab as lab


def seed_jobs(core, root, payload):
    write_json_fixture(core.lab_state_dir(root) / "jobs.json", payload)


def terminal_display_file(core, root, name):
    key = hashlib.sha256(name.encode()).hexdigest()
    return core.lab_state_dir(root) / "terminal-display" / f"{key}.json"


def read_json_file(path):
    return json.loads(path.read_bytes())


def test_searchqa_smoke_preview_survives_relocation_to_generated_directory(lab):
    _, core, root = lab
    base = "examples/searchqa/recipe.yaml"
    (root / base).parent.mkdir(parents=True)
    shutil.copyfile(PROJECT / base, root / base)
    shutil.copytree(PROJECT / "corsi", root / "corsi", dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    aime = "examples/aime/recipe.yaml"
    (root / aime).parent.mkdir(parents=True)
    shutil.copyfile(PROJECT / aime, root / aime)
    catalog = {row["path"]: row for row in core.list_experiments(root)}
    for path in (base, aime):
        assert catalog[path]["requires_broker_defaults"] is True
        generated = core.create_experiment(root, dict(base=path, name=path.split("/")[1] + "-defaults"))
        core.models.check_broker_policy(root, core.resolve_experiment(root, generated["path"])["config"])
        assert (root / path).read_bytes() == (PROJECT / path).read_bytes()
    form = dict(base=base, name="searchqa-check", max_attempts=1, training_mode="attempts")
    preview = core.create_experiment(root, dict(form, action="preview-yaml"))
    saved = core.create_experiment(root, form)
    assert saved["content"] == preview["content"]
    path = root / saved["path"]
    config = core.load_mapping(path)[0]
    assert config["target"]["runtime"]["reasoning_effort"] == "high"
    assert config["worker"]["reasoning_effort"] == "high"
    splits = config["evaluation"]["benchmark"]["config"]["splits"]
    assert set(splits) == {"train", "val", "test"}
    for split, value in splits.items():
        assert value == f"../../../../corsi/adapters/benchmark/searchqa/assets/smoke/{split}.jsonl"
        assert (path.parent / value).is_file()


def test_broker_policy_is_checked_before_start_without_changing_explicit_settings(lab):
    _, core, root = lab
    policy = root / "corsi/substrate/sandbox/broker.yaml"
    policy.parent.mkdir(parents=True)
    policy.write_text("images: [local]\nmodel: {max_calls: 11, max_tokens: 512, reasoning_effort: medium}\n")
    runtime = dict(container_image="local", max_turns=10, max_tokens=512)
    config = dict(target=dict(kind="agent", backend="liteagent", runtime=runtime), worker=dict(runtime))
    core.models.check_broker_policy(root, config, inherit=True)
    assert runtime["reasoning_effort"] == config["worker"]["reasoning_effort"] == "medium"
    runtime.update(max_turns=12, max_calls=11)
    with pytest.raises(ValueError, match="Target.*max_turns.*12.*11"):
        core.models.check_broker_policy(root, config)
    runtime["max_turns"] = 11
    config["worker"].update(max_turns=12, max_calls=11)
    core.models.check_broker_policy(root, config)
    for key, value in (("reasoning_effort", "high"), ("max_calls", 24), ("max_tokens", 513), ("container_image", "other")):
        bad = dict(config, worker=dict(config["worker"], **{key: value}))
        with pytest.raises(ValueError, match=key):
            core.models.check_broker_policy(root, bad, inherit=True)
        assert bad["worker"][key] == value
        core.models.check_broker_policy(root, dict(bad, loop={"max_attempts": 0}))


def test_zero_coverage_terminal_audit_is_distinct_from_a_wrong_answer(lab):
    _, core, root = lab
    audit = dict(split="test", complete=True, coverage=0.0, metrics={"correct": 0})
    archive = dict(result={}, evaluations=[audit], run_id="done")
    execution = dict(status="exited", source="job")
    state, receipt, _ = core._run_display_state(root, "done", {}, archive, execution)
    assert state == "failed" and "覆盖率" in receipt["error"]
    guidance = core._recovery_guidance(root, {"name": "done"}, receipt, archive)
    assert guidance == {"code": "no_coverage", "message": receipt["error"]}
    assert execution["status"] == "exited"
    for item in (dict(audit, coverage=1.0), dict(audit, is_probe=True), dict(audit, is_showcase=True)):
        assert core._run_display_state(root, "other", {}, dict(archive, evaluations=[item]), execution)[0] == "completed"


def test_zero_coverage_persists_across_overview_and_archive_outage(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/example/run")
    job = dict(host=True, status="completed", exit_code=0, started_at="start")
    seed_jobs(core, root, dict(jobs=dict(example=job)))
    path = terminal_display_file(core, root, "example")
    write_json_fixture(path, dict(generation="start", status="completed", usage={}, finalized=True))
    assert core.overview(root)["counts"] == {"completed": 1}
    run.fact(
        "evaluation_recorded",
        evaluation_id="final",
        purpose="test",
        snapshot=dict(snapshot_id="selected"),
        metadata=dict(complete=True, coverage=0),
    )
    run.runtime("run:finished", dict(selected_version="selected"))
    assert core.discover_runs(root)[0]["status"] == "failed"
    assert core.describe_run(root, "example")["status"] == "failed"
    assert read_json_file(path)["status"] == "failed"
    overview = core.overview(root)
    assert overview["counts"] == {"failed": 1}
    assert overview["board"][0]["status"] == "failed"
    for source in ("memory", "disk"):
        if source == "disk":
            core._RUN_DISPLAY.clear()
        state = core._run_display_state(root, "example", job, dict(error="offline"), dict(status="unknown"))
        assert state[0] == "failed"


def test_previous_success_corrected_even_when_execution_is_unknown(lab):
    _, core, root = lab
    path = terminal_display_file(core, root, "old")
    usage = dict(display_tokens=123)
    write_json_fixture(path, dict(generation="t", status="completed", usage=usage, finalized=True))
    job = dict(started_at="t")
    execution = dict(status="unknown", source="container")
    archive = dict(result={}, evaluations=[dict(split="test", complete=True, coverage=0)])
    assert core._run_display_state(root, "old", job, archive, execution)[0] == "failed"
    core._RUN_DISPLAY.clear()
    state, _, saved = core._run_display_state(root, "old", job, dict(error="offline"), execution)
    assert (state, saved) == ("failed", usage)
    assert core._run_display_state(root, "old", dict(started_at="new"), {}, execution)[0] == "unknown"


@pytest.mark.parametrize("coverage", [0, 1])
def test_exited_archive_synced_once_per_execution(lab, monkeypatch, coverage):
    _, core, root = lab
    syncs = []

    def sync(*args, **kwargs):
        syncs.append(kwargs["force"])
        return dict(success=True)

    monkeypatch.setattr(core, "sync_container_run", sync)
    job = dict(started_at="t")
    archive = dict(result={}, evaluations=[dict(split="test", complete=True, coverage=coverage)])
    core._run_display_state(root, "old", job, archive, dict(status="exited"))
    for _ in range(3):
        outcome = core._sync_exited_archive(root, "old", job, {})
        core._run_display_state(root, "old", job, archive, dict(status="exited"), exit_synced=bool(outcome))
        core._RUN_DISPLAY.clear()
    assert syncs == [True]
    core._sync_exited_archive(root, "old", dict(started_at="next"), {})
    assert syncs == [True, True]


def test_overview_migrates_legacy_receipts_outside_board_once(lab, monkeypatch):
    _, core, root = lab
    jobs = {}
    for name in ("one", "two"):
        run = RecordBuilder(root / "local_runs" / name / "run")
        run.fact("evaluation_recorded", purpose="test", metadata=dict(complete=True, coverage=0))
        run.runtime("run:finished", dict(reason="attempt_limit"))
        jobs[name] = dict(host=True, status="completed", started_at=name, exit_code=0)
        write_json_fixture(
            terminal_display_file(core, root, name), dict(generation=name, status="completed", usage={}, finalized=True)
        )
    seed_jobs(core, root, dict(jobs=jobs))
    overview = core._build_overview(root, limit=1)
    assert len(overview["board"]) == 1
    assert overview["counts"] == {"failed": 2}
    core._RUN_DISPLAY.clear()
    monkeypatch.setattr(core, "_list_run_state", lambda *args: pytest.fail("unexpected archive read"))
    assert all(row["status"] == "failed" for row in core.discover_runs(root, overview_only=True))


def test_generated_inputs_relocate_only_workspace_paths(lab):
    _, core, root = lab
    directory = core.workspace_config_dir(root, "generated")
    data = root / "corsi" / "assets" / "smoke"
    data.mkdir(parents=True)
    splits = {key: str(data / f"{key}.jsonl") for key in ("train", "val", "test")}
    for key in splits:
        (data / f"{key}.jsonl").touch()
    options = dict(source="local", splits=splits, manifest=str(data / "manifest.json"))
    config = dict(
        evaluation=dict(benchmark=dict(use="searchqa", config=options)),
        target=dict(seed=str(root / "examples/seed"), environment="/opt/corsi-backends/jiuwenswarm"),
        worker=dict(environment=str(root / "examples/worker")),
        loop=dict(budget=dict(price_file=str(root / "examples/prices.json"))),
    )
    core._portable_experiment_inputs(root, config, directory)
    core._check_docker_splits(root, config, directory)
    for key, path in splits.items():
        assert path == f"../../../../corsi/assets/smoke/{key}.jsonl"
    assert options["manifest"] == "../../../../corsi/assets/smoke/manifest.json"
    assert config["target"]["seed"] == "../../../../examples/seed"
    assert config["target"]["environment"] == "/opt/corsi-backends/jiuwenswarm"
    assert config["worker"]["environment"] == "../../../../examples/worker"
    assert config["loop"]["budget"]["price_file"] == "../../../../examples/prices.json"


@pytest.mark.parametrize("path", ["D:/project/train.jsonl", "../../../../unmounted/train.jsonl", "missing.jsonl"])
def test_docker_rejects_unreadable_local_splits_before_launch(lab, path):
    _, core, root = lab
    options = dict(source="local", splits={"train": path})
    config = dict(evaluation=dict(benchmark=dict(use="searchqa", config=options)))
    with pytest.raises(core.LabError, match="train") as error:
        core._check_docker_splits(root, config, core.workspace_config_dir(root, "generated"))
    assert error.value.code == "DATASET_PATH"


def test_prepare_error_reports_required_failure_instead_of_json_tail(lab):
    _, core, root = lab
    log = root / "prepare.log"
    checks = [
        dict(id="optional", required=False, status="fail", reason="other"),
        dict(id="config.data", required=True, status="fail", reason="invalid path", remediation="check data"),
        dict(id="last", status="pass", evidence="x" * 4000),
    ]
    log.write_text(json.dumps(dict(checks=checks)) + "\n", encoding="utf-8")
    assert core._operation_diagnostic(log) == "config.data：invalid path。建议：check data"
    log.write_text("ordinary failure", encoding="utf-8")
    assert core._operation_diagnostic(log) == "ordinary failure"


def test_event_api_uses_valid_run_identity_after_malformed_first_line(lab):
    api, _, root = lab
    run = RecordBuilder(root / "local_runs/example/run")
    archive = run.directory / "archive.jsonl"
    archive.write_bytes(b"[]\n")
    expected = run.fact("attempt_started")

    query = dict(root=str(root), name="example", limit=1)
    first = api.dispatch("GET", "/api/events", query)
    assert first["success"], first
    assert first["events"] == []
    assert first["gap"] and first["has_more"]
    assert first["cursor"]["run_id"] == expected["run_id"]
    assert first["cursor"]["offset"] == len(b"[]\n")

    last = api.dispatch("GET", "/api/events", dict(query, cursor=json.dumps(first["cursor"])))
    assert last["success"], last
    assert last["events"] == [expected]
    assert last["cursor"]["offset"] == archive.stat().st_size
    assert not last["gap"] and not last["has_more"]


@pytest.mark.parametrize("stream", ["archive", "observations"])
def test_event_page_skips_unhashable_record_id_and_advances(lab, stream):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/example/run")
    initial = run.fact("attempt_started")
    if stream == "archive":
        path = run.directory / "archive.jsonl"
    else:
        path = run.directory / "observability/events-00000000.jsonl"
        path.parent.mkdir()
    bad = dict(run_id="experiment", record_id=["invalid"], kind="worker_ready")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(event=bad) if stream == "archive" else bad) + "\n")
        next_offset = handle.tell()
    if stream == "archive":
        expected_id = run.fact("recovery_recorded")["record_id"]
    else:
        expected_id = "valid-observation"
        run.observe(expected_id, "worker_ready")

    first = core.records.page(run.directory, stream=stream, limit=2 if stream == "archive" else 1)
    assert first["gap"] and first["has_more"]
    assert first["events"] == ([initial] if stream == "archive" else [])
    assert first["cursor"]["offset"] == next_offset

    last = core.records.page(run.directory, stream=stream, cursor=first["cursor"])
    assert [event["record_id"] for event in last["events"]] == [expected_id]
    assert last["cursor"]["offset"] == path.stat().st_size
    assert not last["gap"] and not last["has_more"]


def test_normal_exit_with_no_metered_calls_is_completed(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/example/run")
    run.runtime("run:finished", dict(reason="attempt_limit"))
    seed_jobs(
        core,
        root,
        dict(
            jobs=dict(
                example=dict(
                    host=True,
                    status="completed",
                    exit_code=0,
                    started_at="start",
                )
            )
        ),
    )

    row = core.discover_runs(root)[0]
    detail = core.describe_run(root, "example")
    assert row["status"] == detail["status"] == "completed"
    assert row["tokens"] is detail["usage"]["display_tokens"] is None
    assert read_json_file(terminal_display_file(core, root, "example"))["finalized"] is True


def test_formal_usage_only_deduplicates_and_unknown_is_not_zero(lab):
    _, core, root = lab
    run = RecordBuilder(root / "run")
    run.fact("attempt_started", attempt_id="1")
    usage = dict(
        call_id="model-1",
        context=dict(run_id="experiment"),
        call_count=1,
        usage=dict(known_tokens=17, complete=True),
        model="test",
    )
    ref = run.reference(usage, "usage/committed.json")
    run.fact("usage_recorded", artifacts=[ref])
    run.fact("usage_recorded", artifacts=[ref])
    run.reference(dict(usage, call_id="uncommitted", usage=dict(known_tokens=999)), "usage/orphan.json")
    for _ in range(3):
        saved = core.records.cached_summary(run.directory)["usage"]
        assert (saved["known_tokens"], saved["calls"], saved["files"]) == (17, 1, 1)
        assert saved["complete"]
    unknown = dict(
        usage,
        call_id="unknown",
        call_count=None,
        metering="none",
        usage=dict(known_tokens=0, complete=False),
    )
    run.fact("usage_recorded", artifacts=[run.reference(unknown)])
    saved = core.records.cached_summary(run.directory)["usage"]
    assert not saved["complete"]
    assert saved["known_tokens"] == 17
    assert saved["unknown_call_counts"] == 1
    assert saved["unmetered"] == 1


def test_tampered_reference_is_incomplete(lab):
    _, core, root = lab
    run = RecordBuilder(root / "run")
    event = run.runtime("run:finished", dict(status="completed"))
    usage = run.reference(
        dict(
            context=dict(run_id="experiment"),
            call_id="model-1",
            call_count=1,
            usage=dict(known_tokens=1, complete=True),
        )
    )
    run.fact("usage_recorded", artifacts=[usage])
    before = core.records.overview(run.directory)
    assert before["result"]["status"] == "completed"
    assert before["usage"]["known_tokens"] == 1

    (run.directory / event["artifacts"][0]["path"]).write_text('{"status":"changed"}')
    (run.directory / usage["path"]).write_text("{}")
    supplement = run.directory / "logs/native-usage.json"
    supplement.parent.mkdir(exist_ok=True)
    supplement.write_text("[]")
    for projection in (core.records.cached_summary, core.records.overview):
        saved = projection(run.directory)
        assert saved["result"] is None
        assert "digest mismatch" in saved["error"]
        assert saved["usage"]["known_tokens"] == 0
        assert any("digest mismatch" in error for error in saved["usage"]["errors"])
        assert any("JSON object" in error for error in saved["usage"]["errors"])


def test_archived_grade_timeout_blocks_stale_resume_without_changing_run(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/example/experiment/run")
    identity = "attempt-1:parent-val"
    job = dict(status="stopped", experiment="example.yaml")
    seed_jobs(core, root, dict(jobs=dict(example=job)))
    run.fact("snapshot_recorded", snapshot=dict(snapshot_id="initial"))
    assert core.describe_run(root, "example")["resume_available"]
    report = dict(
        run_id="experiment",
        evaluation_id=identity,
        valid=0,
        planned=16,
        conditions=dict(grading_timeout=10),
        items=[dict(failed_stage="grade", failure_kind="facility", calls=[dict(error="timeout", fatal=True)])],
    )
    ref = run.reference(dict(kind="report", report=report), "evaluations/abc/21.json")
    run.fact("evaluation_recorded", evaluation_id=identity, purpose="val", artifacts=[ref])
    job.update(status="failed", error=f"corsi: Shared evaluation facility failed: {identity}")
    seed_jobs(core, root, dict(jobs=dict(example=job)))
    with pytest.raises(core.LabError, match="判分超时") as failure:
        core.resume_run(root, dict(name="example", dry_run=False, confirm=True))
    assert failure.value.code == "RESUME_BLOCKED"
    detail = core.describe_run(root, "example")
    assert not detail["resume_available"]
    assert detail["recovery"]["code"] == "archived_failure"
    assert "10 秒" in detail["recovery"]["message"] and "0/16" in detail["recovery"]["message"]
    assert core.read_jobs(root)["jobs"]["example"] == job
    assert core.records.artifact(run.directory, ref)["report"] == report
    event = dict(
        time="2026-12-23T06:31:34Z",
        source="corsi",
        run_id="experiment",
        event="run_error",
        message=job["error"],
    )
    (run.directory / "logs").mkdir()
    (run.directory / "logs/runtime.log").write_text(json.dumps(event))
    job.update(started_at="2026-12-23T06:29:31Z", error="run failed")
    seed_jobs(core, root, dict(jobs=dict(example=job)))
    assert core.describe_run(root, "example")["recovery"]["code"] == "archived_failure"
    (run.directory / ref["path"]).write_text("{}")
    assert core.describe_run(root, "example")["recovery"]["code"] == "unverified"
    job.update(started_at="2026-12-23T07:00:00Z")
    seed_jobs(core, root, dict(jobs=dict(example=job)))
    assert core.describe_run(root, "example")["resume_available"]


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ("Run identity changed: config", "identity"),
        ("Execution termination proof is incomplete", "uncertain"),
        ("Shared evaluation facility failed: baseline", "unverified"),
        ("exit 137", None),
    ],
)
@pytest.mark.parametrize("status", ["failed", "interrupted"])
def test_recovery_guidance_distinguishes_failed_jobs(lab, error, code, status):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/example/run")
    run.fact("snapshot_recorded", snapshot=dict(snapshot_id="initial"))
    seed_jobs(core, root, dict(jobs=dict(example=dict(status=status, experiment="example.yaml", error=error))))
    detail = core.describe_run(root, "example")
    assert (detail["recovery"] or {}).get("code") == code
    assert detail["resume_available"] is (code is None)
    if code:
        with pytest.raises(core.LabError) as blocked:
            core.resume_run(root, dict(name="example", dry_run=True))
        assert blocked.value.code == "RESUME_BLOCKED"
        with pytest.raises(core.LabError) as direct:
            core.start_run(root, dict(run_name="example", experiment="example.yaml", steps=["run"], dry_run=True))
        assert direct.value.code == "RESUME_BLOCKED"


def test_failed_prepare_without_archive_requires_a_new_run(lab):
    _, core, root = lab
    (root / "local_runs/example/logs").mkdir(parents=True)
    job = dict(status="failed", current_step="prepare", experiment="example.yaml")
    seed_jobs(core, root, dict(jobs=dict(example=job)))
    detail = core.describe_run(root, "example")
    assert detail["recovery"]["code"] == "prepare"
    assert not detail["resume_available"]


def test_stopped_run_deadline_is_checked_again_before_resume(lab, monkeypatch):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/example/run")
    run.runtime("run", dict(deadline=200, config={}))
    seed_jobs(core, root, dict(jobs=dict(example=dict(status="stopped", experiment="example.yaml"))))
    monkeypatch.setattr(core.time, "time", lambda: 199)
    assert core.describe_run(root, "example")["resume_available"]
    monkeypatch.setattr(core.time, "time", lambda: 200)
    with pytest.raises(core.LabError, match="总时限"):
        core.resume_run(root, dict(name="example"))


@pytest.mark.parametrize("reason", ["budget_exhausted", "deadline"])
def test_recovery_does_not_reset_finished_limits(lab, reason):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/example/run")
    run.runtime("run:finished", dict(status="completed", reason=reason))
    seed_jobs(core, root, dict(jobs=dict(example=dict(status="completed", exit_code=0, experiment="example.yaml"))))
    detail = core.describe_run(root, "example")
    assert detail["recovery"]["code"] == "limit"
    assert not detail["resume_available"]


def test_stop_intent_survives_late_pipeline_failure(lab):
    _, core, root = lab
    seed_jobs(core, root, dict(jobs=dict(example=dict(status="stopping"))))
    core._job_update(root, "example", status="failed", error="exit 137", finished_at="later")
    saved = core.read_jobs(root)["jobs"]["example"]
    assert saved["status"] == "stopping"
    assert "error" not in saved
    core._job_update(root, "example", status="stopped", finished_at="confirmed")
    core._job_update(root, "example", status="completed", current_step="run")
    assert core.read_jobs(root)["jobs"]["example"]["status"] == "stopped"


def test_compare_preserves_test_completeness_gate_boundary_and_unknown_usage(lab):
    _, core, root = lab
    for name in ("a", "b"):
        run = RecordBuilder(root / f"local_runs/{name}/run")
        for identity, purpose, complete, score in (
            ("parent:parent-val", "val", True, 1),
            ("val", "val", True, 0.5),
            ("probe", "train_probe", True, 1),
            ("test", "test", False, 0.8),
        ):
            run.fact(
                "evaluation_recorded",
                evaluation_id=identity,
                purpose=purpose,
                metrics=dict(score=score),
                metadata=dict(complete=complete, coverage=1),
            )
    compared = core.compare_runs(root, ["a", "b"])
    assert len(compared["runs"]) == 2
    for row in compared["runs"]:
        assert row["test"] is None
        assert row["tokens"] is None
        assert row["usage_incomplete"]
        assert [e["id"] for e in row["val_series"]] == ["val"]


def test_compare_uses_archived_metric_declaration_and_preserves_scoring_alias(lab):
    _, core, root = lab
    declaration = dict(
        primary_metric="duration",
        metrics=dict(
            duration=dict(
                label="Elapsed time",
                unit="s",
                format="number",
                direction="minimize",
            )
        ),
    )
    for name, score in (("a", 5), ("b", 3)):
        base = core.local_runs_dir(root) / name
        run = RecordBuilder(base / "run")
        run.fact(
            "evaluation_recorded",
            evaluation_id="test",
            purpose="test",
            metrics=dict(duration=score),
            metadata=dict(complete=True, coverage=1),
        )
        write_json_fixture(
            base / "report.json",
            dict(
                benchmark=declaration,
                evaluations=[dict(evaluation_id="test", conditions=declaration)],
            ),
        )
    compared = core.compare_runs(root, ["a", "b"])["runs"]
    assert [row["scoring"] for row in compared] == ["duration", "duration"]
    assert [row["metric_definitions"] for row in compared] == [declaration["metrics"]] * 2
    assert [row["test"]["duration"] for row in compared] == [5, 3]


def test_import_v2_template_with_local_fragments_rejects_unsupported_schema_version(lab):
    api, core, root = lab
    shutil.copytree(
        PROJECT / "corsi",
        root / "corsi",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    fragments = root / core.WORKSPACE_CONFIGS / "fragments"
    fragments.mkdir(parents=True)
    fixtures = PROJECT / "tests/fixtures/experiment-composition"
    shutil.copy2(fixtures / "datasets/sampled/searchqa.yaml", fragments / "dataset.yaml")
    shutil.copy2(fixtures / "evolution-policies/component.yaml", fragments / "method.yaml")
    imports = root / core.WORKSPACE_CONFIGS / "imports"
    harness = fragments / "harness.yaml"
    shutil.copy2(fixtures / "harness/liteagent-runtime.yaml", harness)
    config = dict(
        schema_version=2,
        name="imported-v2",
        mode="baseline",
        harness=os.path.relpath(harness, imports),
        dataset="../fragments/dataset.yaml",
        method="../fragments/method.yaml",
    )
    payload = dict(action="import-template", filename="custom.yaml", content=json.dumps(config))

    result = api.dispatch("POST", "/api/experiment", body=payload, default_root=str(root))
    assert not result["success"]
    assert result["code"] == "EXPERIMENT_SCHEMA"
    assert "target.kind" in result["error"]
    assert not list(imports.glob("*.yaml"))


@pytest.mark.parametrize("role", ["harness", "dataset", "method"])
def test_import_v2_template_rejects_reference_outside_config_area(lab, role):
    api, core, root = lab
    config = dict(
        schema_version=2,
        name="outside",
        mode="baseline",
        harness="harness.yaml",
        dataset="dataset.yaml",
        method="method.yaml",
    )
    imports = root / core.WORKSPACE_CONFIGS / "imports"
    outside = root / "outside.yaml"
    outside.write_text("{}")
    config[role] = os.path.relpath(outside, imports)
    payload = dict(action="import-template", filename="custom.yaml", content=json.dumps(config))

    result = api.dispatch("POST", "/api/experiment", body=payload, default_root=str(root))
    assert not result["success"]
    assert result["code"] == "TEMPLATE_SCHEMA"
    assert not list(imports.glob("*.yaml"))


def test_call_record_is_lazy_bounded_and_checks_archive_digest(lab):
    api, core, root = lab
    run = RecordBuilder(root / "local_runs/example/run")
    event = run.runtime("call:A:identity", dict(input="x" * 100000))
    core.records.cached_summary(run.directory)  # no input in summary
    response = api.dispatch(
        "GET", "/api/call-record", query=dict(root=str(root), name="example", call_id="A", max_bytes=100)
    )
    assert response["success"] and response["has_more"]
    assert len(response["text"]) == 100 and response["next_offset"] == 100
    assert "尚未产生" in core.call_record(root, "example", "other")["text"]
    path = run.directory / event["artifacts"][0]["path"]
    path.write_text("tampered")
    with pytest.raises(ValueError, match="digest mismatch"):
        core.call_record(root, "example", "A")
    with pytest.raises(core.LabError):
        core.call_record(root, "example", "A", part="../../private")


def test_agent_native_usage_deduplicates_sessions_and_includes_separate_framework_calls(lab):
    _, core, root = lab
    run = RecordBuilder(root / "run")
    run.fact(
        "usage_recorded",
        artifacts=[
            run.reference(
                dict(
                    context=dict(run_id="experiment"),
                    call_id="framework-call",
                    call_count=1,
                    metering="provider",
                    usage=dict(known_tokens=7, complete=True),
                )
            )
        ],
    )
    value = dict(
        native_session_id="session-A",
        sequence=0,
        call_id="agent-call",
        source="agentic_session_sqlite",
        input_tokens=100,
        output_tokens=20,
        total_tokens=120,
        calls=2,
        complete=True,
    )
    reference = run.reference(value, "executions/a/artifacts/native-usage.json")
    for _ in range(2):
        run.fact("runtime_recorded", metadata=dict(execution_id="a"), artifacts=[reference])
    usage = core.records.cached_summary(run.directory)["usage"]
    assert usage["native"]["total_tokens"] == 120
    assert usage["native"]["sessions"] == 1
    assert usage["reported_tokens"] == 127
    assert usage["reported_source"] == "framework_and_native_agent_sessions"
    assert core.records.overview(run.directory)["usage"] == usage


@pytest.mark.parametrize(
    ("method", "options", "planned"),
    [
        ("gepa", dict(num_epochs=1, reflection_minibatch_size=3), 2),
        ("gepa", dict(num_epochs=1, reflection_minibatch_size=4), 2),
        ("ace", dict(num_epochs=2, batch_size=3), 4),
        ("skillopt", dict(num_epochs=2, batch_size=4), 4),
        ("evo_harness", dict(num_epochs=1, batch_size=3), 2),
        ("skilladam", dict(max_iterations=5, batch_size=2), 3),
        ("dynamic_cheatsheet", {}, 6),
        ("memevolve", dict(batch_size=1, rounds=5, candidates=3), 3),
        ("custom", {}, None),
    ],
)
def test_record_round_limit_preserves_attempt_cap(lab, method, options, planned):
    _, core, _ = lab
    config = dict(method=method, counts=dict(train=6, val=3), orchestrator_config=options,
                  max_attempts=100, primary_metric="correct")
    summary = core._record_summary({}, config)
    assert summary["config"]["round_limit"] == planned
    assert summary["config"]["max_attempts"] == 100
    assert core._round_limit(dict(config, max_attempts=0)) == 0
    assert core._round_limit(dict(config, counts={"train": "all"})) is None
    if method == "gepa":
        assert core._round_limit(dict(config, max_attempts=1)) == 1


@pytest.mark.parametrize(("train", "per_epoch"), [(6, 2), (15, 5), (7, 3)])
def test_gepa_catalog_distinguishes_epoch_size_from_attempt_cap(lab, train, per_epoch):
    _, core, _ = lab
    row = dict(method="gepa", counts=dict(train=train, val=3), max_attempts=100)
    options = dict(num_epochs=None, reflection_minibatch_size=3)
    recipe = dict(orchestrator=dict(use="population", config=options))
    assert core.round_plan(row, recipe) == dict(round_limit=None, rounds_per_epoch=per_epoch)
    assert options["num_epochs"] is None and row["max_attempts"] == 100
    options["num_epochs"] = 2
    assert core.round_plan(row, recipe) == dict(round_limit=2 * per_epoch)
    assert core.round_plan(dict(row, max_attempts=1), recipe) == dict(round_limit=1)


def test_record_list_reads_nested_counts_from_managed_experiment(lab):
    _, core, root = lab
    host = root / "managed"
    reports = host / "experiment/reports"
    reports.mkdir(parents=True)
    (reports / "experiment.yaml").write_text(
        "evaluation: {benchmark: {use: searchqa, config: {counts: {train: 6, val: 3}}}}\n"
        "loop: {max_attempts: 100}\n",
        encoding="utf-8",
    )
    recorded = dict(orchestrator=dict(use="population", config=dict(num_epochs=1, reflection_minibatch_size=3)))
    config = core._overview_config(root, dict(name="managed", run_root=str(host)), {}, {"managed": recorded})
    assert core._record_summary({}, config)["config"]["round_limit"] == 2


def test_memevolve_candidate_records_share_rounds_in_list_and_detail(lab):
    _, core, root = lab
    run = RecordBuilder(root / "tournament")
    options = dict(batch_size=1, candidates=3, rounds=3)
    config = dict(orchestrator=dict(use="memevolve", config=options), loop=dict(max_attempts=100))
    run.runtime("recipe:identity", dict(config=config))
    display = dict(method="memevolve", orchestrator_config=options, counts=dict(train=6),
                   max_attempts=100, primary_metric="correct")
    for index in range(9):
        attempt = f"attempt-{index}"
        run.fact("attempt_started", attempt_id=attempt, metadata=dict(evolution_round=index // 3))
        run.fact("attempt_finished", attempt_id=attempt, status="no_change")
        archive = core.records.summary(run.directory, lightweight=True)
        progress = archive["round_progress"]
        phase = core._phase(root, run.directory, "running", archive, {})
        row = core._record_summary(core.records.overview(run.directory), display)
        assert row["config"]["round_limit"] == 3
        assert row["rounds_started"] == phase["attempts_started"] == index // 3 + 1
        assert progress["completed_rounds"] == (index + 1) // 3
        assert progress["rounds"][-1]["attempt_ids"] == [f"attempt-{i}" for i in range(index - index % 3, index + 1)]


def test_round_progress_preserves_explicit_one_based_rounds(lab):
    _, core, root = lab
    run = RecordBuilder(root / "rounds")
    run.runtime("recipe:identity", dict(config=dict(orchestrator=dict(use="rrsi"))))
    for index in range(6):
        run.fact("attempt_started", attempt_id=f"attempt-{index}", metadata=dict(round=index // 3 + 1, evolution_round=index))
        if index < 3:
            run.fact("attempt_finished", attempt_id=f"attempt-{index}", status="completed")
    archive = core.records.summary(run.directory, lightweight=True)
    progress = archive["round_progress"]
    assert progress["current_round"] == 2
    assert progress["completed_rounds"] == 1
    assert len(progress["rounds"][0]["branches"]) == 3
    assert core.records.overview(run.directory)["rounds_started"] == 2


def test_display_summary_preserves_unknown_and_observed_zero(lab):
    _, core, _ = lab
    summarize = core.records.token_summary
    assert summarize(dict(known_tokens=0, complete=False))["tokens"] is None
    assert summarize(dict(known_tokens=0, known_token_records=1, complete=False))["tokens"] == 0
    assert summarize(dict(known_tokens=0, complete=True))["tokens"] == 0
    assert summarize(dict(reported_tokens=125, reported_complete=False)) == dict(
        tokens=125, complete=False, source="reported"
    )


def test_detail_api_scores_follow_retained_snapshot(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/selected/run")
    run.fact("snapshot_recorded", snapshot=dict(snapshot_id="initial"))
    for snapshot, purpose, score, coverage in [
        ("kept", "val", 42, 1),
        ("rejected", "val", 999, 1),
        ("kept", "test", 88, 0.5),
    ]:
        run.fact(
            "evaluation_recorded",
            evaluation_id=f"{snapshot}:{purpose}",
            purpose=purpose,
            snapshot=dict(snapshot_id=snapshot),
            metrics=dict(score=score),
            metadata=dict(complete=True, coverage=coverage),
        )
    run.fact("version_promoted", snapshot=dict(snapshot_id="kept"))
    detail = core.describe_run(root, "selected")
    assert detail["selected_version"] == "kept"
    assert detail["metrics"]["val"] == dict(score=42)
    assert detail["metrics"]["test"] is None
    assert detail["round_progress"]["current_round"] == 0
    run.fact("version_promoted", snapshot=dict(snapshot_id="pending"))
    detail = core.describe_run(root, "selected")
    assert detail["selected_version"] == "pending"
    assert detail["metrics"]["val"] is None


def test_detail_without_retention_does_not_filter_by_tree_root(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/unselected/run")
    run.fact("snapshot_recorded", snapshot=dict(snapshot_id="initial"))
    run.fact(
        "evaluation_recorded",
        evaluation_id="candidate:val",
        purpose="val",
        snapshot=dict(snapshot_id="candidate"),
        metrics=dict(score=42),
        metadata=dict(complete=True, coverage=1),
    )
    detail = core.describe_run(root, "unselected")
    assert detail["selected_version"] is None
    assert detail["metrics"]["val"] == dict(score=42)
    state = core.records.overview(run.directory)
    assert state["selected_version"] is None
    assert state["retained_evaluations"][-1]["metrics"] == dict(score=42)


def test_views_project_loop_scheduling_and_effective_concurrency_reflects_limits(lab):
    _, core, root = lab
    run = RecordBuilder(root / "local_runs/sched-run/run")
    run.runtime(
        "recipe:identity",
        dict(
            config=dict(
                loop=dict(
                    max_attempts=4,
                    scheduling=dict(
                        quotas=dict(
                            search=dict(frontier=6),
                            compute=dict(slots=3),
                        )
                    ),
                )
            )
        ),
    )
    summary = core.records.summary(run.directory, lightweight=True)
    assert summary["scheduling"] == {"quotas": {"search": {"frontier": 6}, "compute": {"slots": 3}}}
    effective = core._effective_concurrency(summary)
    assert effective == {"max_operator_calls": 6, "max_active_workers": 3}

    # Zero-config scheduling ({}) also resolves to actual limits rather than 1/1 when cgroup allows.
    zero_run = RecordBuilder(root / "local_runs/zero-sched-run/run")
    zero_run.runtime("recipe:identity", dict(config=dict(loop=dict(max_attempts=2, scheduling={}))))
    zero_summary = core.records.summary(zero_run.directory, lightweight=True)
    assert zero_summary["scheduling"] == {}
    from corsi.kernel.scheduling import resolve_scheduling_config

    expected_zero = resolve_scheduling_config({})
    assert core._effective_concurrency(zero_summary) == {
        "max_operator_calls": expected_zero.search_frontier,
        "max_active_workers": expected_zero.compute_slots,
    }

    # Invalid scheduling payloads are rejected via scheduling_options before writing YAML.
    with pytest.raises(core.LabError) as exc_info:
        core._validate_scheduling({"unknown_field": 1})
    assert exc_info.value.code == "SCHEDULING_INVALID"
