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


def test_round_progress_preserves_explicit_one_based_rounds(lab):
    _, core, root = lab
    run = RecordBuilder(root / "rounds")
    run.runtime("recipe:identity", dict(config=dict(orchestrator=dict(use="rrsi"))))
    for index in range(6):
        run.fact("attempt_started", attempt_id=f"attempt-{index}", metadata=dict(round=index // 3 + 1))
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
