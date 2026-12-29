import copy
import hashlib
import json

import pytest

from corsi.adapters.benchmark.hybrid.benchmark import HybridBenchmark
from corsi.adapters.benchmark.judge.checks import evaluate
from corsi.adapters.benchmark.judge.evidence import collect
from corsi.adapters.benchmark.judge.planning import confirm, draft, revise, task_template, unpack
from corsi.adapters.benchmark.judge.policy import admit
from corsi.adapters.benchmark.judge.statistical import compare
from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.evaluation.evaluator import _billing_receipt
from corsi.substrate.preparation import PreparationContext, ScoringContext
from tests.support.office_artifacts import docx, xlsx
from tests.unit_tests.adapters.benchmark.common.test_capabilities import Model, check, finish, plan, row, spec


def test_standard_review_requires_explicit_gap_resolution():
    r = row()
    r["plan"]["requirements"] = "Verify value; Produce a high quality summary."
    d = draft([r])
    assert d["coverage_review"][0]["items"][1]["coverage"] == "unmapped"
    with pytest.raises(ValueError):
        confirm(d, reviewer="reviewer", expected_digest=d["digest"])
    resolutions = {i["id"]: "Reviewed" for i in []}
    resolutions = {
        r["plan"]["task_id"]
        + ":"
        + i["id"]: "Second requirement is out of this numeric check scope; separately inspected."
        for i in d["coverage_review"][0]["items"]
        if i["coverage"] != "full_literal" or i["ambiguities"]
    }
    c = confirm(d, reviewer="reviewer", expected_digest=d["digest"], resolutions=resolutions)
    assert unpack(c)[1]["resolutions"] == resolutions
    replacement = copy.deepcopy(r)
    replacement["plan"]["checks"][0]["params"]["text"] = "43"
    revised = revise(c, [replacement])
    assert revised["digest"] != c["digest"] and revised["provenance"].startswith("revision:")
    with pytest.raises(ValueError):
        unpack(revised)


def test_numeric_template_is_reviewable_not_automatic():
    d = task_template(
        kind="numeric_consistency",
        task_id="t",
        requirements="Values must agree.",
        clause="Values must agree.",
        evidence=[spec("a", "json", {"path": []}), spec("b", "json", {"path": []})],
        references={},
    )
    assert d["rows"][0]["plan"]["checks"][0]["params"]["absolute_tolerance"] == 0
    with pytest.raises(ValueError):
        unpack(d)


def receipt(model, amount, complete=True):
    return dict(
        provider="test", model=model, usage=dict(input_tokens=amount, output_tokens=2), complete=complete, call_count=1
    )


def test_component_meter_receipts_preserve_identity_and_unknown():
    n, ok = _billing_receipt(
        {
            "components": [
                dict(id="native", receipt=receipt("a", 10)),
                dict(id="checks", receipt=receipt("b", 20, False)),
            ]
        }
    )
    assert ok and n["usage"]["input_tokens"] == 30 and not n["complete"]
    assert [p["receipt"]["model"] for p in n["components"]] == ["a", "b"]


@pytest.mark.parametrize(
    "value",
    [
        {"components": []},
        {"components": [dict(id="x", receipt={}), dict(id="x", receipt={})]},
        {"components": [dict(id="x", receipt={"components": []})]},
    ],
)
def test_component_meter_receipts_reject_invalid_components(value):
    assert not _billing_receipt(value)[1]


def make_hybrid(tmp_path, monkeypatch, *, gateway=False):
    r = row()
    r["split"] = "val"
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps([r]))
    native = dict(
        module="corsi.adapters.benchmark.configured.benchmark", name="ConfiguredBenchmark", config={"manifest": str(path)}
    )
    if gateway:
        native.update(module="tests.support.gateway_native", name="GatewayNative")
    config = HybridBenchmark.resolve_config(
        dict(native=native, checks={"manifest": str(path)}, native_requirements={"required_pass": 1}), base_dir=tmp_path
    )
    p = HybridBenchmark.prepare(config, PreparationContext(tmp_path, "test", "prepare", None))
    ctx = ScoringContext(p, config, directory=tmp_path, run_id="test", root_id="root")
    b = HybridBenchmark.create(p, ctx)
    t = Task(**p["tasks"][0])
    monkeypatch.setenv("CORSI_EXECUTION_ID", "hybrid-test")
    path = tmp_path / "target-outputs" / "doc"
    path.parent.mkdir()
    path.write_text("42")
    ref = dict(path=str(path.relative_to(tmp_path)), sha256=hashlib.sha256(b"42").hexdigest())
    result = dict(
        task_id=t.task_id,
        content_id=t.content_id,
        repetition=0,
        status="completed",
        answer="",
        snapshot_id="test",
        artifacts=[ref],
        result_artifacts={"doc": ref},
    )
    return b, t, result


