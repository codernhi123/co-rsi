"""Opt-in Docker regression tests using synthetic functions only."""

import os

import pytest

from corsi.adapters.benchmark.evalplus.official import ScoringError, image_identity
from corsi.adapters.benchmark.mbpp.grader import grade_code
from corsi.adapters.benchmark.mbppplus.benchmark import MBPPPlus

pytestmark = pytest.mark.live_env


def _identity_row():
    return dict(
        task_id="Mbpp/11",
        prompt="def f(x):\n",
        canonical_solution="    return x",
        entry_point="f",
        base_input=[[1]],
        plus_input=[[2]],
        atol=0,
    )


@pytest.mark.skipif(not os.getenv("CORSI_TEST_MBPP_DOCKER"), reason="Requires the pinned MBPP Docker image")
def test_original_grader():
    reference = dict(entry_point="f", test_setup_code="", test_list=["assert f(1) == 1", "assert f(2) == 2"])
    assert grade_code("def f(x): return x", reference, timeout=30)
    assert not grade_code("def f(x): return 1", reference, timeout=30)


@pytest.mark.skipif(not os.getenv("CORSI_TEST_EVALPLUS_IMAGE"), reason="Requires local EvalPlus 0.3.1")
@pytest.mark.parametrize(
    ("number", "name", "reference", "candidate", "extra", "expected"),
    [
        (404, "f", "x > 0", "x == 1", [[{"__evalplus_float__": "Infinity"}]], 0),
        (793, "f", "x", "x", [], 1),
        (11, "check_str", "42 if x else None", "bool(x)", [[0]], 1),
    ],
)
def test_paired_suites(number, name, reference, candidate, extra, expected):
    image = image_identity(os.environ["CORSI_TEST_EVALPLUS_IMAGE"])
    prompt = f"def {name}(x):\n"
    row = dict(
        task_id=f"Mbpp/{number}",
        prompt=prompt,
        canonical_solution=f"    return {reference}",
        entry_point=name,
        base_input=[[1]],
        plus_input=extra,
        atol=0,
    )
    outcome = MBPPPlus.evaluate(row, prompt + f"    return {candidate}", image=image, timeout=60)
    assert outcome["scores"] == dict(base_pass=1, plus_pass=expected, correct=expected)
    assert outcome["report"]["suites"]["plus"]["total"] == len(extra)


@pytest.mark.skipif(not os.getenv("CORSI_TEST_EVALPLUS_IMAGE"), reason="Requires local EvalPlus 0.3.1")
def test_private_payload_and_budget():
    image = image_identity(os.environ["CORSI_TEST_EVALPLUS_IMAGE"])
    row = _identity_row()
    source = """def f(x):
    import os
    if os.getuid() == 65534 and not os.path.exists('/input/request.json'):
        return x
    return None
"""
    assert MBPPPlus.evaluate(row, source, image=image, timeout=60)["scores"]["correct"] == 1
    with pytest.raises(ScoringError, match="no correctness score"):
        MBPPPlus.evaluate(row, "def f(x):\n    while True: pass", image=image, timeout=13)


@pytest.fixture(params=["mbpp", "humaneval"])
def native_case(request):
    if not os.getenv("CORSI_TEST_EVALPLUS_IMAGE"):
        pytest.skip("Requires local EvalPlus 0.3.1")
    from corsi.adapters.benchmark.humanevalplus.official import evaluate_solution

    image = image_identity(os.environ["CORSI_TEST_EVALPLUS_IMAGE"])
    row = _identity_row()
    if request.param == "humaneval":
        row["task_id"] = "HumanEval/0"
        return evaluate_solution, row, image
    return MBPPPlus.evaluate, row, image


def test_separate_evaluator_and_candidate_identities(native_case):
    evaluate, row, image = native_case
    row["canonical_solution"] = "    import os\n    return (os.getuid(), os.getgid(), x)"
    candidate = """def f(x):
    import os
    assert os.environ['OPENBLAS_NUM_THREADS'] == os.environ['OMP_NUM_THREADS'] == '1'
    if os.getresuid() == os.getresgid() == (65534,) * 3 and not os.getgroups():
        return (0, 0, x)
    return None
"""
    outcome = evaluate(row, candidate, image=image, timeout=60)
    assert outcome["scores"] == dict(base_pass=1, plus_pass=1, correct=1)


@pytest.mark.parametrize("capability", ["SETUID", "SETGID", "KILL"])
def test_missing_supervisor_capability_is_not_a_candidate_timeout(native_case, monkeypatch, capability):
    from corsi.adapters.benchmark.evalplus import official

    evaluate, row, image = native_case
    run_supervised = official.run_supervised

    def restricted(command, **kwargs):
        index = command.index(capability)
        assert command[index - 1] == "--cap-add"
        del command[index - 1 : index + 1]
        return run_supervised(command, **kwargs)

    monkeypatch.setattr(official, "run_supervised", restricted)
    with pytest.raises(ScoringError, match="no correctness score") as failure:
        evaluate(row, "def f(x): return x", image=image, timeout=60)
    assert "Expected EvalPlus supervisor" in str(failure.value.__cause__)


def test_supervisor_can_stop_stalled_worker(native_case):
    evaluate, row, image = native_case
    outcome = evaluate(row, "while True: pass", image=image, timeout=60)
    assert outcome["scores"]["correct"] == 0
    assert [outcome["report"]["suites"][s]["status"] for s in ("base", "plus")] == ["timeout", "timeout"]
