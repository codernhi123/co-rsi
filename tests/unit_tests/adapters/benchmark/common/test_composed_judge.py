import io
import json
import zipfile

import pytest

from corsi.adapters.benchmark.configured import benchmark as configured
from corsi.adapters.benchmark.hybrid.benchmark import HybridBenchmark
from corsi.adapters.benchmark.judge.evidence import collect, extract
from corsi.adapters.benchmark.judge.office import inventory
from corsi.adapters.benchmark.judge.policy import admit
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import PreparationContext, ScoringContext


def manifest(split="test"):
    return [
        dict(
            plan=dict(
                task_id="hello-world",
                requirements="Include World",
                checks=[
                    dict(
                        id="word",
                        source="Include World",
                        method="contains",
                        evidence=["answer"],
                        required=True,
                        weight=1,
                        params={"text": "World"},
                        feedback=True,
                    )
                ],
            ),
            split=split,
            evidence=[dict(id="answer", source="answer", name="answer", format="text", selector={}, public=True)],
            references={},
        )
    ]


def hybrid(tmp_path, monkeypatch):
    path = tmp_path / "checks.json"
    path.write_text(json.dumps(manifest()))
    config = HybridBenchmark.resolve_config(
        dict(
            native=dict(module="corsi.adapters.benchmark.hello_world.benchmark", name="HelloWorld", config={}),
            checks={"manifest": str(path)},
            native_requirements={"correct": 1},
        ),
        base_dir=tmp_path,
    )
    p = HybridBenchmark.prepare(config, PreparationContext(tmp_path, "test-run", "prepare", None))
    ctx = ScoringContext(p, config, directory=tmp_path, run_id="test-run", root_id="root")
    monkeypatch.setenv("CORSI_EXECUTION_ID", "hybrid-grade")
    return HybridBenchmark.create(p, ctx), Task(**p["tasks"][0]), p


@pytest.mark.parametrize("answer,expected", [("Hello World", 1), ("Wrong World", 0)])
def test_hybrid_native_cannot_be_overridden_by_quality(tmp_path, monkeypatch, answer, expected):
    b, t, p = hybrid(tmp_path, monkeypatch)
    r = dict(
        task_id=t.task_id,
        content_id=t.content_id,
        repetition=0,
        status="completed",
        answer=answer,
        snapshot_id="candidate",
    )
    out = b.grade(t, r, timeout=30)
    assert out["scores"]["native.correct"] == out["scores"]["native_pass"] == expected
    assert out["scores"]["checks.quality_lower_bound"] == 1
    assert "public_feedback" not in out
    reports = [json.loads((tmp_path / ref["path"]).read_text()) for ref in out["artifacts"]]
    assert any(x.get("schema") == "judge.hybrid.v1" for x in reports)
    assert any(x.get("schema") == "judge.report.v1" for x in reports)


def test_hybrid_rejects_wrong_task_before_grading(tmp_path, monkeypatch):
    b, t, p = hybrid(tmp_path, monkeypatch)
    with pytest.raises(AdapterError):
        b.grade(t, dict(task_id=t.task_id, content_id="wrong", repetition=0), timeout=30)


def test_frozen_implementation_detects_changed_logic(tmp_path, monkeypatch):
    path = tmp_path / "checks.json"
    path.write_text(json.dumps(manifest()))
    config = configured.ConfiguredBenchmark.resolve_config({"manifest": str(path)}, base_dir=tmp_path)
    p = configured.ConfiguredBenchmark.prepare(config, PreparationContext(tmp_path, "test-run", "prepare", None))
    ctx = ScoringContext(p, config, directory=tmp_path, run_id="test-run", root_id="root")
    monkeypatch.setattr(configured, "implementation_identity", lambda *a: {"changed": True})
    with pytest.raises(ValueError):
        configured.ConfiguredBenchmark.create(p, ctx)


def report(score, cost=2, retention=1):
    return dict(
        split="val",
        complete=True,
        conditions={"same": 1},
        metrics={"quality": score, "cost": cost, "retention": retention, "native_pass": 1},
    )