def test_model_capable_native_and_checks_archive_separately(tmp_path, monkeypatch):
    b, t, r = make_hybrid(tmp_path, monkeypatch)
    out = b.grade(t, r, timeout=10)
    paths = [ref["path"] for ref in out["artifacts"]]
    assert any("/native/judge/" in p for p in paths) and any("/checks/judge/" in p for p in paths)
    assert _billing_receipt(out["token_usage"])[1]
    assert out["scores"]["native_pass"] == 1


def test_hybrid_preserves_earlier_billing_on_later_failure(tmp_path, monkeypatch):
    b, t, r = make_hybrid(tmp_path, monkeypatch)

    def first(*args, **kwargs):
        return dict(
            scores=dict(required_pass=1, quality_lower_bound=1, coverage=1, judgment_ready=1),
            artifacts=[],
            token_usage=receipt("native-model", 10),
        )

    def second(*args, **kwargs):
        raise AdapterError("private error", facts={"token_usage": receipt("check-model", 20, False)})

    b.instances["native"].grade = first
    b.instances["checks"].grade = second
    with pytest.raises(AdapterError) as err:
        b.grade(t, r, timeout=10)
    value, ok = _billing_receipt(err.value.facts["token_usage"])
    assert ok and value["usage"]["input_tokens"] == 30 and not value["complete"]
    assert err.value.facts["artifacts"] and err.value.fatal


def test_file_inspection_on_demand_and_permissions():
    source = spec("doc", "file", {"formats": ["docx_index"]})
    data = docx()
    e = collect([source], lambda _: data)[0]
    calls = []

    def resolver(eid, fmt, selector, remaining):
        calls.append((eid, fmt, selector))
        return collect([dict(source, format=fmt, selector=selector)], lambda _: data)[0]

    item = check(require_full_read=False)
    m = Model([dict(action="inspect_file", evidence_id="doc", format="docx_index", selector={}), finish()])
    r = evaluate(plan(item), [e], client=m, tool_resolver=resolver)
    assert r["checks"][0]["status"] == "pass" and len(calls) == 1
    assert r["checks"][0]["tool_trace"][0]["observation"]["result"]["content"]["paragraphs"][0]["xml_path"]
    assert not r["checks"][0]["tool_coverage"]["doc"]["read_complete"]
    bad = Model([dict(action="inspect_file", evidence_id="doc", format="xlsx_cell", selector={})])
    assert evaluate(plan(item), [e], client=bad, tool_resolver=resolver)["checks"][0]["status"] == "error"


def test_cross_format_positions_keep_source_identity():
    sources = [spec("doc", "docx_index"), spec("sheet", "xlsx_range", {"sheet": "Metrics", "start": "A1", "end": "B2"})]
    data = {"doc": docx(), "sheet": xlsx("SUM(A1:A2)", "200")}
    evidence = collect(sources, lambda s: data[s["id"]])
    assert all(e.status == "ready" for e in evidence)
    assert evidence[0].content["page_mapping"] is None
    assert {c["cell"] for c in evidence[1].content["cells"]} == {"A1", "A2", "B1", "B2"}
    assert evidence[1].metadata["source_location"]["source_sha256"] == hashlib.sha256(data["sheet"]).hexdigest()
    assert (
        next(c for c in evidence[1].content["cells"] if c["cell"] == "B1")["value_basis"] == "unverified_formula_cache"
    )


def reports(deltas, repetitions=2):
    def report(offset):
        items = [
            dict(task_id=str(i), repetition=r, status="graded", scores={"quality": (0.5 + v if offset else 0.5)})
            for i, v in enumerate(deltas)
            for r in range(repetitions)
        ]
        return dict(
            split="val",
            complete=True,
            conditions={"same": 1},
            metrics={"quality": sum(i["scores"]["quality"] for i in items) / len(items), "required_pass": 1},
            items=items,
        )

    return report(False), report(True)


