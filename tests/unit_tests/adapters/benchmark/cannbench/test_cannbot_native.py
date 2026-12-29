import json

import pytest

from corsi.adapters.benchmark.cannbench.measurements.native_export import project
from corsi.adapters.benchmark.cannbench.measurements.native_profile import argv, has_requested_metrics
from corsi.adapters.benchmark.cannbench.measurements.profiling import validate_request


def test_native_request_preserves_requested_tool_and_rejects_commands():
    value = validate_request(
        dict(
            case_id="1", tool="msopprof", metric_group="Roofline", kernel="transpose_kernel", launch_count=2, warm_up=3
        ),
        {"1": "level3/transpose_1"},
    )
    assert value["tool"] == "msopprof" and value["metric_group"] == "Roofline"
    args = argv(value, "/reports/native", ["python", "runner.py"])
    assert "--aic-metrics=Roofline" in args and "--launch-count=2" in args
    with pytest.raises(ValueError):
        validate_request(dict(case_id="1", tool="msopprof", metric_group="BasicInfo"), {"1": "x"})


@pytest.mark.parametrize("changes", [dict(kernel="x; rm -rf /"), dict(tool="shell")])
def test_native_request_rejects_invalid_tool_or_kernel(changes):
    base = dict(
        case_id="1", tool="msopprof", metric_group="Roofline", kernel="transpose_kernel", launch_count=2, warm_up=3
    )
    with pytest.raises(ValueError):
        validate_request(dict(base, **changes), {"1": "level3/transpose_1"})


def test_msopprof_core_metrics_bind_to_basic_identity_not_neighbor_name(tmp_path):
    folder = tmp_path / "capture"
    folder.mkdir()
    (folder / "OpBasicInfo.csv").write_text("Op Name,Task Duration(us),Address,Details\ntarget,4,123,PRIVATE\n")
    (folder / "Memory.csv").write_text(
        "block_id,sub_block_id,aiv_main_mem_read_bw(GB/s)\n0,vector0,2.5\n1,vector0,NA\n"
    )
    (folder / "ArithmeticUtilization.csv").write_text("block_id,aiv_vec_ratio\n0,0.9\n")
    (folder / "other.csv").write_text("Op Name,Duration(us)\ngolden,100\n")
    (folder / "trace.json").write_text(
        json.dumps(
            dict(traceEvents=[dict(name="Warp_0", ph="X", ts=10, dur=4, args=dict(core_id=0, secret="PRIVATE"))])
        )
    )
    value = project(tmp_path, ["target"])
    memory = next(t for t in value["tables"] if t["file"].endswith("Memory.csv"))
    assert memory["rows"][0]["metrics"]["aiv_main_mem_read_bw(GB/s)"] == 2.5
    assert "aiv_main_mem_read_bw(GB/s)" not in memory["rows"][1]["metrics"]
    assert value["kernel_timeline"][0]["location"] == dict(core_id=0)
    assert "PRIVATE" not in json.dumps(value)
    assert value["raw_inventory"][0]["sha256"]
    assert has_requested_metrics(dict(tool="msopprof", metric_group="Roofline"), value)
    assert not has_requested_metrics(dict(tool="msopprof", metric_group="MemoryDetail"), value)
    (folder / "OpBasicInfo.csv").write_text("Op Name,Task Duration(us)\ntarget,4\ngolden,8\n")
    assert not any(t["file"].endswith("Memory.csv") for t in project(tmp_path, ["target"])["tables"])


def test_msopprof_display_name_binds_only_unambiguous_measured_symbol(tmp_path):
    symbol = "_Z16sparse_row_entryIDhLi4EEvPhS0_S0_S0_S0_llllllllfiil"
    (tmp_path / "OpBasicInfo.csv").write_text("Op Name,Task Duration(us)\nsparse_row_entry,8611.64\n")
    (tmp_path / "PipeUtilization.csv").write_text("block_id,aiv_vec_ratio\n0,0.9998\n")
    value = project(tmp_path, [symbol])
    assert has_requested_metrics(dict(tool="msopprof", metric_group="BasicInfo"), value)
    assert has_requested_metrics(dict(tool="msopprof", metric_group="PipeUtilization"), value)
    assert {r["kernel"] for t in value["tables"] for r in t["rows"]} == {symbol}
    other = symbol.replace("Li4E", "Li8E")
    assert not project(tmp_path, [symbol, other])["tables"]
