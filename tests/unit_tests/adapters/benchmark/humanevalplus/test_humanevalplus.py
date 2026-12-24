import hashlib
import json

import pytest

from corsi.adapters.benchmark.evalplus import benchmark as shared
from corsi.adapters.benchmark.humanevalplus import benchmark as mod
from corsi.adapters.benchmark.humanevalplus.official import ScoringError, interpret
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import PreparationContext, ScoringContext
from examples.humanevalplus_judge.src.gate import admit


def row():
    return dict(
        task_id="HumanEval/0",
        prompt='def f(x):\n    """Return x."""\n',
        canonical_solution="    return x\n",
        entry_point="f",
        base_input=[[1]],
        plus_input=[[0], [2]],
        atol=0,
    )


def report(base="pass", plus="pass"):
    return dict(
        schema="humanevalplus.native.v1",
        task_id="HumanEval/0",
        evaluator="evalplus:0.3.1",
        suites=dict(
            base=dict(status=base, total=1, passed=int(base == "pass")),
            plus=dict(status=plus, total=2, passed=2 if plus == "pass" else 1),
        ),
    )


@pytest.mark.parametrize(
    "base,plus,correct", [("pass", "pass", 1), ("pass", "fail", 0), ("fail", "pass", 0), ("pass", "timeout", 0)]
)
def test_native_requires_both_suites(base, plus, correct):
    assert interpret(report(base, plus), row())["correct"] == correct


@pytest.mark.parametrize(
    "field,value", [("total", 0), ("total", 1), ("passed", 3), ("passed", True), ("status", "error")]
)
def test_invalid_native_result_is_not_a_wrong_answer(field, value):
    r = report()
    r["suites"]["plus"][field] = value
    with pytest.raises(ScoringError):
        interpret(r, row())


def prepare(tmp_path, monkeypatch):
    path = tmp_path / "data.jsonl"
    path.write_text(json.dumps(row()) + "\n")
    monkeypatch.setattr(shared, "image_identity", lambda _: "sha256:pinned")
    config = mod.HumanEvalPlus.resolve_config(
        dict(dataset=str(path), image="local", task_ids=["HumanEval/0"]), base_dir=tmp_path
    )
    p = mod.HumanEvalPlus.prepare(config, PreparationContext(tmp_path, "test-run", "prepare-1", None))
    context = ScoringContext(p, config, directory=tmp_path, run_id="test-run", root_id="root")
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-1")
    b = mod.HumanEvalPlus.create(p, context)
    task = Task(**p["tasks"][0])
    result = dict(
        status="completed",
        answer=row()["prompt"] + row()["canonical_solution"],
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
        snapshot_id="candidate",
    )
    return b, task, result, p


