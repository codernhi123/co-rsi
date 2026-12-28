# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AppWorld selection, private preparation and official evidence contracts."""

import io
import json
import tarfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from corsi.adapters.benchmark.appworld.benchmark import AppWorldBenchmark, bundle, scores
from corsi.adapters.benchmark.appworld.data import DATASET, VERSION, verified_manifest
from corsi.adapters.benchmark.appworld.session import extract
from corsi.adapters.benchmark.binding import resolve_type
from corsi.application.experiment import prepare_validated_experiment, validate_experiment
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import PreparationContext
from tests.support.paths import PROJECT


def upstream(root):
    for native, ids in {"train": ["aaa_1", "aaa_2"], "dev": ["bbb_1"], "test_normal": ["ccc_1"]}.items():
        path = root / "data" / "datasets" / f"{native}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(ids))
        for name in ids:
            task = root / "data" / "tasks" / name
            (task / "ground_truth").mkdir(parents=True)
            (task / "ground_truth" / "evaluation.py").write_text("PRIVATE-EVALUATOR")
            (task / "specs.json").write_text(
                json.dumps(
                    dict(
                        instruction="Do something",
                        supervisor=dict(email="supervisor@example.com"),
                        datetime="2024-01-01T12:00:00",
                        db_version="0.1.0",
                    )
                )
            )
    shared = root / "data" / "api_docs" / "docs.json"
    shared.parent.mkdir(parents=True)
    shared.write_text("{}")
    return root


def prepared_data(tmp_path):
    root = upstream(tmp_path / "upstream")
    config = dict(root=str(root), counts=dict(train=1, val=1, test=1), seed=42)
    plan = DATASET.plan_dataset(config, dict(cancelled=lambda: False))
    output = tmp_path / "materialized"
    DATASET.materialize_dataset(plan, dict(root=output, cancelled=lambda: False))
    return plan, output / "dataset" / "manifest.json"


def test_selection_freezes_members_and_detects_changed_data(tmp_path):
    plan, path = prepared_data(tmp_path)
    manifest, root = verified_manifest(path)
    assert manifest["members"] == {"train": ["aaa_1"], "val": ["bbb_1"], "test": ["ccc_1"]}
    assert plan["data"]["version"] == VERSION
    assert not (root / "tasks" / "aaa_2").exists()
    assert not (root / "datasets").exists()
    (root / "api_docs" / "docs.json").write_text('{"changed": true}')
    with pytest.raises(ValueError, match="changed"):
        verified_manifest(path)
    source = Path(plan["root"]) / "api_docs/docs.json"
    source.write_text("changed")
    with pytest.raises(ValueError, match="source changed"):
        DATASET.materialize_dataset(plan, dict(root=tmp_path / "other", cancelled=lambda: False))


def test_bundles_are_deterministic_private_and_restorable_without_source(tmp_path):
    _, path = prepared_data(tmp_path)
    run = tmp_path / "run"
    context = PreparationContext(run, "run", "prepare", None)
    config = AppWorldBenchmark.resolve_config(dict(manifest=str(path)), base_dir=tmp_path)
    prepared = AppWorldBenchmark.prepare(config, context)
    tasks = prepared["tasks"]
    assert len(tasks) == 3
    assert len(prepared["public_artifacts"]) == 4
    for ref in prepared["public_artifacts"]:
        with tarfile.open(run / ref["path"]) as archive:
            assert all("/ground_truth/" not in name for name in archive.getnames())
    from corsi.kernel.assembly import _validate_prepared

    checked = deepcopy(prepared)
    checked["conditions"]["grading_metering"] = dict(mode="none", no_model=True)
    _validate_prepared(
        checked,
        run,
        dict(
            target=dict(
                adapter=dict(
                    module="corsi.adapters.target.local",
                    name="LocalTarget",
                    config=dict(backend="liteagent"),
                )
            ),
            orchestrator=dict(use="evaluation"),
            loop=dict(max_attempts=0),
            evaluation=dict(benchmark=dict(metering="none")),
        ),
    )
    assert "PRIVATE-EVALUATOR" not in json.dumps(tasks)
    assert "email" in tasks[0]["public_input"]["prompt"]
    world = prepared["conditions"]["execution"]["appworld"]
    for ref in (world["shared"], world["tasks"]["aaa_1"]["bundle"]):
        extract(dict(path=run / ref["path"], sha256=ref["sha256"]), tmp_path / "restored")
    assert (tmp_path / "restored/data/api_docs/docs.json").read_text() == "{}"
    assert not (tmp_path / "restored/data/tasks/aaa_1/ground_truth").exists()
    hidden = prepared["conditions"]["grading"]["ground_truth"]["aaa_1"]
    extract(dict(path=run / hidden["path"], sha256=hidden["sha256"]), tmp_path / "restored")
    assert (tmp_path / "restored/data/tasks/aaa_1/ground_truth/evaluation.py").read_text() == "PRIVATE-EVALUATOR"
    assert not (tmp_path / "restored/data/tasks/bbb_1").exists()
    assert bundle(path.parent / "data", ["api_docs/docs.json"]) == bundle(path.parent / "data", ["api_docs/docs.json"])
    grader = AppWorldBenchmark.create(prepared, object())
    assert grader.execution == world
    changed = deepcopy(prepared)
    changed["conditions"]["execution"]["appworld"]["tasks"]["aaa_1"]["split"] = "test"
    with pytest.raises(ValueError, match="identity changed"):
        AppWorldBenchmark.create(changed, object())


