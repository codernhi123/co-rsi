# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Production reading scope, public evidence and resource identity boundaries."""

import json
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.cannbench.feedback import public_feedback
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.preparation import ScoringContext


def test_compile_log_is_bounded_redacted_and_rejects_symlinks(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.cannbench.feedback import COMPILE_LOG_BYTES, compile_log_tail

    monkeypatch.setenv("CORSI_CANNBENCH_PASSWORD", "secret123")
    path = tmp_path / "_compile.log"
    path.write_bytes(b"x" * (COMPILE_LOG_BYTES + 10) + b"\n/private/build/kernel.cpp:7: error: secret123\n")
    value = compile_log_tail({"kind": "local"}, str(tmp_path), timeout=5)
    assert len(value.encode()) <= COMPILE_LOG_BYTES
    assert "kernel.cpp:7: error:" in value
    assert "secret123" not in value and "/private/build" not in value
    monkeypatch.setattr(type(path), "is_symlink", lambda self: True)
    assert compile_log_tail({"kind": "local"}, str(tmp_path), timeout=5) == ""


def test_public_feedback_does_not_leak_outputs_raw_errors_or_unknown_cases(monkeypatch):
    monkeypatch.setenv("CORSI_CANNBENCH_PASSWORD", "secret123")
    task = SimpleNamespace(public_input=dict(spec_dir="level1/exp", official_name="Exp"))
    report = dict(
        total_cases=1,
        operators=[
            dict(
                rel_path="level1/exp",
                operator="Exp",
                cases=[
                    dict(
                        case_id="level1/exp_1",
                        elapsed_us=2.0,
                        speedup=1.5,
                        perf_score=0.7,
                        accuracy=dict(passed=False, metadata=dict(max_diff=0.01, expected=[123456])),
                        error_msg="private golden=123456",
                        _perf_result=dict(secret="not public"),
                    ),
                    dict(case_id="unknown-private", elapsed_us=5),
                ],
            )
        ],
    )
    feedback = public_feedback(
        report,
        task,
        dict(
            code=1,
            timed_out=False,
            stderr=("/private/ws/kernel.cpp:12:3: error: unknown type secret123\nexpected tensor=[123456]"),
            stdout="private",
        ),
        {"level1/exp_1": dict(dtype=["float32"], input_shape=[[32]])},
    )
    assert len(feedback["cases"]) == 1
    assert feedback["cases"][0]["elapsed_us"] == 2
    assert feedback["cases"][0]["accuracy"]["max_diff"] == 0.01
    text = json.dumps(feedback)
    for forbidden in (
        "123456",
        "secret123",
        "unknown-private",
        "/private",
        "not public",
        "expected",
    ):
        assert forbidden not in text
    assert feedback["compiler_diagnostics"][0]["file"] == "kernel.cpp"
    assert feedback["profiler"]["available"] is False


@pytest.mark.parametrize("stage", ["correctness", "timeout"])
def test_public_failure_logs_keep_stack_and_metrics_without_private_payload(monkeypatch, stage):
    monkeypatch.setenv("CORSI_CANNBENCH_PASSWORD", "secret123")
    task = SimpleNamespace(public_input=dict(spec_dir="level1/exp", official_name="Exp"))
    message = (
        "Traceback (most recent call last):\n  File "
        '"/remote/project/wrapper.py", line 17, in forward\n'
        "RuntimeError: ACL error code is 507035 secret123\nexpected=[987654]\n"
        "output=tensor([987654])\nprivate checker payload"
    )
    case = dict(
        case_id="level1/exp_1",
        status="timeout" if stage == "timeout" else "failed",
        error_msg=message,
    )
    if stage == "correctness":
        case.update(
            error_msg="精度不达标: MERE(0.5) >= threshold(0.001)\nexpected=[987654]",
            accuracy=dict(passed=False, metadata=dict(max_diff=0.5, mismatch_count=12)),
        )
    report = dict(operators=[dict(rel_path="level1/exp", operator="Exp", cases=[case])])
    value = public_feedback(
        report,
        task,
        dict(
            stdout="[staged_eval] stage 2/3: correctness",
            stderr=message,
            code=124 if stage == "timeout" else 1,
            timed_out=stage == "timeout",
        ),
        {"level1/exp_1": {}},
    )
    log = value["cases"][0]["failure_log"]
    assert log["available"] and log["filtered"]
    assert log["stage"] == ("correctness" if stage == "correctness" else "runtime")
    if stage == "correctness":
        assert "MERE(0.5)" in log["text"] and '"mismatch_count": 12' in log["text"]
    else:
        assert "wrapper.py" in log["text"] and "507035" in log["text"]
    assert value["failure_log"]["timed_out"] is (stage == "timeout")
    dumped = json.dumps(value)
    forbidden = ("secret123", "987654", "/remote/project", "private checker payload")
    assert not [token for token in forbidden if token in dumped]


@pytest.mark.parametrize("mode", ["success", "compile_failure"])
def test_official_product_grade_projects_cases_and_compile_failure(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("CORSI_EXECUTION_ID", "product-official")
    from corsi.adapters.benchmark.cannbench import benchmark as cannbench
    from corsi.adapters.benchmark.cannbench.benchmark import CannBench
    from corsi.adapters.shared.project_bundle import digest, pack
    from corsi.contracts.benchmark import AdapterError, Task
    from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs

    dataset, source, _ = inputs(tmp_path)
    (dataset / "tasks/level1/exp/cases.yaml").write_text(
        "cases:\n- case_id: 1\n  input_shape: [[32]]\n  dtype: [float32]\n"
    )
    config = CannBench.resolve_config(
        dict(
            variant="fixed-operator",
            dataset_root=str(dataset),
            operators=["level1/exp"],
            train=1,
            val=1,
            mode="official",
            eval=dict(command="evaluate {project} {reports}", timeout=30),
        ),
        base_dir=None,
    )
    prepared = CannBench.prepare(config, None)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    benchmark = CannBench.create(
        prepared, ScoringContext(prepared, config, directory=run_dir, run_id="run", root_id="root")
    )
    task = Task(**prepared["tasks"][0])
    data = pack(source)
    (run_dir / "project.tar.gz").write_bytes(data)
    project = dict(path="project.tar.gz", sha256=digest(data))
    receipt = dict(
        status="completed",
        elapsed=0.0,
        artifacts=[project],
        output=dict(
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=0,
            project=project,
        ),
    )

    def execute(*args, **kwargs):
        if mode == "compile_failure":
            directory = next((run_dir / "grading-workspaces").iterdir()) / "project"
            (directory / "_compile.log").write_text("building source\nkernel.cpp:7: error: unknown type Foo\n")
        if mode == "success":
            directory = next((run_dir / "grading-workspaces").iterdir()) / "reports"
            report = dict(
                overall_score=75,
                total_cases=1,
                passed_cases=1,
                failed_cases=0,
                result_stage="final",
                contains_performance=True,
                operators=[
                    dict(
                        operator="Exp",
                        rel_path="level1/exp",
                        cases=[
                            dict(
                                case_id="level1/exp_1",
                                elapsed_us=1.5,
                                speedup=2.0,
                                accuracy=dict(passed=True),
                            )
                        ],
                    )
                ],
            )
            (directory / "cann_final_eval_test.json").write_text(json.dumps(report))
        return dict(
            code=0 if mode == "success" else 1,
            timed_out=False,
            stdout="[staged_eval] compile rejected:" if mode == "compile_failure" else "",
            stderr="kernel.cpp:7: error: unknown type Foo\nprivate output",
        )

    monkeypatch.setattr(cannbench.client, "run", execute)
    if mode == "success":
        receipt["score_receipt"] = benchmark._executor().score_project("root", task, data, project, timeout=30)
        receipt["artifacts"] = receipt["score_receipt"]["artifacts"]
        output = _execution_result(receipt, task, "root", None)
        # Grading and repeated acceptance must never dispatch another execution.
        monkeypatch.setattr(cannbench.client, "run", lambda *a, **kw: pytest.fail("grade executed the project"))
        result = benchmark.grade(task, output, timeout=30)
        assert benchmark.grade(task, output, timeout=30) == result
        assert result["scores"]["score"] == 75
        assert set(result) <= {"scores", "artifacts", "public_feedback"}
        assert result["public_feedback"]["cases"][0]["inputs"]["input_shape"] == [[32]]
        assert result["public_feedback"]["cases"][0]["elapsed_us"] == 1.5
    else:
        with pytest.raises(AdapterError) as exc:
            benchmark._executor().score_project("root", task, data, project, timeout=30)
        assert exc.value.facts["public_feedback"]["compiler_diagnostics"][0]["line"] == 7
        assert "private output" not in str(exc.value.facts)
        assert "building source" in exc.value.facts["public_feedback"]["compile_log"]
        assert exc.value.facts["public_feedback"]["evaluation"]["build_status"] == "failed"
        assert "compilation failed" in str(exc.value)
