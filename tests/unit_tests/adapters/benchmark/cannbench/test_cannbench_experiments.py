# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Minimal contract and platform-mailbox tests; no server or hardware use."""

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.cannbench.measurements.kernel_experiment import public_result, sandbox_argv
from corsi.adapters.benchmark.cannbench.measurements.profiling import validate_request
from corsi.adapters.benchmark.cannbench.measurements.scripts.run_kernel_experiment import (
    DEFAULT_BUILD_TIMEOUT_SECONDS,
    project_samples,
    resolve_build_timeout,
)


def test_isolated_runner_numeric_contract_and_sandbox_policy(tmp_path):
    from corsi.adapters.benchmark.cannbench.measurements.scripts import (
        run_kernel_experiment as experiment_runner,
    )

    manifest = dict(
        schema_version=1,
        hypothesis="Isolated paired stages",
        metrics={"baseline.total": "cycles", "candidate.total": "cycles"},
    )
    project = tmp_path / "probe"
    project.mkdir()
    (project / "experiment.json").write_text(json.dumps(manifest))
    (project / "build.sh").write_text("#!/bin/sh\nexit 0\n")
    (project / "run.py").write_text("""calls=0
def run(device):
    global calls
    calls+=1
    assert device==0
    return {"passed": calls!=2, "metrics":{"baseline.total":calls*10,"candidate.total":calls*5}}
""")
    output = tmp_path / "result.json"
    subprocess.run([sys.executable, experiment_runner.__file__, str(project), str(output), "0"], check=True)
    value = json.loads(output.read_text())
    value["stdout"] = "PRIVATE SERVER LOG"
    result = public_result(value, manifest)
    assert result["verdict"] == "FAIL" and result["metrics"][0]["median"] == 30
    assert result["metrics"][1]["median"] == 15
    assert result["provenance"] == "agent_authored_microprobe" and "stdout" not in result
    assert result["repeat"] == 3 and result["warmup"] == 1
    with pytest.raises(ValueError):
        project_samples(
            [dict(passed=True, metrics={"baseline.total": float("nan"), "candidate.total": 1})] * 3,
            manifest,
        )
    argv = sandbox_argv(
        "approved-image:local",
        "/nonce/project",
        "/nonce/tools",
        "/nonce/output",
        "6",
        "corsi-probe-test",
    )
    assert {
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--user=10001:10001",
        "--pull=never",
    } <= set(argv)
    assert "--device=/dev/davinci6" in argv and not any("docker.sock" in a or "/root" in a for a in argv)
    actual = sandbox_argv(
        "approved-image:local",
        "/nonce/project",
        "/nonce/tools",
        "/nonce/output",
        "6",
        "corsi-probe-test",
        devices=["/dev/davinci6", "/dev/davinci_manager", "/dev/hisi_hdc"],
        groups=[1000],
    )
    assert "--device=/dev/devmm_svm" not in actual and "--group-add=1000" in actual
    with pytest.raises(ValueError):
        sandbox_argv(
            "approved-image:local",
            "/nonce/project",
            "/nonce/tools",
            "/nonce/output",
            "6",
            "corsi-probe-test",
            devices=["/dev/davinci6", "/dev/davinci_manager", "/dev/mem"],
        )


@pytest.mark.parametrize(
    "payload",
    [
        dict(kind="experiment", experiment="../escape"),
        dict(kind="experiment", experiment="ok", command="ssh"),
    ],
)
def test_validate_request_rejects_invalid_experiment_requests(payload):
    with pytest.raises(ValueError):
        validate_request(payload, {})


