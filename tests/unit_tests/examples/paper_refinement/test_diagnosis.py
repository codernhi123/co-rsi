# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Paper task behavior with the managed artifact operators."""

import pytest

from corsi.contracts.models import SurfaceView
from corsi.contracts.validation import InvalidOperatorOutput
from examples.paper_refinement.src.task import DIMENSIONS, acceptance_checks, normalize_diagnosis
from tests.unit_tests.examples.paper_refinement.revision_cases import (
    CONCL,
    diagnose,
    diagnose_operator,
    finding,
    rollout,
)

pytestmark = pytest.mark.unit


def test_diagnoser_input_components_and_acceptance_checks():
    result, model = diagnose(dict(summary="Make the conclusion consistent.", findings=[finding()]))
    assert result.findings[0].paths == (CONCL,) and result.findings[0].components == ("soundness",)
    assert result.summary.rstrip().splitlines()[-1].startswith("- ")
    assert "Acceptance checks:" in result.summary
    assert acceptance_checks(result.summary)  # mutator can read them back
    data = model.data
    assert set(data["components"]) == set(DIMENSIONS)
    assert data["components"]["clarity"][0] == "main.tex" and CONCL in data["components"]["clarity"]
    fb = data["section_feedback"][0]
    assert fb["section"] == "sections/introduction.tex" and list(fb["weakest_dimensions"]) == [
        "clarity",
        "overall",
    ]
    assert "Allowed citations" in data["evidence_whitelist"]


def test_diagnoser_keeps_model_checks_and_rejects_unknown_refs():
    summary = "Fix it.\n\nAcceptance checks:\n- the speedup matches\n"
    result, _ = diagnose(dict(summary=summary, findings=[finding()]))
    assert result.summary == summary


@pytest.mark.parametrize(
    "bad",
    [
        dict(paths=["private/defects.json"]),
        dict(components=["style"]),
        dict(task_ids=["gate:paper"]),
    ],
)
def test_diagnoser_rejects_unknown_refs(bad):
    with pytest.raises(InvalidOperatorOutput):
        diagnose(dict(summary="s", findings=[finding(**bad)]))


def test_diagnoser_config(tmp_path):
    cfg = normalize_diagnosis({}, base_dir=tmp_path)
    assert cfg["components"] is None and cfg["main"] == "main.tex"
    result, model = diagnose(
        dict(summary="s", findings=[finding(components=["clarity"])]),
        parameters=dict(components={"clarity": [CONCL]}),
    )
    assert result.findings[0].components == ("clarity",)
    assert model.data["components"] == {"clarity": [CONCL]}
    with pytest.raises(ValueError, match="main.tex"):
        diagnose_operator().diagnose(SurfaceView("parent", {"x.tex": b""}), rollout(), None)