@pytest.mark.parametrize("change", ["path"])
def test_invalid_manifest_rejected(tmp_path, change):
    _, path = prepared_data(tmp_path)
    manifest = json.loads(path.read_bytes())
    if change == "duplicate":
        manifest["members"]["test"] = ["aaa_1"]
    elif change == "scenario":
        manifest["members"]["test"] = ["aaa_2"]
    elif change == "path":
        manifest["files"]["../escape"] = "0" * 64
    else:
        manifest["version"] = "different"
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        verified_manifest(path)


@pytest.mark.parametrize("kind", ["symlink"])
def test_archive_rejects_unsafe_members(tmp_path, kind):
    from corsi.adapters.benchmark.pinned_data import digest

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        item = tarfile.TarInfo("data/link" if kind == "symlink" else "data/../escape")
        if kind == "symlink":
            item.type, item.linkname = tarfile.SYMTYPE, "../../escape"
        archive.addfile(item)
    path = tmp_path / "bad.tar.gz"
    path.write_bytes(buffer.getvalue())
    with pytest.raises(ValueError, match="Unsafe"):
        extract(dict(path=path, sha256=digest(path.read_bytes())), tmp_path / "output")
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("report", [dict(success=True, num_tests=2, pass_count=1, fail_count=1)])
def test_incomplete_or_inconsistent_report_is_not_a_zero_score(report):
    with pytest.raises(ValueError):
        scores(report)


def test_tool_endpoint_cannot_grade_and_keeps_state(tmp_path):
    from email.message import Message

    from corsi.adapters.benchmark.appworld.session import handler

    class World:
        count = 0
        output_checkpoints_directory = tmp_path / "checkpoints"

        def save_state(self, state_id):
            directory = self.output_checkpoints_directory / state_id
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "delta.json").write_text("{}")
            return state_id

        def execute(self, code):
            self.count += 1
            return f"{self.count}:{code}"

        def evaluate(self):
            raise AssertionError("Execution must never access the private scorer")

    server = SimpleNamespace(finished=False, failed=False)
    protocol = handler(World(), "tool-token", "control-token", 6, tmp_path, "aaa_1")

    def post(path, value, token):
        payload = json.dumps(value).encode()
        request = object.__new__(protocol)
        request.path, request.server = path, server
        request.request_version, request.requestline, request.command = "HTTP/1.1", "POST " + path, "POST"
        request.headers = Message()
        request.headers["Content-Length"] = str(len(payload))
        request.headers["Authorization"] = "Bearer " + token
        request.rfile, request.wfile = io.BytesIO(payload), io.BytesIO()
        request.do_POST()
        headers, body = request.wfile.getvalue().split(b"\r\n\r\n", 1)
        code = int(headers.split(b" ", 2)[1])
        return code, json.loads(body) if code == 200 else None

    call_status, call_body = post(
        "/call", dict(name="appworld_execute", arguments=dict(code="hello")), "tool-token"
    )
    assert call_status == 200
    assert call_body["output"] == "1:hell\n[AppWorld output truncated]"
    assert post("/call", dict(name="appworld_execute", arguments=dict(code="x")), "tool-token") == (
        200,
        dict(output="2:x"),
    )
    assert post("/execute", dict(code="x"), "tool-token")[0] == 404
    assert post("/call", dict(name="other_tool", arguments=dict(code="x")), "tool-token")[0] == 400
    assert post("/call", dict(name="appworld_execute", arguments=dict(code=123)), "tool-token")[0] == 400
    assert post("/call", dict(name="appworld_execute", arguments=dict(code="x")), "control-token")[0] == 403
    assert post("/finish", {}, "tool-token")[0] == 403
    assert server.finished is False
    status, exported = post("/finish", {}, "control-token")
    assert status == 200 and exported["state_archive"] == "state.tar.gz"
    assert (tmp_path / "state.tar.gz").is_file()
    assert server.finished is True
    assert server.failed is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_interactions", 99999),
        ("appworld_python", "/evil/python"),
        ("shared", dict(path="other.tar.gz", sha256="0" * 64)),
    ],
)
def test_create_rejects_tampered_workspace_config(tmp_path, field, value):
    _, path = prepared_data(tmp_path)
    run = tmp_path / "run"
    prepared = AppWorldBenchmark.prepare(
        dict(manifest=str(path), max_interactions=50),
        PreparationContext(run, "r", "p", None),
    )
    tampered = deepcopy(prepared)
    tampered["conditions"]["execution"]["workspace"]["config"][field] = value
    with pytest.raises(ValueError, match="changed"):
        AppWorldBenchmark.create(tampered, object())


