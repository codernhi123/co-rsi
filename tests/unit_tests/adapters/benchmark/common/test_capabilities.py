import copy
import json

import pytest

from corsi.adapters.benchmark.configured.pairwise import ConfiguredPairwiseEvaluator
from corsi.adapters.benchmark.judge.checks import EvaluationPlan, Evidence, digest, evaluate, public_projection
from corsi.adapters.benchmark.judge.client import attempt_usage
from corsi.adapters.benchmark.judge.comparison import compare_evidence
from corsi.adapters.benchmark.judge.evidence import collect
from corsi.adapters.benchmark.judge.paper_profile import paper_row
from corsi.adapters.benchmark.judge.planning import confirm, draft, propose, unpack


class Model:
    model = "fixture"
    provider = "test"

    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.messages = []

    def decoding(self):
        return {}

    def complete(self, messages, timeout):
        self.messages.append(copy.deepcopy(messages))
        return json.dumps(next(self.outputs)), attempt_usage(10, 5, 0)


def ev(id, value, kind="text", **kw):
    return Evidence(id, value, "artifact:" + id, digest(value), kind=kind, **kw)


def spec(id="doc", format="text", selector=None):
    return dict(id=id, source="artifact", name=id, format=format, selector=selector or {}, public=True)


def check(method="agent", refs=None, **params):
    p = (
        dict(rubric="Verify the stated value", max_steps=5, max_chars=4000, require_full_read=True)
        if method == "agent"
        else {}
    )
    p.update(params)
    return dict(
        id="check",
        source="Verify value",
        method=method,
        evidence=refs or ["doc"],
        required=True,
        weight=1,
        feedback=True,
        params=p,
    )


def plan(item):
    return EvaluationPlan.create(dict(task_id="t", requirements="Verify value", checks=[item]))


def row():
    return dict(plan=plan(check("contains", text="42")).config, split="val", evidence=[spec()], references={})


def finish(status="pass", refs=None):
    return dict(
        action="finish",
        status=status,
        score=1 if status == "pass" else 0 if status == "fail" else None,
        reason="Observed evidence",
        evidence_refs=["doc"] if refs is None else refs,
    )


def test_draft_review_and_tamper():
    d = draft([row()])
    with pytest.raises(ValueError):
        unpack(d)
    bundle = confirm(d, reviewer="reviewed", expected_digest=d["digest"])
    assert unpack(bundle)[0] == [row()]
    bundle["rows"][0]["plan"]["checks"][0]["params"]["text"] = "wrong"
    with pytest.raises(ValueError):
        unpack(bundle)
    d["rows"][0]["split"] = "train"
    with pytest.raises(ValueError):
        confirm(d, reviewer="r", expected_digest=d["digest"])
    assert unpack([row()])[1]["source"] == "explicit_legacy_configuration"


def test_model_proposal_never_auto_activates():
    proposed = row()["plan"]
    proposed["checks"][0]["feedback"] = False
    m = Model([proposed])
    out = propose(m, task_id="t", requirements="Verify value", evidence=[spec()], references={}, split="val")
    assert out["status"] == "ok" and out["usage"]["requests"] == 1
    with pytest.raises(ValueError):
        unpack(out["draft"])


def test_long_search_scope_is_not_read_scope():
    text = "irrelevant\n" * 5000 + "Revenue 42\n" + "irrelevant\n" * 20
    e = collect(
        [spec(format="text_search", selector=dict(queries=["revenue"], context_lines=1, max_hits=1))],
        lambda _: text.encode(),
    )[0]
    assert e.content["chunks"][0]["start_line"] == 5000
    assert e.metadata["coverage"]["search_complete"] and not e.metadata["coverage"]["read_complete"]
    m = Model([{k: v for k, v in finish().items() if k != "action"}])
    report = evaluate(plan(check("llm", rubric="Verify", require_full_read=True)), [e], client=m)
    assert report["checks"][0]["status"] == "unknown"


def test_search_truncation_and_literal_absence():
    from corsi.adapters.benchmark.judge.retrieval import search

    r = search("事实\n事实\n事实", ["事实"], context_lines=0, max_hits=1)
    assert r["hits_truncated"] and r["unread_ranges"] == [[2, 3]]
    r = search("forty two", ["42"], context_lines=0, max_hits=1)
    assert r["search_complete"] and not r["read_complete"] and r["matched_lines"] == 0


def test_tools_read_compare_and_account_private_feedback():
    item = check(refs=["doc", "data"])
    p = plan(item)
    m = Model(
        [
            dict(action="read_text", evidence_id="doc", start=0, end=8),
            dict(action="read_json", evidence_id="data", path=[]),
            finish(refs=["doc", "data"]),
        ]
    )
    r = evaluate(p, [ev("doc", "value=42", public=True), ev("data", {"value": 42}, kind="structured")], client=m)
    assert r["checks"][0]["status"] == "pass" and r["usage"]["requests"] == 3
    assert len(r["checks"][0]["tool_trace"]) == 2
    assert public_projection(p, r, split="train")["checks"] == []
    assert public_projection(p, r, split="val") is None


@pytest.mark.parametrize(
    "tool_request",
    [
        dict(action="shell", command="cat secret"),
        dict(action="read_text", evidence_id="secret", start=0, end=1),
        dict(action="read_text", evidence_id="doc", start=-1, end=1),
        dict(action="read_json", evidence_id="doc", path=[]),
    ],
)
def test_tool_authority(tool_request):
    r = evaluate(plan(check()), [ev("doc", "42")], client=Model([tool_request]))
    assert r["checks"][0]["status"] == "error" and r["metrics"]["required_pass"] == 0


