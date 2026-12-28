# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import copy
import hashlib
import io
import json
import zipfile

import pytest

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.adapters.benchmark.judge.checks import EvaluationPlan, Evidence, evaluate, public_projection
from corsi.adapters.benchmark.judge.client import JudgeTimeout, attempt_usage
from corsi.adapters.benchmark.judge.evidence import collect, extract
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import PreparationContext, ScoringContext
from examples.configured_judge.src.gate import admit


def check(id="total", method="number_close", refs=None, params=None, required=True, feedback=True):
    return dict(
        id=id,
        source="Total must match source",
        method=method,
        evidence=refs or ["expected", "actual"],
        required=required,
        weight=1,
        params=params if params is not None else dict(absolute_tolerance=0.01, relative_tolerance=0),
        feedback=feedback,
    )


def plan(*items):
    return EvaluationPlan.create(
        dict(task_id="report", requirements="Total must match source", checks=list(items or [check()]))
    )


def ev(id, value, public=True):
    return Evidence(id, value, "input:" + id, hashlib.sha256(json.dumps(value).encode()).hexdigest(), public)


class Model:
    provider = "test"
    model = "fixed"

    def __init__(self, response=None):
        self.response = response or dict(
            status="pass", score=1, reason="Supported by the source", evidence_refs=["expected", "actual"]
        )
        self.calls = []

    def complete(self, messages, timeout):
        self.calls.append((messages, timeout))
        if isinstance(self.response, Exception):
            raise self.response
        return json.dumps(self.response), attempt_usage(10, 5, 0)


def test_hard_failure_cannot_be_hidden_by_model_quality():
    p = plan(check(), check("style", "llm", params={"rubric": "0 unsupported; 1 fully supported"}, required=False))
    r = evaluate(p, [ev("expected", 100), ev("actual", 120)], client=Model())
    assert r["metrics"] == dict(quality_lower_bound=0.5, coverage=1, judgment_ready=1, required_pass=0)
    assert r["checks"][0]["status"] == "fail"
    assert r["usage"]["requests"] == 1


@pytest.mark.parametrize("state,expected", [("missing", "unknown"), ("error", "error")])
def test_unavailable_evidence_not_guessed_or_counted_as_pass(state, expected):
    m = Model()
    p = plan(check(method="llm", params={"rubric": "Verify total"}))
    r = evaluate(p, [ev("expected", 100), Evidence("actual", None, "file:missing", "", status=state)], client=m)
    assert r["checks"][0]["status"] == expected
    assert r["metrics"]["judgment_ready"] == r["metrics"]["required_pass"] == 0
    assert not m.calls


@pytest.mark.parametrize(
    "changes",
    [
        dict(score=float("nan")),
        dict(evidence_refs=["invented"]),
        dict(status="pass", evidence_refs=[]),
        dict(status="unknown", score=1),
        dict(reason=""),
    ],
)
def test_model_invalid_output_is_error_and_usage_is_kept(changes):
    m = Model(dict(status="pass", score=1, reason="ok", evidence_refs=["actual"], **{}))
    m.response.update(changes)
    r = evaluate(plan(check(method="llm", params={"rubric": "Verify"})), [ev("expected", 1), ev("actual", 1)], client=m)
    assert r["checks"][0]["status"] == "error"
    assert r["usage"]["input_tokens"] == 10
    assert len(m.calls) == 1


def test_timeout_records_unknown_usage():
    r = evaluate(
        plan(check(method="llm", params={"rubric": "Verify"})),
        [ev("expected", 1), ev("actual", 1)],
        client=Model(JudgeTimeout("timeout")),
    )
    assert r["checks"][0]["status"] == "error"
    assert r["usage"]["n_unknown"] == 1


def test_public_projection_never_exposes_private_reference_or_validation():
    p = plan()
    r = evaluate(p, [ev("expected", 123456, False), ev("actual", 0)])
    assert public_projection(p, r, split="train")["checks"] == []
    assert public_projection(p, r, split="val") is None
    assert public_projection(p, r, split="test") is None
    r2 = evaluate(p, [ev("expected", 100), ev("actual", 120)])
    assert public_projection(p, r2, split="train")["checks"][0]["status"] == "fail"


