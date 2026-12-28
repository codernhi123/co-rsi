# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""L2 pairwise judging, blinding (PAPER-V05/V06/V07/V09/V20)."""

import json

import pytest

from corsi.adapters.benchmark.paper.judge.blind import blind
from corsi.adapters.benchmark.paper.judge.cache import JudgeCache
from corsi.adapters.benchmark.paper.judge.client import JudgeOutputError, empty_usage
from corsi.adapters.benchmark.paper.judge.pairwise import (
    RUBRIC_V1,
    FakePairwiseJudge,
    assign,
    build_messages,
    compare,
    conditions_id,
    normalize,
    pairwise_conditions,
    parse_judgment,
    summarize,
    validate_pairwise_report,
)

ICLR_ACCEPTED = """# A GREAT TITLE
## CONTINUED

**Jane Doe[∗]** **John Roe**
Some University
{jane, john}@uni.edu

ABSTRACT

We propose a method. Accuracy is 95% on X.

1 INTRODUCTION

Body text stays.

ACKNOWLEDGMENTS

We thank the Foo Foundation for funding.

REFERENCES

A. Author. A paper. 2020.
"""

ICLR_REJECTED = """# A GREAT TITLE

**Anonymous authors**
Paper under double-blind review

ABSTRACT

We propose a method. Accuracy is 95% on X.
"""


# ---------------------------------------------------------------- blinding

pytestmark = pytest.mark.unit


def test_iclr_accepted_and_rejected_heads_look_alike():
    t = blind(ICLR_ACCEPTED, redact=(), iclr=True)
    for leak in ("Jane", "Some University", "uni.edu", "ACKNOWLEDGMENTS", "Foo Foundation"):
        assert leak not in t
    for keep in ("# A GREAT TITLE", "## CONTINUED", "ABSTRACT", "95% on X", "Body text stays.", "REFERENCES"):
        assert keep in t
    a = t.split("1 INTRODUCTION")[0].replace("## CONTINUED\n", "")
    assert a.strip() == blind(ICLR_REJECTED, redact=(), iclr=True).strip()


def test_title_case_heading_urls_and_v20_redaction():
    t = blind(
        "Body. Code: [repo](https://github.com/janedoe/proj) and github.com/janedoe/x.\n\n"
        "Acknowledgments\nWe thank Bob.\nReferences\nA. Author. 2020.\n",
        redact=(),
        iclr=True,
    )
    assert "Bob" not in t and "janedoe" not in t
    assert "References\nA. Author. 2020." in t
    with pytest.raises(TypeError):
        blind("text")  # The keyword is mandatory (B2).
    redacted = blind("from snap_42 at /runs/x/snap_42 by CO-RSI and corsi", redact=("snap_42", "/runs/x"))
    assert redacted == "from [redacted] at [redacted]/[redacted] by [redacted] and [redacted]\n"
    latex = blind("Acc 95\\% here % TODO v3 note\n<<<<<<< HEAD\nx\n=======\n", fmt="latex", redact=())
    assert "95\\%" in latex and "TODO" not in latex and "<<<<<<<" not in latex


# ---------------------------------------------------------------- parsing


def _good(w="A"):
    return {"dimensions": {d: w for d in RUBRIC_V1}, "winner": w, "rationale": "r"}


def test_parse_ok_fenced_and_strict():
    m = build_messages("doc a", "doc b")
    assert "untrusted" in m[0]["content"] and "<document_A>\ndoc a\n</document_A>" in m[1]["content"]
    assert parse_judgment(json.dumps(_good()))[0] == "A"
    assert parse_judgment("```json\n" + json.dumps(_good("B")) + "\n```")[0] == "B"
    g = _good()
    del g["dimensions"]["clarity"]
    with pytest.raises(JudgeOutputError):
        parse_judgment(json.dumps(g))


@pytest.mark.parametrize(
    "bad",
    [
        "A is better",
        "Winner: " + json.dumps(_good()),
        json.dumps({"winner": "A"}),
        json.dumps({**_good(), "winner": "C"}),
    ],
)
def test_parse_rejects_invalid_output(bad):
    with pytest.raises(JudgeOutputError):
        parse_judgment(bad)


# ---------------------------------------------------------------- normalization

FWD = {"A": "X", "B": "Y"}
REV = {"A": "Y", "B": "X"}
CAND_X = {"X": "candidate", "Y": "parent"}
CAND_Y = {"X": "parent", "Y": "candidate"}


def _usage():
    return {
        **empty_usage(),
        "input_tokens": 10,
        "output_tokens": 5,
        "requests": 1,
        "cache_unknown": 1,
    }


