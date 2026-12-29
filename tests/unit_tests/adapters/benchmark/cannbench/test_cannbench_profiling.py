# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Targeted probe projection, request boundaries and trusted profiler adapter."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from corsi.adapters.benchmark.cannbench.measurements.profile_summary import (
    public_measurement,
    select_representatives,
    summarize,
)
from corsi.adapters.benchmark.cannbench.measurements.profiling import validate_request


def test_metric_projection_step_timing_and_request_boundaries(tmp_path, monkeypatch):
    case = dict(case_id="level1/exp_1", elapsed_us=7, op_times=dict(device_kernels=dict(load=2, reduce=5)))
    (tmp_path / "cann_final_eval_test.json").write_text(
        json.dumps(dict(result_stage="final", operators=[dict(rel_path="level1/exp", cases=[case])]))
    )
    (tmp_path / "zz_correctness_eval_test.json").write_text(
        json.dumps(
            dict(
                result_stage="correctness",
                operators=[dict(rel_path="level1/exp", cases=[dict(case_id="level1/exp_1", op_times={})])],
            )
        )
    )
    original_glob = Path.rglob

    def ordered_glob(path, pattern):
        values = original_glob(path, pattern)
        return iter(sorted(values)) if pattern == "*_eval_*.json" else values

    monkeypatch.setattr(Path, "rglob", ordered_glob)
    (tmp_path / "kernel_details.csv").write_text(
        "Name,vec_ratio,mte2_ratio,Input Shapes,Address,Secret\n"
        "load,0.2,0.8,SECRET_SHAPE,123,SECRET\n"
        "reduce,0.9,0.1,SECRET_SHAPE,123,SECRET\n"
        "golden,1,1,SECRET_SHAPE,123,SECRET\n"
    )
    request = validate_request(
        dict(
            case_id="1",
            metric_group="PipeUtilization",
            steps=dict(main=["load", "reduce"], unknown=["not_present"]),
        ),
        {"1": "level1/exp_1"},
    )
    value = summarize(tmp_path, "level1/exp", "level1/exp_1", "PipeUtilization", request["steps"])
    value["raw_log"] = "SERVER_SECRET"
    result = public_measurement(value, request, "level1/exp_1")
    assert result["steps"][0]["summed_kernel_us"] == 7
    assert result["steps"][1]["available"] is False and result["steps"][1]["summed_kernel_us"] is None
    assert {r["kernel"] for r in result["counters"]} == {"load", "reduce"}
    assert not any(s in json.dumps(result) for s in ("SECRET", "golden", "Address", "Input Shapes", "raw_log"))
    assert not public_measurement(value, request, "level1/other_1")["available"]
    assert select_representatives(
        [
            dict(case_id="small", status="success", elapsed_us=1, inputs=dict(dtype="fp16")),
            dict(case_id="large", status="success", elapsed_us=9, inputs=dict(dtype="fp32")),
            dict(case_id="failed", status="failed", elapsed_us=99),
        ]
    ) == ["large", "small"]


@pytest.mark.parametrize(
    "bad",
    [
        {"case_id": "2"},
        {"case_id": "../1"},
        {"case_id": "1", "command": "ssh"},
        {"case_id": "1", "metric_group": "unknown"},
        {"case_id": "1", "steps": {"bad": ["load", "load"]}},
    ],
)
def test_validate_request_rejects_invalid_profiling_requests(bad):
    with pytest.raises(ValueError):
        validate_request(bad, {"1": "level1/exp_1"})


@pytest.mark.parametrize("group", ["PipeUtilization"])
def test_probe_runs_official_entry_with_only_requested_metric_changed(tmp_path, group):
    from corsi.adapters.benchmark.cannbench.measurements.scripts import run_profiled_evaluation

    tools = tmp_path / "probe-tools"
    tools.mkdir()
    wrapper = tools / "run_profiled_evaluation.py"
    wrapper.write_bytes(Path(run_profiled_evaluation.__file__).read_bytes())
    official = tmp_path / "official"
    scripts = official / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "run_evaluation.sh").write_text(
        'python3 -c "from kernel_eval.eval.perf_eval import value; print(value)"\necho "$1"\n'
    )
    package = official / "src/kernel_eval/eval"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").touch()
    (package / "__init__.py").touch()
    helper = package / "perf_eval.py"
    source = """from types import SimpleNamespace
metrics = SimpleNamespace(AiCoreNone="none", Memory="Memory", PipeUtilization="PipeUtilization")
torch_npu = SimpleNamespace(profiler=SimpleNamespace(AiCMetrics=metrics))
def chosen(aic_metrics): return aic_metrics
value = chosen(aic_metrics=torch_npu.profiler.AiCMetrics.AiCoreNone)
"""
    helper.write_text(source)
    result = subprocess.check_output(
        [sys.executable, "-I", str(wrapper), group, "case argument"], cwd=official, text=True
    )
    assert result.splitlines() == [group, "case argument"]
    assert helper.read_text() == source


