"""Opt-in Docker regression tests using synthetic functions only."""

import os

import pytest

from corsi.adapters.benchmark.evalplus.official import ScoringError, image_identity
from corsi.adapters.benchmark.mbpp.grader import grade_code
from corsi.adapters.benchmark.mbppplus.benchmark import MBPPPlus

pytestmark = pytest.mark.live_env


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
    row = dict(
        task_id="Mbpp/11",
        prompt="def f(x):\n",
        canonical_solution="    return x",
        entry_point="f",
        base_input=[[1]],
        plus_input=[[2]],
        atol=0,
    )
    source = """def f(x):
    import os
    if os.getuid() == 65534 and not os.path.exists('/input/request.json'):
        return x
    return None
"""
    assert MBPPPlus.evaluate(row, source, image=image, timeout=60)["scores"]["correct"] == 1
    with pytest.raises(ScoringError, match="no correctness score"):
        MBPPPlus.evaluate(row, "def f(x):\n    while True: pass", image=image, timeout=13)