def _call(role, order, status="ok", raw="A"):
    ok = status == "ok"
    return {
        "role": role,
        "order": order,
        "status": status,
        "raw_winner": raw if ok else None,
        "raw_dimensions": {d: raw for d in RUBRIC_V1} if ok else {},
        "winner": None,
        "dimensions": {},
        "rationale": "",
        "attempts": 1,
        "latency_s": 1.0,
        "model": "m",
        "usage": _usage(),
        "error": None,
    }


def _report(fwd, rev, assignment, lengths=None):
    r = {
        "schema_version": "pairwise.v1",
        "report_id": "r",
        "run_id": "run",
        "split": "gate",
        "task_id": "t",
        "conditions_id": conditions_id({"model": "m"}),
        "parent_snapshot_id": "p",
        "candidate_snapshot_id": "c",
        "assignment": assignment,
        "lengths": lengths or {"parent": 10, "candidate": 20},
        "calls": [fwd, rev],
        "wall_time_s": 2.0,
    }
    r.update(normalize(fwd, rev, assignment))
    return r


def _outcome(raw_f, raw_r, assignment=None, sf="ok", sr="ok"):
    if assignment is None:
        assignment = CAND_X
    r = _report(
        _call("judge.pairwise_forward", FWD, sf, raw_f),
        _call("judge.pairwise_reverse", REV, sr, raw_r),
        assignment,
    )
    validate_pairwise_report(r)
    return r["outcome"]


@pytest.mark.parametrize(
    "raw_f,raw_r,assignment,expected",
    [
        ("A", "B", CAND_X, "candidate_win"),
        ("A", "A", CAND_X, "position_conflict"),
    ],
)
def test_normalize_outcomes(raw_f, raw_r, assignment, expected):
    assert _outcome(raw_f, raw_r, assignment) == expected


def test_invalid_timeout_and_dimension_outcomes():
    assert _outcome("A", "B", sr="invalid") == "invalid"
    assert _outcome("A", "B", sf="timeout") == "invalid"
    f = _call("judge.pairwise_forward", FWD, raw="A")
    f["raw_dimensions"]["clarity"] = "B"
    r = _report(f, _call("judge.pairwise_reverse", REV, raw="B"), CAND_X)
    validate_pairwise_report(r)
    assert r["dimension_outcomes"]["clarity"] == "position_conflict"
    assert r["dimension_outcomes"]["coherence"] == "candidate_win"


@pytest.mark.parametrize(
    "tamper",
    [
        lambda r: r["calls"][0]["usage"].update(input_tokens=-1),
    ],
)
def test_validator_rejects_tampering(tamper):
    r = _report(
        _call("judge.pairwise_forward", FWD, raw="A"),
        _call("judge.pairwise_reverse", REV, raw="A"),
        CAND_X,
    )
    tamper(r)
    with pytest.raises(ValueError):
        validate_pairwise_report(r)


def test_b3_summarize_reports_length_baseline():
    assert conditions_id({"a": 1, "b": 2}) == conditions_id({"b": 2, "a": 1})
    pairs = (("A", "B"), ("A", "A"), ("tie", "tie"), ("B", "A"))
    rs = [
        _report(
            _call("judge.pairwise_forward", FWD, raw=a),
            _call("judge.pairwise_reverse", REV, raw=b),
            CAND_X,
            lengths={"parent": 10, "candidate": 20 if i % 2 == 0 else 5},
        )
        for i, (a, b) in enumerate(pairs)
    ]
    s = summarize(rs, expected=["candidate_win", "candidate_win", None, "parent_win"])
    assert s["counts"]["position_conflict"] == 1
    assert s["rates"]["candidate_win"] == pytest.approx(0.25)
    assert s["length_baseline"]["counts"] == {"candidate_win": 2, "parent_win": 2, "tie": 0}
    assert s["labelled"] == 3
    assert s["agreement"] == pytest.approx(2 / 3)
    assert s["length_baseline"]["agreement"] == pytest.approx(2 / 3)
    u = _run(FakePairwiseJudge("longer", usage="unknown"), "a", "bb")["calls"][0]["usage"]
    assert (u["requests"], u["n_unknown"], u["input_tokens"]) == (1, 1, 0)


# ---------------------------------------------------------------- compare


def _run(client, parent, cand, seed=0, cache=None, **kw):
    return compare(
        client,
        run_id="run",
        split="calibration",
        task_id="t",
        parent_doc=parent,
        candidate_doc=cand,
        parent_snapshot_id="p",
        candidate_snapshot_id="c",
        conditions=pairwise_conditions(client),
        cache=cache or JudgeCache(None),
        seed=seed,
        backoff_s=0,
        **kw,
    )