def test_preparation_grade_archive_hidden_tests_and_digest(tmp_path, monkeypatch):
    b, t, r, p = prepare(tmp_path, monkeypatch)
    assert "canonical_solution" not in json.dumps(p["tasks"])
    assert "plus_input" not in json.dumps(p["tasks"])
    calls = []

    def native(row, solution, **kwargs):
        calls.append((row, solution, kwargs))
        return dict(
            report=report(),
            scores=interpret(report(), row),
            solution_sha256=hashlib.sha256(solution.encode()).hexdigest(),
        )

    monkeypatch.setattr(mod, "evaluate_solution", native)
    score = b.grade(t, r, timeout=10)
    assert score["scores"]["correct"] == 1 and "public_feedback" not in score
    ref = score["artifacts"][0]
    raw = (tmp_path / ref["path"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == ref["sha256"]
    assert json.loads(raw)["context"]["snapshot_id"] == "candidate"
    assert calls[0][2] == dict(image="sha256:pinned", timeout=10, runner_bytes=mod.HumanEvalPlus.runner_source())
    (tmp_path / "data.jsonl").write_text("changed external source")
    assert b.context.read_artifact(b.grading["dataset"])


def test_identity_mismatch_never_executes_code(tmp_path, monkeypatch):
    b, t, r, p = prepare(tmp_path, monkeypatch)
    r["content_id"] = "wrong"
    monkeypatch.setattr(mod, "evaluate_solution", lambda *a, **k: pytest.fail("must not execute"))
    with pytest.raises(AdapterError):
        b.grade(t, r, timeout=10)


def test_environment_error_produces_no_score(tmp_path, monkeypatch):
    b, t, r, p = prepare(tmp_path, monkeypatch)

    def broken(*a, **k):
        raise ScoringError("missing image")

    monkeypatch.setattr(mod, "evaluate_solution", broken)
    with pytest.raises(AdapterError):
        b.grade(t, r, timeout=10)


def test_changed_runner_rejected_on_restore(tmp_path, monkeypatch):
    b, t, r, p = prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "RUNNER", tmp_path / "changed.py")
    mod.RUNNER.write_bytes(b"new-code")
    with pytest.raises(ValueError):
        mod.HumanEvalPlus.create(p, b.context)


def val(score):
    return dict(split="val", complete=True, conditions={"frozen": "v1"}, metrics={"correct": score})


@pytest.mark.parametrize(
    "parent,child,allowed", [(0, 1, True), (1, 0, False), (1, 1, False), (0, 0.5, False), (0, 0, False)]
)
def test_native_gate_cannot_be_overridden_by_model(parent, child, allowed):
    decision = admit(val(child), val(parent), pairwise={"outcome": "candidate_win"}, ctx=None)
    assert decision.accepted is allowed


def test_gate_refuses_mismatched_conditions():
    child = val(1)
    child["conditions"] = {"frozen": "v2"}
    with pytest.raises(ValueError):
        admit(child, val(0), pairwise=None, ctx=None)


def test_model_review_reuses_structured_common_judge():
    from corsi.adapters.benchmark.humanevalplus.judge import judge_solution
    from corsi.adapters.benchmark.judge.client import attempt_usage

    class Model:
        def complete(self, messages, timeout):
            self.messages = messages
            return json.dumps(
                dict(status="fail", score=0, reason="For x=2 this returns 1", evidence_refs=["source"])
            ), attempt_usage(10, 5, 0)

    model = Model()
    result = judge_solution("anonymous", "Return the supplied integer.", "def f(x): return 1", client=model)
    assert result["checks"][0]["status"] == "fail"
    assert result["usage"]["requests"] == 1
    assert result["checks"][0]["evidence_refs"] == ["source"]
    assert "Return the supplied integer." in json.dumps(model.messages)


def test_container_cleanup_uncertainty_is_not_a_wrong_answer(monkeypatch):
    from corsi.adapters.benchmark.evalplus import official as shared_runner
    from corsi.adapters.benchmark.humanevalplus import official
    from corsi.substrate.process.supervision import ExecutionUncertain

    monkeypatch.setattr(shared_runner, "run_supervised", lambda *a, **k: json.dumps(report()))
    monkeypatch.setattr(shared_runner, "run", lambda *a, **k: dict(code=0, timed_out=False, stdout="still-present"))
    with pytest.raises(ExecutionUncertain):
        official.evaluate_solution(row(), "def f(x): return x", image="local", timeout=30)


def test_execution_error_still_checks_cleanup(monkeypatch):
    from corsi.adapters.benchmark.evalplus import official as shared_runner
    from corsi.adapters.benchmark.humanevalplus import official

    calls = []

    def broken(*a, **k):
        raise RuntimeError("command deadline")

    def docker(args, **kwargs):
        calls.append(args)
        return dict(code=0, timed_out=False, stdout="")

    monkeypatch.setattr(shared_runner, "run_supervised", broken)
    monkeypatch.setattr(shared_runner, "run", docker)
    with pytest.raises(ScoringError):
        official.evaluate_solution(row(), "while True: pass", image="local", timeout=30)
    assert [x[1] for x in calls] == ["rm", "ps"]


@pytest.mark.parametrize("conditions", [None, {}, [], ["not-a-report"]])
def test_gate_requires_explicit_condition_mapping(conditions):
    parent = val(0)
    child = val(1)
    parent["conditions"] = child["conditions"] = conditions
    with pytest.raises(ValueError):
        admit(child, parent, pairwise=None, ctx=None)


@pytest.mark.parametrize("splits", [{}, {"HumanEval/0": "unknown"}, {"HumanEval/0": "train", "extra": "val"}])
def test_explicit_task_splits_require_exact_selected_set(tmp_path, splits):
    with pytest.raises(ValueError):
        mod.HumanEvalPlus.resolve_config(
            dict(dataset="data.jsonl", image="local", task_ids=["HumanEval/0"], task_splits=splits), base_dir=tmp_path
        )


def test_disjoint_task_splits_are_frozen_without_exposing_tests(tmp_path, monkeypatch):
    rows = [dict(row(), task_id="HumanEval/" + str(i)) for i in range(3)]
    path = tmp_path / "data.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows))
    splits = dict(zip([r["task_id"] for r in rows], ["train", "val", "test"], strict=True))
    monkeypatch.setattr(shared, "image_identity", lambda _: "sha256:pinned")
    config = mod.HumanEvalPlus.resolve_config(
        dict(dataset=str(path), image="local", task_ids=list(splits), task_splits=splits), base_dir=tmp_path
    )
    prepared = mod.HumanEvalPlus.prepare(config, PreparationContext(tmp_path, "test-run", "prepare", None))
    assert {t["task_id"]: t["split"] for t in prepared["tasks"]} == splits
    assert "canonical_solution" not in json.dumps(prepared["tasks"])
    assert "plus_input" not in json.dumps(prepared["tasks"])
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="test-run", root_id="root")
    private = json.loads(context.read_artifact(prepared["private_artifacts"][0]))
    assert {k: v["split"] for k, v in private.items()} == splits


def test_grade_mounts_snapshot_after_runner_changes(tmp_path, monkeypatch):
    from pathlib import Path

    from corsi.adapters.benchmark.evalplus import official as executor
    from corsi.adapters.benchmark.humanevalplus import official

    path = tmp_path / "runner.py"
    original = mod.RUNNER.read_bytes()
    path.write_bytes(original)
    frozen = mod.HumanEvalPlus.runner_source()
    monkeypatch.setattr(mod, "RUNNER", path)
    monkeypatch.setattr(official, "RUNNER", path)
    adapter, task, result, prepared = prepare(tmp_path, monkeypatch)
    path.write_bytes(b"changed after create")
    mounted = []

    def simulate(command, *, data, timeout):
        mount = command[command.index("--mount") + 1]
        root = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
        mounted.append((root / "runner.pyz").read_bytes())
        assert "--interactive" in command
        assert not (root / "request.json").exists()
        assert json.loads(data) == dict(row=row(), solution=result["answer"])
        return json.dumps(report())

    monkeypatch.setattr(executor, "run_supervised", simulate)
    monkeypatch.setattr(executor, "run", lambda *a, **kw: dict(code=0, timed_out=False, stdout=""))
    assert adapter.grade(task, result, timeout=60)["scores"]["correct"] == 1
    assert mounted == [frozen]
    assert hashlib.sha256(mounted[0]).hexdigest() == prepared["conditions"]["grading"]["runner_sha256"]
    with pytest.raises(ValueError, match="grading conditions changed"):
        mod.HumanEvalPlus.create(prepared, adapter.context)
