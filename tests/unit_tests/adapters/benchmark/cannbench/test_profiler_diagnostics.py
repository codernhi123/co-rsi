from types import SimpleNamespace

from corsi.adapters.benchmark.cannbench.measurements.profiler_diagnostics import attach_storage_failure


def test_device_storage_failure_is_explicit_and_keeps_correctness(tmp_path):
    logs = tmp_path / "device-logs/debug/plog"
    logs.mkdir(parents=True)
    (logs / "profiler.log").write_text(
        "PRIVATE unrelated log\n[ERROR] Available volume:0 (0MB) less than 20MB. Data will not be collected.\n"
    )
    benchmark = SimpleNamespace(config={"eval": {"kind": "local"}})
    value = dict(available=False, correctness_status="passed", reason="no_selected_case_kernel_timing")
    attach_storage_failure(benchmark, {"reports": str(tmp_path)}, "unused", value, lambda: 10)
    assert value["reason"] == "profiler_storage_exhausted"
    assert value["correctness_status"] == "passed"
    assert value["failure_log"]["stage"] == "profiling"
    assert "Available volume:0" in value["failure_log"]["text"]
    assert "PRIVATE" not in value["failure_log"]["text"]
