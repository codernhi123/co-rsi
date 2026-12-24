"""HumanEval+ defaults for the shared EvalPlus evaluator."""

import hashlib
from pathlib import Path

from corsi.adapters.benchmark.evalplus import official
from corsi.adapters.benchmark.evalplus.official import MAX_SOLUTION_BYTES, ScoringError, image_identity

__all__ = [
    "MAX_SOLUTION_BYTES",
    "RUNNER",
    "ScoringError",
    "evaluate_solution",
    "image_identity",
    "interpret",
    "runner_digest",
]

RUNNER = Path(__file__).with_name("runner.py")
SCHEMA = "humanevalplus.native.v1"


def runner_digest():
    return hashlib.sha256(official.runner_bundle(RUNNER)).hexdigest()


def interpret(report, row):
    return official.interpret(report, row, schema=SCHEMA)


def evaluate_solution(row, solution, *, image, timeout, runner_bytes=None):
    return official.evaluate_solution(
        row,
        solution,
        image=image,
        timeout=timeout,
        schema=SCHEMA,
        runner_bytes=official.runner_bundle(RUNNER) if runner_bytes is None else runner_bytes,
    )