def test_plan_is_immutable_and_rejects_unsourced_or_unknown_checks():
    p = plan()
    cfg = p.config
    cfg["checks"][0]["params"]["absolute_tolerance"] = 100
    assert p.config["checks"][0]["params"]["absolute_tolerance"] == 0.01


@pytest.mark.parametrize(
    ("field", "value"),
    [("source", "Invented requirement"), ("method", "run_shell"), ("weight", float("inf"))],
)
def test_plan_rejects_unsourced_or_unknown_checks(field, value):
    c = check()
    c[field] = value
    with pytest.raises(ValueError):
        plan(c)


def test_full_declared_csv_range_and_units_are_checked():
    raw = b"revenue\n100\n200\n"
    selector = dict(column="revenue", start=1, stop=2, scale=0.01)
    assert extract(raw, "csv_sum", selector) == (3.0, "number")
    with pytest.raises(KeyError):
        extract(raw, "csv_sum", dict(selector, stop=3))
    with pytest.raises(ValueError):
        extract(b"revenue\nNaN\n", "csv_sum", dict(selector, stop=1))


def pptx():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr(
            "ppt/presentation.xml",
            (
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/'
                '2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
                'relationships"><p:sldIdLst><p:sldId r:id="rId9"/></p:sldIdLst></'
                "p:presentation>"
            ),
        )
        z.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<Relationships><Relationship Id="rId9" Target="slides/slide7.xml"/></Relationships>',
        )
        z.writestr(
            "ppt/slides/slide7.xml",
            (
                '<slide xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><'
                "a:t>Sales total: 300</a:t></slide>"
            ),
        )
    return data.getvalue()


def test_pptx_uses_presentation_order_and_missing_slides_are_unknown():
    spec = dict(id="slide", source="artifact", name="deck", format="pptx_text", selector={"slide": 1}, public=True)
    assert collect([spec], lambda _: pptx())[0].content == "Sales total: 300"
    spec["selector"]["slide"] = 2
    assert collect([spec], lambda _: pptx())[0].status == "missing"
    assert collect([spec], lambda _: b"corrupted")[0].status == "error"


def row(split="train"):
    return dict(
        plan=plan(check(method="equals", params={})).config,
        split=split,
        evidence=[
            dict(id="actual", source="answer", name="answer", format="text", selector={}, public=True),
            dict(id="expected", source="reference", name="reference", format="text", selector={}, public=False),
        ],
        references={"reference": dict(text="correct", public=False)},
    )


def prepared(tmp_path, monkeypatch, rows=None):
    manifest = tmp_path / "tasks.json"
    manifest.write_text(json.dumps(rows or [row()]))
    config = ConfiguredBenchmark.resolve_config({"manifest": str(manifest)}, base_dir=tmp_path)
    context = PreparationContext(tmp_path, "test-run", "prepare-1", None)
    value = ConfiguredBenchmark.prepare(config, context)
    scoring = ScoringContext(value, config, directory=tmp_path, run_id="test-run", root_id="root")
    benchmark = ConfiguredBenchmark.create(value, scoring)
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-1")
    task = Task(**value["tasks"][0])
    result = dict(
        status="completed",
        answer="correct",
        snapshot_id="candidate",
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
    )
    return benchmark, task, result, value