@pytest.mark.skipif(os.name != "posix", reason="Platform uses POSIX")
def test_microprobe_preserves_parent_and_reuses_without_call_quota(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.cannbench.benchmark import CannBench
    from corsi.adapters.benchmark.cannbench.tools import measure_kernel_experiment
    from corsi.contracts.benchmark_tools import ToolContext
    from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs

    dataset, source, _ = inputs(tmp_path)
    root = tmp_path / "session"
    workspace, state = root / "workspace", root / "state"
    workspace.mkdir(parents=True)
    state.mkdir()
    (workspace / "project").mkdir()
    (workspace / "project/source.cpp").write_text("original source")
    original = {"project/source.cpp": b"original source", "delivery.json": b'{"status":"initial"}'}
    (workspace / "delivery.json").write_bytes(original["delivery.json"])

    def read_candidate_bytes(path):
        content = original.get(path)
        if content is None:
            raise KeyError(path)
        return content

    candidate = SimpleNamespace(
        list_paths=lambda: tuple(original),
        read_bytes=read_candidate_bytes,
        access=lambda p: "editable" if p == "delivery.json" else "readonly",
    )
    records, measured = [], []
    from corsi.kernel.dispatch.worker_model import WorkerArtifacts

    worker = tmp_path / "worker"
    worker.mkdir()
    persisted = WorkerArtifacts(worker)

    def record(name, value):
        persisted(name, value)
        records.append((name, value))

    config = CannBench.resolve_config(
        dict(
            variant="fixed-operator",
            dataset_root=str(dataset),
            operators=["level1/exp"],
            train=1,
            val=1,
            mode="official",
            eval=dict(command="bash scripts/run_evaluation.sh", device="6", timeout=30),
            profiling=dict(max_calls=3),
        ),
        base_dir=None,
    )
    (dataset / "tasks/level1/exp/cases.yaml").write_text("cases: [{case_id: 1}]")
    context = ToolContext("test", workspace, time.monotonic() + 30, record, candidate, config, root, 4096)
    (workspace / "delivery.json").write_text('{"status":"implemented"}')
    probe = tmp_path / "copy_probe"
    probe.mkdir()
    manifest = dict(schema_version=1, hypothesis="internal copy cycle timing", metrics={"copy_in": "cycles"})
    (probe / "experiment.json").write_text(json.dumps(manifest))
    (probe / "build.sh").write_text("build minimal extension")
    (probe / "run.py").write_text("own minimal kernel runner")

    def execute(bundle, spec, *, timeout):
        from corsi.adapters.shared.project_bundle import unpack

        frozen = unpack(bundle, tmp_path / "captured")
        assert (frozen / "run.py").read_text() == "own minimal kernel runner"
        assert not (frozen / "project/source.cpp").exists()
        measured.append(spec)
        return public_result(
            project_samples([dict(passed=True, metrics={"copy_in": n}) for n in (2, 4, 6)], spec),
            spec,
        )

    monkeypatch.setattr(CannBench, "measure_experiment", lambda self, *args, **kwargs: execute(*args, **kwargs))
    files = {p.name: p.read_text() for p in probe.iterdir()}
    first = measure_kernel_experiment("copy_probe", files, context=context)
    second = measure_kernel_experiment("inline_probe", files, context=context)
    assert first["metrics"][0]["median"] == 4 and second == first and len(measured) == 1
    assert not measure_kernel_experiment("../../private", files, context=context)["available"]
    repeated = measure_kernel_experiment("copy_probe", files, context=context)
    assert repeated == first and len(measured) == 1
    assert config["profiling"]["max_calls"] is None
    assert (workspace / "project/source.cpp").read_bytes() == original["project/source.cpp"]
    assert len([r for k, r in records if k.startswith("profiling-experiment-source-")]) == 1
    assert len([r for k, r in records if k.startswith("profiling-probe-")]) == 4
    assert len(list((worker / "artifacts").glob("profiling-probe-*.json"))) == 4


def test_kernel_experiment_stages_and_executes_verifier_runner(tmp_path, monkeypatch):
    from pathlib import Path

    from corsi.adapters.benchmark.cannbench.benchmark import CannBench
    from corsi.adapters.benchmark.cannbench.measurements import kernel_experiment
    from corsi.adapters.benchmark.cannbench.measurements.scripts import run_kernel_experiment
    from corsi.adapters.shared.project_bundle import pack
    from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs

    dataset, project, _ = inputs(tmp_path)
    manifest = dict(schema_version=1, hypothesis="Verifier runner", metrics={"latency": "us"})
    (project / "experiment.json").write_text(json.dumps(manifest))
    (project / "run.py").write_text("def run(device): return {'passed': True, 'metrics': {'latency': 7}}")
    config = CannBench.resolve_config(
        dict(
            variant="fixed-operator",
            dataset_root=str(dataset),
            operators=["level1/exp"],
            mode="official",
            eval=dict(command="bash scripts/run_evaluation.sh", device="6", timeout=20),
        ),
        base_dir=None,
    )
    verifier = tmp_path / "verifier"
    benchmark = CannBench(verifier, "test", config, "probe", "probe", "probe")

    def dispatch(argv, *, timeout):
        workspace = next((verifier / "experiment-workspaces").iterdir())
        runner = workspace / "tools/run_kernel_experiment.py"
        assert runner.read_bytes() == Path(run_kernel_experiment.__file__).read_bytes()
        assert "/tools/run_kernel_experiment.py" in " ".join(argv)
        subprocess.run(
            [
                sys.executable,
                "-I",
                str(runner),
                str(workspace / "project"),
                str(workspace / "reports/result.json"),
                "0",
            ],
            check=True,
            timeout=10,
        )
        return dict(code=0, timed_out=False, stdout="", stderr="")

    monkeypatch.setattr(kernel_experiment, "device_capabilities", lambda *a: {})
    monkeypatch.setattr(kernel_experiment, "run", dispatch)
    result = benchmark.measure_experiment(pack(project), manifest, timeout=10)
    assert result["verdict"] == "PASS"
    assert result["metrics"][0]["median"] == 7


@pytest.mark.parametrize("raw", ["-5"])
def test_build_timeout_rejects_unusable_overrides(raw):
    """A bad or non-positive override must fall back, not abort the build instantly."""
    assert resolve_build_timeout(raw) == DEFAULT_BUILD_TIMEOUT_SECONDS


def test_public_result_keeps_build_timeout_distinct_from_build_failed():
    """Downstream must be able to tell a hang from a compile error."""
    assert resolve_build_timeout("120") == 120
    manifest = {"schema_version": 1, "hypothesis": "h", "metrics": []}
    timeout = public_result(dict(available=False, reason="experiment_build_timeout"), manifest)
    failed = public_result(dict(available=False, reason="experiment_build_failed"), manifest)
    assert timeout["reason"] == "experiment_build_timeout"
    assert failed["reason"] == "experiment_build_failed"
    assert timeout["reason"] != failed["reason"]
    other = public_result(dict(available=False, reason="something_else"), manifest)
    assert other["reason"] == "experiment_unavailable"
