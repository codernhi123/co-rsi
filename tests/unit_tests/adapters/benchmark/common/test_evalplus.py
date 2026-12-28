"""Regression checks across native EvalPlus adapters."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize(("target", "blocked"), [("mbppplus", "humanevalplus"), ("humanevalplus", "mbppplus")])
def test_adapter_imports_without_peer(target, blocked):
    script = """
import importlib
import sys
sys.modules["corsi.adapters.benchmark." + sys.argv[2]] = None
module = importlib.import_module("corsi.adapters.benchmark." + sys.argv[1] + ".benchmark")
if sys.argv[1] == "mbppplus":
    import runpy
    sys.argv = ["mbppplus", "--help"]
    runpy.run_module("corsi.adapters.benchmark.mbppplus", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, target, blocked], check=True, timeout=30, stdout=subprocess.PIPE
    )
    if target == "mbppplus":
        assert b"--export-prompts" in result.stdout and b"--solutions" in result.stdout


@pytest.mark.parametrize(
    ("adapter_name", "peer_name"),
    [("humanevalplus", "mbppplus"), ("mbppplus", "humanevalplus")],
)
def test_native_adapters_reject_each_others_artifacts(tmp_path, monkeypatch, adapter_name, peer_name):
    import json

    from corsi.adapters.benchmark.evalplus import benchmark as shared
    from corsi.adapters.benchmark.humanevalplus.benchmark import HumanEvalPlus
    from corsi.adapters.benchmark.mbppplus.benchmark import MBPPPlus
    from corsi.substrate.preparation import PreparationContext

    adapters = {"humanevalplus": HumanEvalPlus, "mbppplus": MBPPPlus}
    adapter, peer = adapters[adapter_name], adapters[peer_name]
    assert not issubclass(MBPPPlus, HumanEvalPlus)
    assert not issubclass(HumanEvalPlus, MBPPPlus)
    monkeypatch.setattr(shared, "image_identity", lambda _: "sha256:fixture")
    row = dict(
        task_id="shared",
        prompt="def f(x):\n",
        canonical_solution="    return x",
        entry_point="f",
        base_input=[[1]],
        plus_input=[[2]],
        atol=0,
    )
    config = dict(image="local", split="test")
    monkeypatch.setattr(adapter, "read_records", staticmethod(lambda _: ({"shared": row}, ["shared"])))
    ctx = PreparationContext(tmp_path, "test-run", adapter.namespace, None)
    prepared = adapter.prepare(config, ctx)
    grading = prepared["conditions"]["grading"]
    assert grading["dataset"]["path"].endswith(f"private/{adapter.namespace}.json")
    assert grading["runner_sha256"] == adapter.kernel_digest() != peer.kernel_digest()
    assert "canonical_solution" not in json.dumps(prepared["tasks"])
    with pytest.raises(ValueError, match="grading conditions changed"):
        peer.create(prepared, None)


@pytest.mark.parametrize("target", ["humanevalplus", "mbppplus"])
def test_native_dispatch_uses_own_runner_and_report_schema(target, monkeypatch):
    import json
    from itertools import pairwise
    from pathlib import Path
    from zipfile import ZipFile

    from corsi.adapters.benchmark.evalplus import official
    from corsi.adapters.benchmark.humanevalplus import official as human
    from corsi.adapters.benchmark.mbppplus.benchmark import MBPPPlus

    evaluate = human.evaluate_solution if target == "humanevalplus" else MBPPPlus.evaluate
    peer = "mbppplus" if target == "humanevalplus" else "humanevalplus"
    suite = dict(status="pass", passed=1, total=1)
    row = dict(task_id="Mbpp/793", base_input=[[1]], plus_input=[[2]])
    report = dict(
        task_id=row["task_id"],
        evaluator="evalplus:0.3.1",
        schema=peer + ".native.v1",
        suites=dict(base=suite, plus=suite),
    )

    def simulate(command, **kwargs):
        mount = command[command.index("--mount") + 1]
        root = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
        assert command[-1] == "/input/runner.pyz"
        assert (root / "runner.pyz").stat().st_mode & 0o777 == 0o644
        assert command[command.index("--cap-drop") + 1] == "ALL"
        assert {value for flag, value in pairwise(command) if flag == "--cap-add"} == {
            "KILL",
            "SETGID",
            "SETUID",
        }
        assert command[command.index("--security-opt") + 1] == "no-new-privileges"
        assert {value for flag, value in pairwise(command) if flag == "--env"} >= {
            "OPENBLAS_NUM_THREADS=1",
            "OMP_NUM_THREADS=1",
        }
        with ZipFile(root / "runner.pyz") as bundle:
            assert set(bundle.namelist()) == {"__main__.py", "isolated_worker.py"}
            assert (target + ".native.v1").encode() in bundle.read("__main__.py")
            assert (
                bundle.read("isolated_worker.py")
                == Path(official.__file__).with_name("isolated_worker.py").read_bytes()
            )
        assert json.loads(kwargs["data"])["row"] == row
        return json.dumps(report)

    monkeypatch.setattr(official, "run_supervised", simulate)
    monkeypatch.setattr(official, "run", lambda *a, **kw: dict(timed_out=False, code=0, stdout=""))
    with pytest.raises(official.ScoringError, match="identity"):
        evaluate(row, "pass", image="local", timeout=60)
    report["schema"] = target + ".native.v1"
    assert evaluate(row, "pass", image="local", timeout=60)["scores"]["correct"] == 1
    row["plus_input"] = []
    report["suites"]["plus"] = dict(status="pass", passed=0, total=0)
    if target == "humanevalplus":
        with pytest.raises(official.ScoringError, match="incomplete"):
            evaluate(row, "pass", image="local", timeout=60)
    else:
        assert evaluate(row, "pass", image="local", timeout=60)["scores"]["correct"] == 1


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("CapPrm", ""),
        ("CapPrm", "CapPrm: 20"),
        ("CapEff", ""),
        ("CapEff", "CapEff: 20"),
        ("CapInh", ""),
        ("CapInh", "CapInh: 20"),
        ("CapAmb", ""),
        ("CapAmb", "CapAmb: 20"),
    ],
)
def test_worker_rejects_retained_or_unknown_capabilities(field, replacement):
    from corsi.adapters.benchmark.evalplus.isolated_worker import _check_capabilities

    clean = "Name: python\nCapPrm: 0\nCapEff: 0\nCapInh: 0\nCapAmb: 0\nCapBnd: e0\nNoNewPrivs: 1\n"
    _check_capabilities(clean)
    with pytest.raises(PermissionError):
        _check_capabilities(clean.replace(field + ": 0", replacement))