@pytest.mark.parametrize("runtime,device_log", [(True, True)])
def test_failed_probe_summary_carries_filtered_log_through_platform(tmp_path, runtime, device_log):
    case = dict(
        case_id="level1/exp_1",
        status="failed",
        error_msg=(
            'Traceback (most recent call last):\n  File "/work/user/launch.py", line 9, in run\n'
            "RuntimeError: launch failed\noutput=tensor([123456])"
            if runtime
            else "精度不达标: MARE(0.2) >= mare_threshold(0.01)\nexpected=[123456]"
        ),
    )
    if not runtime:
        case["accuracy"] = dict(passed=False, metadata=dict(mismatch_count=4, total_count=32, max_diff=0.2))
    (tmp_path / "cann_correctness_eval_test.json").write_text(
        json.dumps(dict(result_stage="correctness", operators=[dict(rel_path="level1/exp", cases=[case])])),
        encoding="utf-8",
    )
    if device_log:
        logs = tmp_path / "device-logs"
        logs.mkdir()
        (logs / "device.log").write_text(
            "fault kernel_name=exp_kernel\nerrcode:(32) errorStr: vector MTE failure subErrType: 0x800000\n"
        )
    value = summarize(tmp_path, "level1/exp", "level1/exp_1")
    result = public_measurement(value, dict(metric_group="timing"), "level1/exp_1")
    assert result["correctness_status"] == "failed"
    assert result["failure_log"]["available"]
    assert result["failure_log"]["stage"] == ("runtime" if runtime else "correctness")
    assert ("launch failed" if runtime else "MARE(0.2)") in result["failure_log"]["text"]
    assert "123456" not in json.dumps(result) and "/work/user" not in json.dumps(result)
    if device_log:
        assert result.get("runtime_diagnostics") == dict(
            kernel="exp_kernel",
            core_error=32,
            message="vector MTE failure",
            sub_error="0x800000",
        )
        assert "vector MTE failure" in result["failure_log"]["text"]
    else:
        assert "runtime_diagnostics" not in result


def test_profile_stages_verifier_resources_before_dispatch(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.cannbench.benchmark import CannBench
    from corsi.adapters.benchmark.cannbench.measurements import profile_summary, profiling
    from corsi.adapters.benchmark.cannbench.measurements.scripts import run_profiled_evaluation
    from corsi.adapters.shared.project_bundle import pack
    from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs

    dataset, source, _ = inputs(tmp_path)
    (dataset / "tasks/level1/exp/cases.yaml").write_text("cases: [{case_id: 1}]")
    config = CannBench.resolve_config(
        dict(
            variant="fixed-operator",
            dataset_root=str(dataset),
            operators=["level1/exp"],
            mode="official",
            eval=dict(command="bash scripts/run_evaluation.sh", timeout=20),
        ),
        base_dir=None,
    )
    verifier = tmp_path / "verifier"
    benchmark = CannBench(verifier, "test", config, "probe", "probe", "probe")

    def dispatch(argv, *, timeout):
        tools = next((verifier / "probe-workspaces").iterdir()) / "tools"
        for name, module in (("run_profiled_evaluation.py", run_profiled_evaluation), ("summary.py", profile_summary)):
            assert (tools / name).read_bytes() == Path(module.__file__).read_bytes()
        assert str(tools / "run_profiled_evaluation.py") in " ".join(argv)
        assert json.loads((tools / "request.json").read_text())["metric_group"] == "Memory"
        return dict(code=124, timed_out=True, stdout="", stderr="")

    monkeypatch.setattr(profiling, "run", dispatch)
    result = benchmark.measure_probe(pack(source), {"case_id": "1", "metric_group": "Memory"}, timeout=10)
    assert result["reason"] == "probe_timeout"
    from corsi.adapters.benchmark.cannbench.measurements.profile_summary import FAILURE_LOG_BYTES, failure_log

    truncated = failure_log("RuntimeError: earlier context\n" * 10000 + "RuntimeError: final failure", "runtime")
    assert truncated["truncated"] is True
    assert len(truncated["text"].encode()) <= FAILURE_LOG_BYTES
    assert truncated["text"].endswith("RuntimeError: final failure")