def test_policy_handles_cost_regression_and_metric_direction():
    kw = dict(
        pairwise=None,
        ctx=None,
        primary_metric="quality",
        minimums={"native_pass": 1},
        maximums={"cost": 3},
        regression_limits={"retention": dict(direction="maximize", tolerance=0)},
    )
    assert admit(report(2), report(1), **kw).accepted
    assert not admit(report(2, cost=4), report(1), **kw).accepted
    assert not admit(report(2, retention=0.5), report(1), **kw).accepted
    assert admit(
        report(1, cost=1), report(1, cost=2), pairwise=None, ctx=None, primary_metric="cost", direction="minimize"
    ).accepted


def test_pairwise_policy_does_not_ignore_hard_failure():
    child = report(1)
    child["metrics"]["native_pass"] = 0
    assert not admit(
        child,
        report(1),
        pairwise={"outcome": "candidate_win"},
        ctx=None,
        primary_metric="quality",
        improvement="pairwise",
        minimums={"native_pass": 1},
    ).accepted


def deck(outside=False, group=False):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(
            "ppt/presentation.xml",
            (
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/'
                '2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
                'relationships"><p:sldIdLst><p:sldId r:id="rId1"/></p:sldIdLst><p:sldSz cx='
                '"100" cy="100"/></p:presentation>'
            ),
        )
        z.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<Relationships><Relationship Id="rId1" Target="slides/slide7.xml"/></Relationships>',
        )
        shape = (
            "<p:grpSp/>"
            if group
            else '<p:sp><p:spPr><a:xfrm><a:off x="'
            + ("90" if outside else "10")
            + (
                '" y="10"/><a:ext cx="20" cy="20"/></a:xfrm></p:spPr><p:txBody><a:t>'
                "Required title</a:t></p:txBody></p:sp>"
            )
        )
        z.writestr(
            "ppt/slides/slide7.xml",
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree>'
            + shape
            + "</p:spTree></p:cSld></p:sld>",
        )
    return out.getvalue()


def test_ppt_inventory_covers_real_order_and_geometry():
    v = inventory(deck())
    assert v["coverage"]["checked_slides"] == [1]
    assert v["pages"][0]["path"].endswith("slide7.xml")
    assert extract(deck(), "pptx_bounds", {}) == (True, "structured")
    assert extract(deck(True), "pptx_bounds", {}) == (False, "structured")
    spec = dict(id="bounds", source="artifact", name="deck", format="pptx_bounds", selector={}, public=True)
    assert collect([spec], lambda _: deck(group=True))[0].status == "missing"


def test_rendered_page_evidence_retains_source_and_derived_provenance():
    import hashlib

    source = deck()
    png = b"\x89PNG\r\n\x1a\nfixture"
    ref = {"path": "grading-evidence/page.png", "sha256": hashlib.sha256(png).hexdigest()}
    rendered = dict(
        source_sha256=hashlib.sha256(source).hexdigest(),
        renderer_image="sha256:image",
        page_count=1,
        pages={1: dict(data=png, artifact=ref, sha256=ref["sha256"])},
    )
    spec = dict(id="page", source="artifact", name="deck", format="pptx_page", selector={"slide": 1}, public=False)
    ev = collect([spec], lambda _: source, render=lambda _: rendered)[0]
    assert ev.kind == "image" and ev.sha256 == rendered["source_sha256"]
    assert ev.metadata["artifact"] == ref and ev.metadata["derived_sha256"] == ref["sha256"]
    assert collect([spec], lambda _: source)[0].status == "missing"


@pytest.mark.parametrize(
    "flag", ["native_pass", "required_pass", "checks.required_pass", "judgment_ready", "checks.judgment_ready"]
)
def test_default_policy_cannot_hide_failed_or_unknown_checks(flag):
    child, parent = report(2), report(1)
    child["metrics"][flag] = 0
    parent["metrics"][flag] = 1
    assert not admit(child, parent, pairwise=None, ctx=None, primary_metric="quality").accepted
    assert not admit(
        child, parent, pairwise={"outcome": "candidate_win"}, ctx=None, primary_metric="quality", improvement="pairwise"
    ).accepted
