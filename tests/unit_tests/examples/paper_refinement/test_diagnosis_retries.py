# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The Paper binding resamples malformed structured output with distinct archived keys."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.models import OperatorContext, SurfaceView
from corsi.contracts.validation import InvalidOperatorOutput
from tests.unit_tests.examples.paper_refinement.revision_cases import (
    CONCL,
    case_files,
    diagnose_operator,
    finding,
    rollout,
)

GOOD = json.dumps(dict(summary="Fix it.\n\nAcceptance checks:\n- speedup matches\n", findings=[finding()]))
BROKEN = '{"summary": "s"}, "findings": []}'  # premature close: json "Extra data"


pytestmark = pytest.mark.unit


class Sequence:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), 0

    async def invoke(self, *, messages):
        self.calls += 1
        return SimpleNamespace(content=self.responses.pop(0))


def run(model, **kw):
    artifacts = {}
    ctx = OperatorContext(call_id="a", llm=model, record=artifacts.__setitem__, config={})
    return diagnose_operator(**kw).diagnose(SurfaceView("parent", case_files()), rollout(), ctx), artifacts


def test_malformed_output_is_resampled_once():
    model = Sequence(BROKEN, GOOD)
    result, artifacts = run(model)
    assert model.calls == 2 and result.findings[0].paths == (CONCL,)
    assert "diagnosis-error" in artifacts and "retry-1-diagnosis-response" in artifacts


class Recording(Sequence):
    async def invoke(self, *, messages):
        self.data = json.loads(messages[1]["content"])
        return await super().invoke(messages=messages)


def test_binary_and_style_files_are_listed_not_decoded():
    files = dict(case_files())
    files.update(
        {
            "figures/a.png": b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 40,
            "iclr.sty": b"\\ProvidesPackage{iclr}\n" * 50,
            "iclr.bst": b"ENTRY\n" * 50,
            "blob.dat": b"\xff\xfe\x00bad",
        }
    )
    model = Recording(GOOD)
    ctx = OperatorContext(call_id="a", llm=model, record={}.__setitem__, config={})
    result = diagnose_operator().diagnose(SurfaceView("parent", files), rollout(), ctx)
    assert result.findings[0].paths == (CONCL,)
    assert set(model.data["files"]) == set(case_files())
    assert [f["path"] for f in model.data["omitted_files"]] == [
        "blob.dat",
        "figures/a.png",
        "iclr.bst",
        "iclr.sty",
    ]
    assert model.data["omitted_files"][1]["bytes"] == len(files["figures/a.png"])


def test_retries_exhausted_or_disabled():
    with pytest.raises(InvalidOperatorOutput, match="Extra data"):
        run(Sequence(BROKEN, BROKEN))
    model = Sequence(BROKEN, GOOD)
    with pytest.raises(InvalidOperatorOutput):
        run(model, output_retries=0)
    assert model.calls == 1
    with pytest.raises(ValueError):
        diagnose_operator(output_retries=-1)
