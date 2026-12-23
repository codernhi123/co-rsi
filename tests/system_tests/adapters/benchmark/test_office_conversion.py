"""Real fixed-image PDF reading and spreadsheet recalculation through grade()."""

import hashlib
import json
import os

import pytest

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.contracts.benchmark import Task
from corsi.substrate.preparation import PreparationContext, ScoringContext
from tests.support.office_artifacts import docx, pdf, xlsx

pytestmark = pytest.mark.skipif(
    not os.environ.get("CORSI_TEST_OFFICE_IMAGE"), reason="Requires preinstalled office image"
)


@pytest.mark.parametrize(
    "formula,cache,expected",
    [("SUM(A1:A2)", "999", "pass"), ("SUM(A1:A1)", "200", "fail"), ("NOT_A_REAL_FUNCTION(A1)", "200", "unknown")],
)
@pytest.mark.live_env
def test_configured_office_native_conversion(tmp_path, monkeypatch, formula, cache, expected):
    requirement = "Report Revenue: 200 in the document and PDF; the calculated spreadsheet total must be 200."
    evidence = [
        dict(id=k, source="artifact", name=k, format=fmt, selector=selector, public=True)
        for k, fmt, selector in [
            ("doc", "docx_text", {}),
            ("pdf", "pdf_page_text", {"page": 1}),
            ("sheet", "xlsx_recalculated_number", {"sheet": "Metrics", "cell": "B1"}),
        ]
    ]
    evidence.append(
        dict(id="reference", source="reference", name="total", format="json", selector={"path": []}, public=False)
    )
    checks = [
        dict(
            id=k,
            source=requirement,
            method="contains",
            evidence=[k],
            required=True,
            weight=1,
            params={"text": "Revenue: 200"},
            feedback=False,
        )
        for k in ("doc", "pdf")
    ]
    checks.append(
        dict(
            id="sheet",
            source=requirement,
            method="number_close",
            evidence=["sheet", "reference"],
            required=True,
            weight=1,
            params={"absolute_tolerance": 0, "relative_tolerance": 0},
            feedback=False,
        )
    )
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            [
                dict(
                    plan=dict(task_id="office", requirements=requirement, checks=checks),
                    split="val",
                    evidence=evidence,
                    references={"total": dict(text="200", public=False)},
                )
            ]
        )
    )
    config = ConfiguredBenchmark.resolve_config(
        dict(manifest=str(path), renderer_image=os.environ["CORSI_TEST_OFFICE_IMAGE"]), base_dir=tmp_path
    )
    prepared = ConfiguredBenchmark.prepare(config, PreparationContext(tmp_path, "office", "prepare", None))
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="office", root_id="root")
    bench = ConfiguredBenchmark.create(prepared, context)
    task = Task(**prepared["tasks"][0])
    named = {}
    for name, data in [("doc", docx()), ("pdf", pdf()), ("sheet", xlsx(formula, cache))]:
        path = tmp_path / "target-outputs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        named[name] = dict(path=str(path.relative_to(tmp_path)), sha256=hashlib.sha256(data).hexdigest())
    monkeypatch.setenv("CORSI_EXECUTION_ID", "office-grade")
    out = bench.grade(
        task,
        dict(
            status="completed",
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=0,
            snapshot_id="candidate",
            answer="",
            artifacts=list(named.values()),
            result_artifacts=named,
        ),
        timeout=150,
    )
    report = json.loads((tmp_path / out["artifacts"][0]["path"]).read_text())
    statuses = {c["criterion_id"]: c["status"] for c in report["checks"]}
    assert statuses == dict(doc="pass", pdf="pass", sheet=expected)
    assert out["scores"]["required_pass"] == int(expected == "pass")
    assert report["usage"]["requests"] == 0
    if expected == "pass":
        ev = next(e for e in report["evidence"] if e["id"] == "sheet")
        assert ev["metadata"]["value_basis"] == "recalculated_by_libreoffice"
        assert ev["metadata"]["derived_sha256"] != ev["sha256"]
        assert (tmp_path / ev["metadata"]["artifact"]["path"]).is_file()
