"""Independent code review using the common judge, without private test access."""

import hashlib

from corsi.adapters.benchmark.judge.checks import EvaluationPlan, Evidence, evaluate

RUBRIC = (
    "Judge functional correctness under the explicit function contract. Check "
    "boundary cases and docstring examples. Pass=1 only if the code satisfies "
    "the contract; fail=0 when you can identify a concrete valid-input "
    "counterexample. Give that counterexample in the reason. Unknown with null "
    "score if evidence is insufficient. Do not add style or performance "
    "requirements. No tests have been executed for this judgment; do not claim "
    "they passed."
)


def plan(candidate_id, prompt):
    return EvaluationPlan.create(
        dict(
            task_id=candidate_id,
            requirements=prompt,
            checks=[
                dict(
                    id="functional_correctness",
                    source=prompt,
                    method="llm",
                    evidence=["source"],
                    required=True,
                    weight=1,
                    feedback=False,
                    params=dict(rubric=RUBRIC),
                )
            ],
        )
    )


def judge_solution(candidate_id, prompt, solution, *, client, timeout=180):
    evidence = Evidence("source", solution, "candidate.py", hashlib.sha256(solution.encode()).hexdigest(), True)
    return evaluate(
        plan(candidate_id, prompt), [evidence], client=client, timeout=timeout, context=dict(candidate_id=candidate_id)
    )