@pytest.mark.parametrize("flag", ["", "NoNewPrivs: 0"])
def test_worker_requires_no_new_privileges(flag):
    from corsi.adapters.benchmark.evalplus.isolated_worker import _check_capabilities

    with pytest.raises(PermissionError):
        _check_capabilities("CapPrm: 0\nCapEff: 0\nCapInh: 0\nCapAmb: 0\n" + flag)


@pytest.mark.parametrize("budget", [12.01, 13, 14, 15, 16, 60])
def test_inner_timeout_leaves_room_for_cleanup(monkeypatch, budget):
    from corsi.adapters.benchmark.evalplus import official

    def inspect(command, *, timeout, data):
        i = command.index("timeout")
        grace = float(command[i + 1].split("=")[1])
        duration = float(command[i + 2])
        assert 0 < duration < duration + grace < timeout == budget - 12
        raise RuntimeError("deadline")

    monkeypatch.setattr(official, "run_supervised", inspect)
    monkeypatch.setattr(official, "run", lambda *a, **kw: dict(timed_out=False, code=0, stdout=""))
    with pytest.raises(official.ScoringError, match="no correctness score"):
        official.evaluate_solution({}, "", image="test", timeout=budget, runner_bytes=b"test", schema="test")


@pytest.mark.parametrize("adapter_name", ["mbppplus", "humanevalplus"])
def test_bundle_reproducible_and_rejects_worker_drift(tmp_path, monkeypatch, adapter_name):
    import hashlib

    from corsi.adapters.benchmark.evalplus import official
    from corsi.adapters.benchmark.humanevalplus.benchmark import HumanEvalPlus
    from corsi.adapters.benchmark.mbppplus.benchmark import MBPPPlus

    adapter = MBPPPlus if adapter_name == "mbppplus" else HumanEvalPlus
    worker = tmp_path / "isolated_worker.py"
    monkeypatch.setattr(official, "__file__", str(tmp_path / "official.py"))
    worker.write_bytes(b"first")
    frozen = adapter.runner_source()
    assert adapter.runner_source() == frozen
    worker.write_bytes(b"second")
    assert adapter.runner_source() != frozen
    with pytest.raises(ValueError, match="grading conditions changed"):
        adapter(None, {"runner_sha256": hashlib.sha256(frozen).hexdigest()})


@pytest.mark.parametrize("method,uid", [("fork", 0), ("spawn", 65534)])
def test_isolated_check_rejects_unsafe_supervisor(monkeypatch, method, uid):
    from corsi.adapters.benchmark.evalplus import isolated_worker as worker

    monkeypatch.setattr(worker.multiprocessing, "get_start_method", lambda: method)
    monkeypatch.setattr(worker.os, "getuid", lambda: uid)
    with pytest.raises(RuntimeError, match="supervisor"):
        worker.isolated_check()


@pytest.mark.parametrize("interrupted", [False, True])
def test_isolated_check_restores_kernel_on_failure(monkeypatch, interrupted):
    from types import ModuleType

    from corsi.adapters.benchmark.evalplus import isolated_worker as worker

    kernel = ModuleType("evalplus.eval")
    original = kernel.unsafe_execute = object()

    def check():
        assert kernel.unsafe_execute is not original
        if interrupted:
            raise TimeoutError("interrupted")
        return "timeout", []

    kernel.untrusted_check = check
    package = ModuleType("evalplus")
    package.eval = kernel
    monkeypatch.setitem(sys.modules, "evalplus", package)
    monkeypatch.setattr(worker.multiprocessing, "get_start_method", lambda: "spawn")
    monkeypatch.setattr(worker.os, "getuid", lambda: 0)
    with pytest.raises(
        TimeoutError if interrupted else RuntimeError, match="interrupted" if interrupted else "initialize"
    ):
        worker.isolated_check()
    assert kernel.unsafe_execute is original


def test_worker_preserves_import_diagnostics():
    script = """
import sys
from corsi.adapters.benchmark.evalplus import isolated_worker as worker
worker._drop_privileges = lambda: None
sys.modules['evalplus.eval'] = None
worker._execute(None)
"""
    process = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=15)
    assert process.returncode != 0 and not process.stdout
    assert b"ModuleNotFoundError" in process.stderr and b"evalplus.eval" in process.stderr
