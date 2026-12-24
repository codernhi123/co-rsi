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


def test_native_adapters_reject_each_others_artifacts(tmp_path, monkeypatch):
    import json

    from corsi.adapters.benchmark.evalplus import benchmark as shared
    from corsi.adapters.benchmark.humanevalplus.benchmark import HumanEvalPlus
    from corsi.adapters.benchmark.mbppplus.benchmark import MBPPPlus
    from corsi.substrate.preparation import PreparationContext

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
    for adapter, peer in ((HumanEvalPlus, MBPPPlus), (MBPPPlus, HumanEvalPlus)):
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
    from pathlib import Path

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
        runner = (root / "runner.py").read_bytes()
        assert (target + ".native.v1").encode() in runner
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
