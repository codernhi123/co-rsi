import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.cannbench.analysis_probe import CANNAnalysisProbeSession
from corsi.adapters.benchmark.cannbench.benchmark import CannBench
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs


@pytest.fixture
def analysis(tmp_path, monkeypatch):
    dataset, _, _ = inputs(tmp_path)
    (dataset / "tasks/level1/exp/cases.yaml").write_text("cases: [{case_id: 1}]")
    files = {
        ".diagnosis/REPORT.md": b"",
        "joint-context/manifest.json": json.dumps(
            dict(branches=[dict(branch_slot=i, parent=f"parent-{i}") for i in range(2)])
        ).encode(),
    }
    for i in range(2):
        for name, raw in {
            "build.sh": b"build",
            "setup.py": b"installer",
            "csrc/op_kernel/kernel.cpp": f"parent {i}".encode(),
        }.items():
            files[f"joint-context/parents/{i}/project/{name}"] = raw
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    state.mkdir()
    for name, raw in files.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    config = CannBench.resolve_config(
        dict(
            variant="fixed-operator",
            dataset_root=str(dataset),
            operators=["level1/exp"],
            train=1,
            val=1,
            test=0,
            mode="official",
            eval=dict(command="bash scripts/run_evaluation.sh", timeout=30),
        ),
        base_dir=None,
    )
    records, measured = {}, []
    ctx = SimpleNamespace(
        call_id="diagnosis",
        config={
            "benchmark": json.dumps(
                dict(module="corsi.adapters.benchmark.cannbench.benchmark", name="CannBench", config=config)
            )
        },
        record=records.__setitem__,
    )
    candidate = SimpleNamespace(
        list_paths=lambda: tuple(files),
        read_bytes=files.__getitem__,
        access=lambda p: "editable" if p == ".diagnosis/REPORT.md" else "readonly",
    )
    service = CANNAnalysisProbeSession(workspace, state, candidate, ctx, {}, timeout=60, uid=None, max_bytes=100000)

    def measure(data, request, **kwargs):
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            measured.append(archive.extractfile("csrc/op_kernel/kernel.cpp").read())
        return dict(available=True, build_status="passed", correctness_status="passed", elapsed_us=5)

    monkeypatch.setattr(service.benchmark, "measure_probe", measure)
    return service, files, measured, records


def request(**kwargs):
    return dict(kind="analysis_case", parent_slot=1, case_id="1", metric_group="timing", **kwargs)


def test_analysis_measures_assigned_parent_and_reuses_exact_source(analysis):
    service, files, measured, _ = analysis
    first = service.query(request())
    again = service.query(request())
    assert first["parent_snapshot_id"] == "parent-1"
    assert first["diagnostic_only"] and again["measurement_reuse"]["hit"]
    assert measured == [b"parent 1"]
    assert "delivery_source_sha256" not in first
    assert not list(service.benchmark.directory.glob("correct-*"))
    invalid = request()
    invalid["parent_slot"] = 99
    assert not service.query(invalid)["available"]
    assert measured == [b"parent 1"]


def test_analysis_variant_does_not_change_parent_and_protects_build(analysis, monkeypatch):
    service, files, measured, _ = analysis
    prefix = "joint-context/parents/1/project/"
    variant = {p[len(prefix) :]: b for p, b in files.items() if p.startswith(prefix)}
    variant["csrc/op_kernel/kernel.cpp"] = b"isolated probe"
    monkeypatch.setattr(
        "corsi.adapters.benchmark.cannbench.measurements.branch_source.read_branch", lambda *args: dict(variant)
    )
    assert service.query(request(source="variant"))["available"]
    assert measured == [b"isolated probe"]
    assert (service.workspace / prefix / "csrc/op_kernel/kernel.cpp").read_bytes() == b"parent 1"
    variant["build.sh"] = b"run arbitrary command"
    assert not service.query(request(source="variant"))["available"]
    assert measured == [b"isolated probe"]
    (service.workspace / prefix / "csrc/op_kernel/kernel.cpp").write_bytes(b"parent mutation")
    assert not service.query(request())["available"]


def test_analysis_calls_are_not_limited_by_legacy_count(analysis):
    from corsi.adapters.benchmark.cannbench.measurements.profiling import normalize

    assert normalize({})["max_calls"] is None
    assert normalize(dict(max_calls=1))["max_calls"] is None
    service, _, measured, _ = analysis
    service.limits["max_calls"] = 1  # legacy frozen input is not a count gate
    for i in range(6):
        value = service.query(dict(request(), steps={f"stage{i}": ["target"]}))
        assert value["available"], value
    assert len(measured) == 6 and service.charged["case"] == 6
    service.spent["case"] = service.limits["total_timeout"]
    assert not service.query(dict(request(), steps={"expired": ["target"]}))["available"]


def test_storage_exhaustion_stops_new_analysis_measurements(analysis, monkeypatch):
    service, _, _, _ = analysis
    measured = []

    def measure(*args, **kwargs):
        measured.append(1)
        return dict(
            available=False,
            reason="profiler_storage_exhausted",
            correctness_status="passed",
            profiler_diagnostics=dict(category="storage_exhausted"),
        )

    monkeypatch.setattr(service.benchmark, "measure_probe", measure)
    assert service.query(request())["reason"] == "profiler_storage_exhausted"
    second = service.query(dict(request(), steps={"changed": ["kernel"]}))
    assert second["reason"] == "profiler_storage_exhausted"
    assert second["correctness_status"] == "unknown"
    assert measured == [1]