CONFIG = dict(method="paired_bootstrap", confidence=0.95, min_tasks=5, repetitions=2, resamples=1000, seed=17)


def test_paired_gate_accepts_stable_improvement_not_noise():
    parent, child = reports([0.2] * 10)
    assert admit(child, parent, pairwise=None, ctx=None, primary_metric="quality", statistics=CONFIG).accepted
    parent, child = reports([0.3, -0.2] * 5)
    assert not admit(child, parent, pairwise=None, ctx=None, primary_metric="quality", statistics=CONFIG).accepted
    assert compare(parent, child, "quality", "maximize", CONFIG) == compare(
        parent, child, "quality", "maximize", CONFIG
    )


@pytest.mark.parametrize("fault", ["missing", "duplicate", "ungraded", "few", "different_reps"])
def test_statistics_never_drop_bad_measurements(fault):
    p, c = reports([0.2] * 6)
    if fault == "missing":
        c["items"].pop()
    elif fault == "duplicate":
        c["items"].append(c["items"][0])
    elif fault == "ungraded":
        c["items"][0]["status"] = "error"
    elif fault == "few":
        p, c = reports([0.2] * 2)
    else:
        c["items"][0]["repetition"] = 7
    assert compare(p, c, "quality", "maximize", CONFIG)["status"] == "insufficient"
    assert not admit(c, p, pairwise=None, ctx=None, primary_metric="quality", statistics=CONFIG).accepted


@pytest.mark.parametrize("with_roles", [False, True])
def test_evaluator_records_two_models_without_aggregate_double_count(with_roles):
    from corsi.substrate.metering.llm_meter import UsageMeter
    from tests.support.evaluation import run, setup

    evaluator, target, benchmark, _ = setup("train")
    ledger = []
    evaluator.usage_meter = UsageMeter("run", ledger.append)
    evaluator.declaration["grading_metering"] = {"mode": "external", "no_model": False}
    roles = {"reviewer": dict(model="native-model", call_count=1, complete=True, input_tokens=10, output_tokens=2)}

    def grade(*args, **kwargs):
        native = receipt("native-model", 10)
        if with_roles:
            native["role_usage"] = roles
        return dict(
            scores={"score": 1},
            artifacts=[],
            token_usage={
                "components": [
                    dict(id="native", receipt=native),
                    dict(id="checks", receipt=receipt("checks-model", 20)),
                ]
            },
        )

    benchmark.grade = grade
    report = run(evaluator, split="train", task_ids=("0",))
    bills = [r for r in ledger if r["context"]["purpose"] == "grading_usage"]
    assert len(bills) == 2 and {r["model"] for r in bills} == {"native-model", "checks-model"}
    assert sum(r["usage"]["input_tokens"] for r in bills) == 30
    if with_roles:
        assert next(r for r in bills if r["model"] == "native-model")["role_usage"] == roles
        assert "role_usage" not in next(r for r in bills if r["model"] == "checks-model")
    assert report["items"][0]["status"] == "graded"


def test_bad_component_billing_does_not_erase_other_known_usage():
    bad = receipt("b", 20)
    bad["usage"]["output_tokens"] = -1
    result, valid = _billing_receipt(
        dict(components=[dict(id="native", receipt=receipt("a", 10)), dict(id="checks", receipt=bad)])
    )
    assert not valid and not result["complete"] and result["usage"]["input_tokens"] == 30
    normalized, valid = _billing_receipt(result)
    assert valid and normalized == result


@pytest.mark.parametrize("malformed", [None, dict(scores={"required_pass": float("nan")}, artifacts=[])])
def test_malformed_native_result_is_archived_not_crashed(tmp_path, monkeypatch, malformed):
    b, t, r = make_hybrid(tmp_path, monkeypatch)
    b.instances["native"].grade = lambda *a, **k: malformed
    with pytest.raises(AdapterError) as exc:
        b.grade(t, r, timeout=10)
    assert (
        exc.value.facts["artifacts"] and exc.value.facts["token_usage"]["components"][0]["receipt"]["complete"] is False
    )