def test_grader_checks_identity_state_and_official_counts(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.appworld import benchmark

    _, path = prepared_data(tmp_path)
    run = tmp_path / "run"
    prepared = AppWorldBenchmark.prepare(dict(manifest=str(path)), PreparationContext(run, "r", "p", None))
    task = Task(**prepared["tasks"][0])
    identity = dict(snapshot_id="snapshot", task_id=task.task_id, content_id=task.content_id, repetition=0)
    ref = dict(path="target-outputs/state.tar.gz", sha256="a" * 64)
    result = dict(
        **identity,
        status="completed",
        artifacts=[ref],
        result_artifacts=dict(appworld_state=ref),
    )
    context = SimpleNamespace(
        directory=run,
        read_artifact=lambda ref: b"verified",
        read_execution_artifact=lambda output, name: b"state",
        write_artifact=lambda path, data: dict(path=path, sha256="b" * 64),
    )
    calls = []

    def official(python, bundles, state, task_id, **options):
        calls.append((bundles, state, task_id))
        return dict(success=False, num_tests=4, pass_count=3, fail_count=1)

    monkeypatch.setattr(benchmark, "score_state", official)
    grader = AppWorldBenchmark.create(prepared, context)
    assert grader.grade(task, result, timeout=10)["scores"] == dict(task_goal_completion=0, test_pass_rate=0.75)
    assert len(calls[0][0]) == 3 and calls[0][2] == task.task_id
    bad = deepcopy(result)
    bad["repetition"] = 1
    with pytest.raises(AdapterError, match="associated"):
        grader.grade(task, bad, timeout=10)
    bad = deepcopy(result)
    bad["result_artifacts"] = {}
    bad["score_receipt"] = {"scores": {"task_goal_completion": 1}}
    with pytest.raises(AdapterError):
        grader.grade(task, bad, timeout=10)
    assert len(calls) == 1


@pytest.mark.parametrize("example", ["evolution.yaml"])
def test_public_experiment_prepares_registered_target_and_dataset(
    tmp_path, monkeypatch, example, local_component_checks
):
    from corsi.kernel.dispatch import preflight

    # Cold imports in the Docker test image exceed the production five-second
    # probe budget. Keep real observation/termination, with test startup headroom.
    monkeypatch.setattr(preflight, "SCOPE_TIMEOUT", 30)
    for key, value in {
        "OPENAI_API_KEY": "offline",
        "OPENAI_BASE_URL": "https://example.invalid/v1",
        "MODEL_NAME": "offline",
        "WORKER_MODEL_NAME": "offline",
    }.items():
        monkeypatch.setenv(key, value)
    config = yaml.safe_load((PROJECT / "examples/appworld" / example).read_text())
    config["evaluation"]["benchmark"]["config"]["root"] = str(upstream(tmp_path / "upstream"))
    import sys

    config["evaluation"]["benchmark"]["config"]["appworld_python"] = sys.executable
    source = tmp_path / "experiment.yaml"
    source.write_text(yaml.safe_dump(config))
    plan = validate_experiment(source, tmp_path / "input", offline=True)
    recipe_path = prepare_validated_experiment(plan, tmp_path / "staging", offline=True)
    recipe = yaml.safe_load(recipe_path.read_text())
    assert recipe["target"]["adapter"]["module"] == "corsi.adapters.target.local"
    assert recipe["target"]["adapter"]["name"] == "LocalTarget"
    assert recipe["evaluation"]["benchmark"]["use"] == "appworld"
    assert recipe["evaluation"]["benchmark"]["config"]["manifest"] == "dataset/manifest.json"
    assert recipe["evaluation"]["benchmark"]["config"]["appworld_python"] == sys.executable
    assert resolve_type(recipe["evaluation"]["benchmark"]) is AppWorldBenchmark
    assert verified_manifest(recipe_path.parent / "dataset/manifest.json")[0]["members"]["test"] == ["ccc_1"]
    assert yaml.safe_load((recipe_path.parent / "source/agent.yaml").read_text())["tools"] == []
    from corsi.contracts.models import ScopeSpec
    from corsi.substrate.storage.scope_guard import ScopeGuard

    scope = recipe["scope"]
    guard = ScopeGuard(ScopeSpec(scope["editable"], scope["readonly"], scope["no_access"]))
    assert guard.resolve("prompts/system.md") == "editable"
    assert {
        guard.resolve(fixed) for fixed in ("runtime/run_agent.py", "agent.yaml", "components.yaml")
    } <= {"no_access", "hidden"}
