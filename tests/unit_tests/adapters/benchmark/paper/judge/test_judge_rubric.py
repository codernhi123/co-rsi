# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""L1 dual-rubric scoring: upstream parity, parsing, aggregation, cache, report validation."""

import copy
import hashlib
import json
import os
from pathlib import Path

import pytest

from corsi.adapters.benchmark.paper.judge import rubric
from corsi.adapters.benchmark.paper.judge.cache import JudgeCache
from corsi.adapters.benchmark.paper.judge.client import JudgeOutputError
from corsi.adapters.benchmark.paper.judge.rubric import (
    DEFAULT_SETTINGS,
    FakeRubricJudge,
    aggregate_dimension,
    parse_review,
    rubric_conditions,
    validate_rubric_report,
)

pytestmark = pytest.mark.unit


def _dim_reviews(name, scores):
    return [
        {
            name: {
                "score": s,
                "justification": f"j{s}",
                "strengths": [],
                "weaknesses": [],
                "cited_sections": [f"sec{s}"],
            }
        }
        for s in scores
    ]


def _run(client, doc="x" * 500, cache=None, families=("general", "experiment")):
    return rubric.score(
        client,
        run_id="run",
        split="gate",
        task_id="t",
        snapshot_id="s1",
        doc=doc,
        conditions=rubric_conditions(client),
        cache=cache or JudgeCache(None),
        families=families,
        backoff_s=0,
    )


# ---------------------------------------------------------------- upstream parity


def test_prompts_and_defaults_match_upstream():
    d = os.path.join(os.path.dirname(rubric.__file__), "prompts")
    expected_prefixes = {
        "paper_scoring_rubric.md": "487d6a63",
        "paper_scoring_experiment_rigor.md": "4ba81dd6",
    }
    actual_prefixes = {
        name: hashlib.sha256((Path(d) / name).read_bytes()).hexdigest()[:8]
        for name in expected_prefixes
    }
    assert actual_prefixes == expected_prefixes
    s = DEFAULT_SETTINGS
    assert (s["rubric_samples"], s["temperature"], s["max_validation_retries"]) == (5, 0.1, 3)
    assert (s["dispersion_range"], s["dispersion_mad"]) == (3, 1.0)
    rubric._check_weights(s)
    assert '"question_alignment"' in rubric.system_prompt("experiment")
    assert '"question_alignment"' not in rubric.system_prompt("general")
    assert "untrusted evidence" in rubric.system_prompt("general")


def test_mean_range_mad_and_flag_thresholds():
    a = aggregate_dimension(_dim_reviews("clarity", [5, 5, 6, 7, 9]), "clarity")
    assert a["mean"] == pytest.approx(6.4)
    assert a["score_range"] == 4
    assert a["mad"] == pytest.approx(1.4)  # median(|x-6.4|) = median(1.4,1.4,.4,.6,2.6)
    assert a["flagged_dispersion"]
    assert a["representative_justification"] == "j6"
    assert not aggregate_dimension(_dim_reviews("clarity", [6, 6, 6, 7, 7]), "clarity")["flagged_dispersion"]
    mad_only = aggregate_dimension(_dim_reviews("clarity", [4, 6, 4, 6, 5]), "clarity")
    assert mad_only["score_range"] == 2 and mad_only["mad"] == pytest.approx(1.0) and mad_only["flagged_dispersion"]
    range_only = aggregate_dimension(_dim_reviews("clarity", [6, 6, 6, 6, 9]), "clarity")
    assert range_only["mad"] < 1.0 and range_only["flagged_dispersion"]


# ---------------------------------------------------------------- parsing


def _good(**over):
    item = {"score": 7, "justification": "ok", **over}
    return {d: dict(item) for d in rubric.GENERAL_DIMENSIONS}


def test_parse_valid_and_fenced():
    r = parse_review("```json\n" + json.dumps(_good(score=7.0)) + "\n```", "general")
    assert r["soundness"]["score"] == 7 and r["soundness"]["strengths"] == []


@pytest.mark.parametrize("bad", [_good(score=11)])
def test_parse_strict(bad):
    with pytest.raises(JudgeOutputError):
        parse_review(json.dumps(bad), "general")


@pytest.mark.parametrize("kind", ["missing_dimension", "free_text"])
def test_parse_missing_dimension_and_free_text(kind):
    if kind == "missing_dimension":
        missing = _good()
        del missing["overall"]
        text = json.dumps(missing)
    else:
        text = "the paper deserves a 7"
    with pytest.raises(JudgeOutputError):
        parse_review(text, "general")


# ---------------------------------------------------------------- score


def test_constant_composite_and_general_only_variant():
    r = _run(FakeRubricJudge("constant"))
    assert r["status"] == "scored" and len(r["calls"]) == 10
    assert r["general"]["score"] == pytest.approx(6.0)
    assert r["experiment"]["score"] == pytest.approx(6.0)
    assert r["composite_score"] == pytest.approx(6.0)
    assert r["dispersion_flags"] == []
    assert [c["cache_hit"] for c in r["calls"]] == [False] * 10
    light = _run(FakeRubricJudge("constant"), families=("general",))
    assert len(light["calls"]) == 5 and light["experiment"] is None and light["composite_score"] is None
    assert light["general"]["score"] == pytest.approx(6.0)
    assert (
        _run(FakeRubricJudge("length"), doc="x" * 9000)["composite_score"]
        > _run(FakeRubricJudge("length"), doc="x" * 1500)["composite_score"]
    )


def test_noisy_flags_dispersion_and_repair_recovers():
    noisy = _run(FakeRubricJudge("noisy", seed=1))
    assert noisy["status"] == "scored" and noisy["dispersion_flags"]
    assert all(f.startswith(("general_dispersion:", "experiment_dispersion:")) for f in noisy["dispersion_flags"])
    j = FakeRubricJudge("repair")
    repaired = _run(j)
    assert repaired["status"] == "scored"
    assert all(c["attempts"] == 2 for c in repaired["calls"])
    assert j.calls == 20


@pytest.mark.parametrize("policy", ["invalid"])
def test_invalid_and_timeout_bounded(policy):
    j = FakeRubricJudge(policy)
    r = _run(j)
    assert r["status"] == "invalid" and r["composite_score"] is None
    assert all(c["status"] == policy and c["attempts"] == 4 for c in r["calls"])
    assert j.calls == 40


def test_resume_reuses_cache_and_skips_failed_samples(tmp_path):
    r1 = _run(FakeRubricJudge("constant"), cache=JudgeCache(tmp_path))
    j = FakeRubricJudge("constant")
    r2 = _run(j, cache=JudgeCache(tmp_path))
    assert j.calls == 0
    assert [c["cache_hit"] for c in r2["calls"]] == [True] * 10
    assert r1["composite_score"] == r2["composite_score"]
    r3 = _run(j, doc="y" * 500, cache=JudgeCache(tmp_path))
    assert [c["cache_hit"] for c in r3["calls"]] == [False] * 10

    bad_dir = tmp_path / "failed"
    _run(FakeRubricJudge("invalid"), cache=JudgeCache(bad_dir))
    bad = FakeRubricJudge("invalid")
    _run(bad, cache=JudgeCache(bad_dir))
    assert bad.calls == 40


@pytest.mark.parametrize("tamper", [lambda x: x["calls"][0]["usage"].update(input_tokens=-1)])
def test_validator_catches_tampering(tamper):
    r = copy.deepcopy(_run(FakeRubricJudge("noisy", seed=2)))
    assert r["dispersion_flags"]
    tamper(r)
    with pytest.raises(ValueError):
        validate_rubric_report(r)