def test_real_preparation_grade_archive_and_privacy(tmp_path, monkeypatch):
    b, t, r, p = prepared(tmp_path, monkeypatch)
    assert "correct" not in json.dumps(p["tasks"])
    score = b.grade(t, r, timeout=5)
    assert score["scores"]["quality_lower_bound"] == 1
    assert score["public_feedback"]["checks"] == []
    artifact = score["artifacts"][0]
    raw = (tmp_path / artifact["path"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == artifact["sha256"]
    report = json.loads(raw)
    assert report["context"]["snapshot_id"] == "candidate"
    assert report["checks"][0]["status"] == "pass"
    # Re-read fixed conditions, not a mutated source manifest.
    (tmp_path / "tasks.json").write_text("[]")
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-2")
    assert b.grade(t, dict(r, answer="wrong"), timeout=5)["scores"]["required_pass"] == 0
    with pytest.raises(AdapterError):
        b.grade(t, dict(r, content_id="different"), timeout=5)
    (tmp_path / b.grading["manifest"]["path"]).write_text("{}")
    with pytest.raises(AdapterError):
        b.grade(t, r, timeout=5)


def test_gate_blocks_quality_when_mandatory_unknown_and_uses_comparable_metrics():
    parent = dict(
        split="val",
        complete=True,
        conditions={"fixed": 1},
        metrics=dict(quality_lower_bound=0.5, coverage=1, judgment_ready=1, required_pass=1),
    )
    child = copy.deepcopy(parent)
    child["metrics"]["quality_lower_bound"] = 1
    assert admit(child, parent, pairwise=None, ctx=None).accepted
    child["metrics"]["required_pass"] = 0
    assert not admit(child, parent, pairwise=None, ctx=None).accepted
    child["metrics"]["required_pass"] = 1
    child["metrics"]["judgment_ready"] = 0
    assert not admit(child, parent, pairwise=None, ctx=None).accepted
    child["conditions"] = {"fixed": 2}
    with pytest.raises(ValueError):
        admit(child, parent, pairwise=None, ctx=None)


def test_unseen_task_uses_same_engine_without_category_dispatch():
    requirements = "The analysis must explain uncertainty."
    c = check("uncertainty", "contains", ["report"], {"text": "uncertainty"})
    c["source"] = requirements
    p = EvaluationPlan.create(dict(task_id="new-business-analysis", requirements=requirements, checks=[c]))
    r = evaluate(p, [ev("report", "Revenue increased; uncertainty remains due to missing regions.")])
    assert r["metrics"]["required_pass"] == 1
    assert evaluate(p, [ev("report", "Revenue increased.")])["metrics"]["required_pass"] == 0


def test_office_csv_to_pptx_numbers_with_real_readers():
    sources = [
        dict(
            id="expected",
            source="reference",
            name="sales",
            format="csv_sum",
            selector=dict(column="revenue", start=1, stop=2, scale=1),
            public=True,
        ),
        dict(
            id="actual",
            source="artifact",
            name="deck",
            format="pptx_number",
            selector=dict(slide=1, prefix="Sales total: ", suffix="", scale=1),
            public=True,
        ),
    ]
    evidence = collect(sources, lambda s: b"revenue\n100\n200\n" if s["name"] == "sales" else pptx())
    assert evaluate(plan(), evidence)["metrics"]["required_pass"] == 1
    evidence = collect(sources, lambda s: b"revenue\n100\n210\n" if s["name"] == "sales" else pptx())
    assert evaluate(plan(), evidence)["checks"][0]["status"] == "fail"


@pytest.mark.parametrize(
    "winners,expected",
    [
        (["B", "A"], "candidate_win"),
        (["A", "B"], "parent_win"),
        (["tie", "tie"], "tie"),
        (["A", "A"], "position_conflict"),
    ],
)
def test_generic_pairwise_swaps_inputs_and_preserves_conflicts(winners, expected):
    from corsi.adapters.benchmark.judge.comparison import compare_text

    class PairModel:
        def __init__(self):
            self.calls = []

        def complete(self, messages, timeout):
            self.calls.append(messages)
            return json.dumps(
                dict(winner=winners[len(self.calls) - 1], reason="Requirement comparison")
            ), attempt_usage(10, 2, 0)

    model = PairModel()
    result = compare_text(
        model,
        requirements="Plan must cover the task",
        rubric="Prefer feasible complete steps",
        parent="Draft plan",
        candidate="Revised plan",
    )
    assert result["outcome"] == expected
    assert result["usage"]["requests"] == 2
    assert json.loads(model.calls[0][1]["content"]) == dict(A="Draft plan", B="Revised plan")
    assert json.loads(model.calls[1][1]["content"]) == dict(A="Revised plan", B="Draft plan")


def test_vlm_receives_actual_image_and_llm_does_not_silently_ignore_it():
    image = Evidence("page", "data:image/png;base64,aGVsbG8=", "artifact:page", "a" * 64, True, kind="image")
    c = check("layout", "vlm", ["page"], {"rubric": "1 readable, 0 unreadable"})
    m = Model(dict(status="pass", score=1, reason="Readable", evidence_refs=["page"]))
    assert evaluate(plan(c), [image], client=m)["checks"][0]["status"] == "pass"
    assert m.calls[0][0][1]["content"][1]["type"] == "image_url"
    c["method"] = "llm"
    assert evaluate(plan(c), [image], client=m)["checks"][0]["status"] == "error"
    assert len(m.calls) == 1


def test_plan_proposal_is_validated_and_never_grants_feedback_permission():
    from corsi.adapters.benchmark.judge.checks import propose_plan

    proposed = plan(check(feedback=False)).config
    result = propose_plan(
        Model(proposed), task_id="report", requirements="Total must match source", evidence_ids=["expected", "actual"]
    )
    assert result["status"] == "ok" and result["proposal"] == proposed
    proposed["checks"][0]["feedback"] = True
    result = propose_plan(
        Model(proposed), task_id="report", requirements="Total must match source", evidence_ids=["expected", "actual"]
    )
    assert result["status"] == "invalid" and result["proposal"] is None
    proposed["checks"][0]["feedback"] = False
    proposed["checks"][0]["source"] = "Invented requirement"
    assert (
        propose_plan(
            Model(proposed),
            task_id="report",
            requirements="Total must match source",
            evidence_ids=["expected", "actual"],
        )["proposal"]
        is None
    )


def test_duplicate_model_keys_are_not_silently_accepted():
    class DuplicateModel:
        def complete(self, messages, timeout):
            return (
                '{"status":"fail","status":"pass","score":1,"reason":"ok","evidence_refs":["actual"]}',
                attempt_usage(3, 4, 0),
            )

    r = evaluate(
        plan(check(method="llm", params={"rubric": "Verify"})),
        [ev("expected", 1), ev("actual", 1)],
        client=DuplicateModel(),
    )
    assert r["checks"][0]["status"] == "error"
    assert r["usage"]["requests"] == 1


def test_artifact_tampering_is_an_error_not_a_quality_failure(tmp_path, monkeypatch):
    r = row()
    r["evidence"][0].update(source="artifact", name="report")
    b, t, output, _ = prepared(tmp_path, monkeypatch, [r])
    path = "target-outputs/report.txt"
    (tmp_path / "target-outputs").mkdir()
    (tmp_path / path).write_bytes(b"correct")
    reference = dict(path=path, sha256=hashlib.sha256(b"correct").hexdigest())
    output.update(artifacts=[reference], result_artifacts={"report": reference})
    assert b.grade(t, output, timeout=5)["scores"]["required_pass"] == 1
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-tampered")
    (tmp_path / path).write_bytes(b"tampered")
    score = b.grade(t, output, timeout=5)
    report = json.loads((tmp_path / score["artifacts"][0]["path"]).read_text())
    assert report["checks"][0]["status"] == "error"
    assert score["scores"]["judgment_ready"] == 0


def test_visual_check_cannot_approve_without_image_evidence():
    c = check("layout", "vlm", ["page"], {"rubric": "Check readable layout"})
    m = Model(dict(status="pass", score=1, reason="Looks good", evidence_refs=["page"]))
    report = evaluate(plan(c), [ev("page", "This slide is beautiful")], client=m)
    assert report["checks"][0]["status"] == "unknown"
    assert report["metrics"]["judgment_ready"] == 0
    assert not m.calls


def test_duplicate_csv_headers_and_json_keys_do_not_select_arbitrary_values():
    with pytest.raises(ValueError):
        extract(b"revenue,revenue\n100,200\n", "csv_sum", dict(column="revenue", start=1, stop=1, scale=1))
    with pytest.raises(ValueError):
        extract(b'{"total":100,"total":200}', "json", {"path": ["total"]})


def test_identical_common_text_never_calls_model():
    from corsi.adapters.benchmark.judge.comparison import compare_text

    class NoCall:
        def complete(self, *args, **kwargs):
            raise AssertionError("Identical text must not call a model")

    result = compare_text(
        NoCall(),
        requirements="Check factual correctness",
        rubric="Prefer supported claims",
        parent="The score is 42.",
        candidate="The score is 42.",
    )
    assert result["outcome"] == "tie"
    assert result["decision_basis"] == "exact_text"
    assert result["calls"] == []
    assert result["usage"]["requests"] == 0


def test_rules_run_before_model_consumes_budget_and_keep_declared_order(monkeypatch):
    import corsi.adapters.benchmark.judge.checks as checks

    clock = [0.0]
    monkeypatch.setattr(checks.time, "monotonic", lambda: clock[0])

    class SlowModel(Model):
        def complete(self, messages, timeout):
            clock[0] = 20.0
            return super().complete(messages, timeout)

    p = plan(check("semantic", "llm", params={"rubric": "Check supplied values"}), check("total"))
    result = evaluate(p, [ev("expected", 100), ev("actual", 100)], client=SlowModel(), timeout=10)
    assert [r["criterion_id"] for r in result["checks"]] == ["semantic", "total"]
    assert [r["status"] for r in result["checks"]] == ["pass", "pass"]
    assert result["usage"]["requests"] == 1


@pytest.mark.parametrize(
    "data,fmt,selector",
    [
        (b'{"value":1e400}', "json", {"path": ["value"]}),
        (b"value\n1e308\n1e308\n", "csv_sum", dict(column="value", start=1, stop=2, scale=1)),
        (b"value\n1e308\n", "csv_sum", dict(column="value", start=1, stop=1, scale=100)),
    ],
)
def test_numeric_evidence_overflow_is_local_error(data, fmt, selector):
    spec = dict(id="actual", source="artifact", name="values", format=fmt, selector=selector, public=True)
    collected = collect([spec], lambda _: data)
    assert collected[0].status == "error"
    result = evaluate(plan(), [ev("expected", 1), *collected])
    assert result["checks"][0]["status"] == "error"
    assert result["metrics"]["required_pass"] == 0


def test_nonserializable_model_evidence_does_not_abort_other_checks():
    m = Model()
    p = plan(check("model", "llm", refs=["bad"], params={"rubric": "Check values"}), check("total"))
    result = evaluate(
        p, [Evidence("bad", float("inf"), "input:bad", "a" * 64), ev("expected", 1), ev("actual", 1)], client=m
    )
    assert [x["status"] for x in result["checks"]] == ["error", "pass"]
    assert m.calls == []


@pytest.mark.parametrize("conditions", [None, {}, "same"])
def test_gate_requires_explicit_nonempty_comparison_conditions(conditions):
    parent = dict(
        split="val", complete=True, metrics=dict(quality_lower_bound=0.5, coverage=1, judgment_ready=1, required_pass=1)
    )
    if conditions is not None:
        parent["conditions"] = conditions
    child = copy.deepcopy(parent)
    child["metrics"]["quality_lower_bound"] = 1
    with pytest.raises(ValueError, match="conditions"):
        admit(child, parent, pairwise=None, ctx=None)


def test_huge_integer_is_rejected_by_numeric_check_without_aborting():
    result = evaluate(plan(), [ev("expected", 1), ev("actual", 10**400)])
    assert result["checks"][0]["status"] == "error"
    assert result["metrics"]["required_pass"] == 0


def test_prepared_grading_version_cannot_silently_change(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.judge.checks import digest

    benchmark, _, _, value = prepared(tmp_path, monkeypatch)
    assert value["conditions"]["grader_id"] == "configured-checks:v3"
    assert value["conditions"]["grading"]["protocol"] == 3
    old = copy.deepcopy(value)
    old["conditions"]["grader_id"] = "configured-checks:v1"
    with pytest.raises(ValueError, match="conditions changed"):
        ConfiguredBenchmark.create(old, benchmark.context)
    old = copy.deepcopy(value)
    old["conditions"]["grading"]["protocol"] = 1
    old["conditions"]["runtime_id"] = digest(old["conditions"]["grading"])
    with pytest.raises(ValueError, match="conditions changed"):
        ConfiguredBenchmark.create(old, benchmark.context)


def test_openai_compat_judge_and_configured_benchmark_support_null_temperature(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.judge.client import OpenAICompatJudge

    sent_bodies = []
    judge = OpenAICompatJudge("gpt-6.3-astra", base_url="http://127.0.0.1:9999/v1", temperature=None)
    monkeypatch.setattr(
        judge,
        "_post",
        lambda payload, timeout: (
            sent_bodies.append(json.loads(payload.decode("utf-8")))
            or {
                "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 4},
            }
        ),
    )
    txt, _ = judge.complete([{"role": "user", "content": "hi"}], timeout=5.0)
    assert txt == '{"ok": true}'
    assert "temperature" not in sent_bodies[-1]

    manifest = tmp_path / "tasks.json"
    manifest.write_text(json.dumps([row()]))
    monkeypatch.setenv("TEST_JUDGE_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("TEST_JUDGE_KEY", "dummy")

    cfg_legacy = ConfiguredBenchmark.resolve_config(
        {
            "manifest": str(manifest),
            "model": {"name": "m", "base_url_env": "TEST_JUDGE_URL", "api_key_env": "TEST_JUDGE_KEY"},
        },
        base_dir=tmp_path,
    )
    assert "temperature" not in cfg_legacy["model"]

    cfg_null = ConfiguredBenchmark.resolve_config(
        {
            "manifest": str(manifest),
            "model": {
                "name": "m",
                "base_url_env": "TEST_JUDGE_URL",
                "api_key_env": "TEST_JUDGE_KEY",
                "temperature": None,
            },
        },
        base_dir=tmp_path,
    )
    assert cfg_null["model"]["temperature"] is None
    prep_null = ConfiguredBenchmark.prepare(cfg_null, PreparationContext(tmp_path / "pnull", "r", "p", None))
    scoring = ScoringContext(prep_null, cfg_null, directory=tmp_path / "pnull", run_id="r", root_id="root")
    bench_null = ConfiguredBenchmark.create(prep_null, scoring)
    assert bench_null.client.temperature is None
    assert bench_null.client.transport_retries == 0
    assert bench_null.client.max_tokens == 4096

    cfg_custom = ConfiguredBenchmark.resolve_config(
        {
            "manifest": str(manifest),
            "model": {
                "name": "m",
                "base_url_env": "TEST_JUDGE_URL",
                "api_key_env": "TEST_JUDGE_KEY",
                "temperature": None,
                "max_tokens": 16384,
            },
        },
        base_dir=tmp_path,
    )
    prep_custom = ConfiguredBenchmark.prepare(cfg_custom, PreparationContext(tmp_path / "pcust", "r", "p", None))
    scoring_custom = ScoringContext(prep_custom, cfg_custom, directory=tmp_path / "pcust", run_id="r", root_id="root")
    bench_custom = ConfiguredBenchmark.create(prep_custom, scoring_custom)
    assert bench_custom.client.transport_retries == 0
    assert bench_custom.client.max_tokens == 16384
    with pytest.raises(ValueError, match="max_tokens"):
        ConfiguredBenchmark.resolve_config(
            {
                "manifest": str(manifest),
                "model": {
                    "name": "m",
                    "base_url_env": "TEST_JUDGE_URL",
                    "api_key_env": "TEST_JUDGE_KEY",
                    "max_tokens": 0,
                },
            },
            base_dir=tmp_path,
        )