def test_file_metadata_cannot_pass_direct_llm_judgment():
    e = collect([spec("doc", "file", {"formats": ["docx_index"]})], lambda _: docx())[0]
    r = evaluate(plan(check("llm", rubric="Verify content")), [e], client=Model([]))
    assert r["checks"][0]["status"] == "unknown" and r["usage"]["requests"] == 0


def test_default_complete_and_optional_counters():
    usage = dict(input_tokens=5, output_tokens=3, cache_read_tokens=2, cache_write_tokens=1, reasoning_tokens=2)
    parts = [dict(id="a", receipt=dict(usage=usage)), dict(id="b", receipt=dict(usage=usage))]
    totals = {key: 2 * count for key, count in usage.items()}
    normalized, valid = _billing_receipt(dict(components=parts, complete=True))
    assert valid and normalized["complete"]
    assert normalized["usage"] == totals
    assert _billing_receipt(dict(components=parts, usage=totals)) == (normalized, True)
    assert not _billing_receipt(dict(components=parts, usage=dict(totals, reasoning_tokens=3)))[1]


@pytest.mark.parametrize("case", ["execute", "grade", "bad_total", "bad_complete"])
def test_untrusted_receipts_preserve_known_cost_and_fail_closed(case):
    from corsi.substrate.metering.llm_meter import UsageMeter
    from tests.support.evaluation import run, setup

    evaluator, target, benchmark, _ = setup()
    ledger = []
    evaluator.usage_meter = UsageMeter("run", ledger.append)
    evaluator.declaration["grading_metering"] = dict(mode="external", no_model=False)
    part = dict(id="native", receipt=receipt("native-model", 10))
    usage = dict(components=[part])
    if case == "bad_total":
        usage["usage"] = dict(input_tokens=0, output_tokens=2)
    elif case == "bad_complete":
        usage["complete"] = False
    else:
        part["metering"] = "none"
    if case == "execute":
        original = target.execute
        target.execute = lambda *a, **kw: dict(original(*a, **kw), token_usage=usage)
    else:
        benchmark.grade = lambda *a, **kw: dict(scores={"score": 1}, artifacts=[], token_usage=usage)
    run(evaluator, task_ids=("0",))
    purpose = "target_usage" if case == "execute" else "grading_usage"
    bills = [row for row in ledger if row["context"]["purpose"] == purpose]
    assert len(bills) == 1
    assert bills[0]["metering"] == "external"
    assert bills[0]["usage"]["known_tokens"] == 12
    assert not bills[0]["usage"]["complete"]


def test_hybrid_rejects_child_mode_override(tmp_path, monkeypatch):
    hybrid, task, result = make_hybrid(tmp_path, monkeypatch)
    child = hybrid.instances["native"]
    child.metering = "none"
    part = dict(id="request-0", metering="none", receipt=receipt("model", 10))

    def grade(*args, **kwargs):
        scores = dict(required_pass=1, quality_lower_bound=1, coverage=1, judgment_ready=1)
        return dict(scores=scores, artifacts=[], token_usage=dict(components=[part]))

    child.grade = grade
    with pytest.raises(AdapterError) as failure:
        hybrid.grade(task, result, timeout=10)
    recorded = failure.value.facts["token_usage"]["components"][0]
    assert recorded["metering"] == "external"
    assert recorded["receipt"]["usage"]["input_tokens"] == 10
    assert recorded["receipt"]["complete"] is False


def test_metering_frozen_at_evaluation_start():
    from corsi.substrate.metering.llm_meter import UsageMeter
    from tests.support.evaluation import run, setup

    evaluator, target, _, _ = setup()
    target.metering = "gateway"
    ledger = []
    evaluator.usage_meter = UsageMeter("run", ledger.append)

    def execute(*args, **kwargs):
        target.metering = "none"
        return dict(output="answer", elapsed=0, status="completed", token_usage=receipt("model", 10))

    target.execute = execute
    run(evaluator, task_ids=("0", "1"))
    bills = [fact for fact in ledger if fact["context"]["purpose"] == "target_usage"]
    assert len(bills) == 2
    assert all(bill["metering"] == "gateway" and bill["usage"]["known_tokens"] == 12 for bill in bills)