@pytest.mark.parametrize(
    "kwargs,outputs",
    [
        ({"max_steps": 1}, [dict(action="read_text", evidence_id="doc", start=0, end=2)]),
        ({"max_chars": 1}, [dict(action="read_text", evidence_id="doc", start=0, end=2)]),
        ({}, [dict(action="read_text", evidence_id="doc", start=0, end=1), finish()]),
    ],
)
def test_tool_budget_or_incomplete_read_unknown(kwargs, outputs):
    r = evaluate(plan(check(**kwargs)), [ev("doc", "42")], client=Model(outputs))
    assert r["checks"][0]["status"] == "unknown"


def test_tool_cannot_cite_unobserved():
    r = evaluate(plan(check()), [ev("doc", "42")], client=Model([finish()]))
    assert r["checks"][0]["status"] == "error"


def test_tool_numeric_source_trace_and_missing_path():
    item = check(refs=["a", "b"], require_full_read=False)
    m = Model(
        [
            dict(action="read_json", evidence_id="a", path=["missing"]),
            dict(action="subtract", left_id="a", left_path=["x"], right_id="b", right_path=["x"]),
            finish(refs=["a", "b"]),
        ]
    )
    r = evaluate(plan(item), [ev("a", {"x": 42}, "structured"), ev("b", {"x": 40}, "structured")], client=m)
    c = r["checks"][0]
    assert c["status"] == "pass"
    assert c["tool_trace"][0]["observation"]["status"] == "missing"
    assert c["tool_trace"][1]["observation"]["result"]["difference"] == 2
    assert not c["tool_coverage"]["a"]["read_complete"]


@pytest.mark.parametrize(
    "paper,status",
    [
        (r"Test \cite{a}", "pass"),
        (r"Test \cite{missing}", "fail"),
        ("No citations", "unknown"),
        ("% \\cite{missing}\n\\cite{a}", "pass"),
    ],
)
def test_paper_citation_scope(paper, status):
    p = plan(check("citations_resolve", refs=["doc", "bib"]))
    r = evaluate(p, [ev("doc", paper), ev("bib", "@article{a,title={Example}}")])
    assert r["checks"][0]["status"] == status


def test_paper_template_uses_explicit_standards():
    v = paper_row(
        task_id="p",
        requirements="Cite sources; Claims match experiments",
        clauses={"citations": "Cite sources", "claims": "Claims match experiments"},
        experiments={"accuracy": 0.8},
        bibliography="@article{a,title={A}}",
    )
    assert unpack([v])[0] == [v]
    with pytest.raises(ValueError):
        paper_row(
            task_id="p",
            requirements="Cite sources",
            clauses={"claims": "Invent new requirement"},
            experiments={},
            bibliography="",
        )


def test_multimodal_bidirectional_comparison():
    m = Model([dict(winner="B", reason="Supported data"), dict(winner="A", reason="Supported data")])
    parent = [ev("data", {"x": 40}, "structured"), ev("image", "data:image/png;base64,AA==", "image")]
    child = [ev("data", {"x": 42}, "structured"), ev("image", "data:image/png;base64,AB==", "image")]
    r = compare_evidence(m, requirements="Match data", rubric="Prefer accurate report", parent=parent, candidate=child)
    assert r["outcome"] == "candidate_win" and r["usage"]["requests"] == 2
    assert sum(x["type"] == "image_url" for x in m.messages[0][-1]["content"]) == 2
    assert r["evidence"]["parent"][0]["sha256"] == parent[0].sha256


def test_missing_multifile_evidence_never_wins():
    r = compare_evidence(
        None,
        requirements="Match",
        rubric="All files",
        parent=[ev("doc", "42")],
        candidate=[ev("doc", None, status="missing")],
    )
    assert r["outcome"] == "invalid" and r["usage"]["requests"] == 0


def test_selected_equality_and_position_conflict():
    a = [ev("doc", "42")]
    b = [ev("doc", "43")]
    r = compare_evidence(None, requirements="Match", rubric="All files", parent=a, candidate=a)
    assert r["outcome"] == "tie" and r["decision_basis"] == "exact_selected_evidence"
    m = Model([dict(winner="A", reason="first"), dict(winner="A", reason="first")])
    assert (
        compare_evidence(m, requirements="Match", rubric="All files", parent=a, candidate=b)["outcome"]
        == "position_conflict"
    )


def test_pairwise_selectors_validated():
    config = dict(
        sources=[dict(id="slide", path="slides.pptx", format="pptx_page", selector={"slide": 1})],
        requirements="Match",
        rubric="Readable",
    )
    assert ConfiguredPairwiseEvaluator.normalize_config(config, base_dir=".")["paths"] is None
    config["sources"][0]["path"] = "../secret"
    with pytest.raises(ValueError):
        ConfiguredPairwiseEvaluator.normalize_config(config, base_dir=".")


def test_tool_image_observed_before_visual_verdict():
    m = Model([dict(action="view_image", evidence_id="doc"), finish()])
    r = evaluate(plan(check()), [ev("doc", "data:image/png;base64,AA==", "image")], client=m)
    assert r["checks"][0]["status"] == "pass" and r["checks"][0]["tool_coverage"]["doc"]["read_complete"]
    assert any(p["type"] == "image_url" for p in m.messages[-1][-1]["content"])


def test_full_read_cannot_hide_upstream_unread_region():
    m = Model([dict(action="read_text", evidence_id="doc", start=0, end=2), finish()])
    e = ev("doc", "42", metadata={"coverage": {"read_complete": False, "unread_ranges": [[2, 100]]}})
    r = evaluate(plan(check()), [e], client=m)
    assert r["checks"][0]["status"] == "unknown"