def test_v05_clear_improvement_and_same_document():
    seen = set()
    for seed in (0, 3):  # test-lint: allow-loop (accumulates assignments across seeds to assert both orders appear)
        seen.add(assign("t|p|c", seed)["X"])
        assert _run(FakePairwiseJudge("longer"), "short", "much longer text", seed)["outcome"] == "candidate_win"
    assert seen == {"parent", "candidate"}
    assert _run(FakePairwiseJudge("longer"), "same", "same")["outcome"] == "tie"
    r = _run(FakePairwiseJudge("first"), "same", "same")
    assert r["outcome"] == "tie" and r["calls"] == []
    assert r["decision_basis"] == "exact_text"


@pytest.mark.parametrize("policy", ["timeout"])
def test_v07_invalid_and_timeout_bounded(policy):
    j = FakePairwiseJudge(policy)
    r = _run(j, "a", "b")
    assert r["outcome"] == "invalid"
    assert [c["status"] for c in r["calls"]] == [policy, policy]
    assert [c["attempts"] for c in r["calls"]] == [3, 3]
    assert j.calls == 6


def test_v09_resume_reuses_cache_and_does_not_rebill(tmp_path):
    j = FakePairwiseJudge("longer")
    r1 = _run(j, "short", "longer one", cache=JudgeCache(tmp_path))
    r2 = _run(j, "short", "longer one", cache=JudgeCache(tmp_path))
    assert [c["cache_hit"] for c in r1["calls"]] == [False, False]
    assert [c["cache_hit"] for c in r2["calls"]] == [True, True]
    assert j.calls == 2 and r1["outcome"] == r2["outcome"]


def test_failed_calls_not_cached_and_key_tracks_content(tmp_path):
    judge = FakePairwiseJudge("invalid")
    cache = JudgeCache(tmp_path)
    failed = _run(judge, "a", "bb", cache=cache, max_attempts=1)
    assert failed["outcome"] == "invalid"

    judge.policy = "longer"
    recovered = _run(judge, "a", "bb", cache=cache)
    assert recovered["conditions_id"] == failed["conditions_id"]
    assert [c["cache_hit"] for c in recovered["calls"]] == [False, False]
    assert recovered["outcome"] == "candidate_win"
    assert judge.calls == 4
    changed = _run(FakePairwiseJudge("longer"), "a", "bbb", cache=cache)
    assert [c["cache_hit"] for c in changed["calls"]] == [False, False]


def test_cache_key_changes_with_content(tmp_path):
    _run(FakePairwiseJudge("longer"), "a", "bb", cache=JudgeCache(tmp_path))
    r = _run(FakePairwiseJudge("longer"), "a", "bbb", cache=JudgeCache(tmp_path))
    assert [c["cache_hit"] for c in r["calls"]] == [False, False]


def test_unknown_usage_counted_not_zeroed():
    r = _run(FakePairwiseJudge("longer", usage="unknown"), "a", "bb")
    u = r["calls"][0]["usage"]
    assert (u["requests"], u["n_unknown"], u["input_tokens"]) == (1, 1, 0)


def test_exact_text_rule_can_be_disabled_for_model_probe():
    client = FakePairwiseJudge("first")
    result = compare(
        client,
        run_id="probe",
        split="calibration",
        task_id="same",
        parent_doc="same",
        candidate_doc="same",
        parent_snapshot_id="p",
        candidate_snapshot_id="c",
        conditions=pairwise_conditions(client, extra={"exact_text_rule": False}),
        cache=JudgeCache(None),
    )
    assert result["outcome"] == "position_conflict"
    assert client.calls == 2


def test_invalid_identity_rejected_before_model_call():
    client = FakePairwiseJudge("first")
    with pytest.raises(ValueError, match="must differ"):
        compare(
            client,
            run_id="probe",
            split="calibration",
            task_id="same",
            parent_doc="a",
            candidate_doc="b",
            parent_snapshot_id="p",
            candidate_snapshot_id="p",
            conditions=pairwise_conditions(client),
            cache=JudgeCache(None),
        )
    assert client.calls == 0


def test_exact_text_report_requires_matching_evidence_and_no_calls():
    client = FakePairwiseJudge("first")
    r = _run(client, "same", "same")
    assert client.calls == 0
    validate_pairwise_report(r)
    r["document_digests"]["candidate"] = "0" * 64
    with pytest.raises(ValueError, match="exact-text"):
        validate_pairwise_report(r)


def test_dimension_errors_do_not_echo_unknown_model_content():
    value = _good()
    del value["dimensions"]["clarity"]
    value["dimensions"]["private content"] = "private value"
    with pytest.raises(JudgeOutputError) as exc:
        parse_judgment(json.dumps(value))
    assert "missing=['clarity']" in str(exc.value)
    assert "extra_count=1" in str(exc.value)
    assert "private" not in str(exc.value)
