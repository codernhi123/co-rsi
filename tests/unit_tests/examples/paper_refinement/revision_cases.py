# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for paper revision."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import DiagnoseContext, OptimizeContext
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, SurfaceSpec, SurfaceView
from corsi.orchestration.operator.diagnose.artifact import ArtifactDiagnoser
from corsi.orchestration.operator.optimize.artifact import ArtifactPatch
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import CandidateDirectory
from tests.support.paths import PROJECT
from tests.unit_tests.examples.paper_refinement.seed_files import case_files

SCENARIO = PROJECT / "examples/paper_refinement"


def diagnose_operator(parameters=None, **config):
    return ArtifactDiagnoser(
        function=dict(module="examples.paper_refinement.src.task", name="diagnosis_input"),
        parameters=parameters,
        **{"output_retries": 1, **config},
    )


def patch_config(**parameters):
    return dict(
        function=dict(
            module="examples.paper_refinement.src.task",
            name="patch_input",
            normalize_parameters="normalize_patch",
        ),
        parameters=parameters,
    )


SURFACE = ScopeGuard(SurfaceSpec(("main.tex", "sections/*.tex"), ("evidence/**", "refs.bib"), ()))


CONCL = "sections/conclusion.tex"


class Model:
    """Fake managed model: records the user data and returns a fixed response."""

    def __init__(self, response):
        self.response, self.data, self.system = response, None, None

    async def invoke(self, *, messages):
        self.system, self.data = messages[0]["content"], json.loads(messages[1]["content"])
        content = self.response if isinstance(self.response, str) else json.dumps(self.response)
        return SimpleNamespace(content=content)


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "cand"
    for path, data in case_files().items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    return CandidateDirectory(root, "parent", SURFACE)


def located(
    *paths,
    summary="Fix the conclusion.\n\nAcceptance checks:\n- conclusion speedup matches abstract\n",
):
    located_finding = DiagnosticFinding(
        "conclusion says 1.3x at 32768 tokens",
        "inconsistent with abstract; edit one sentence",
        ("train:" + CONCL,),
        tuple(paths),
        ("soundness",),
        "",
    )
    return DiagnosisReport("parent", summary, (located_finding,) if paths else ())


def mutate(workspace, diagnosis, operations, **kw):
    model, artifacts = Model(dict(operations=operations)), {}
    ctx = OptimizeContext(call_id="a", model=model, record=artifacts.__setitem__, config={})
    ArtifactPatch("Improve the paper under frozen evidence", **patch_config(**kw)).optimize(workspace, diagnosis, ctx)
    return model, artifacts


def rollout():
    items = [
        dict(
            task_id="train:sections/introduction.tex",
            public_feedback=dict(
                section="sections/introduction.tex",
                judge_status="scored",
                general_score=5.0,
                l0_warnings=["citation_undefined zhang2024prune"],
                general={
                    "clarity": dict(score=4, weaknesses=["w"], justification="j"),
                    "soundness": dict(score=6, weaknesses=[], justification="j"),
                    "overall": dict(score=5, weaknesses=[], justification="j"),
                },
            ),
        ),
        dict(
            task_id="train:" + CONCL,
            public_feedback=dict(section=CONCL, judge_status="scored", general_score=6.0, l0_warnings=[], general={}),
        ),
    ]
    return dict(split="train", snapshot_id="parent", items=items)


def finding(**kw):
    return dict(
        dict(
            observation="1.3x at 32768 tokens vs 1.8x in the abstract",
            hypothesis="stale number; edit one sentence",
            task_ids=["train:" + CONCL],
            paths=[CONCL],
            components=["soundness"],
            insufficient_evidence="",
        ),
        **kw,
    )


def diagnose(response, **kw):
    model, artifacts = Model(response), {}
    ctx = DiagnoseContext(call_id="a", model=model, record=artifacts.__setitem__, config={})
    result = diagnose_operator(**kw).diagnose(SurfaceView("parent", case_files()), rollout(), ctx)
    return result, model


def summary(split="gate", complete=True, **metrics):
    base = dict(l1_composite=5.0, l1_general=5.0, l1_experiment=5.0, l1_dispersion_flag=0, l1_valid=1)
    return dict(split=split, complete=complete, metrics=dict(base, **metrics))
