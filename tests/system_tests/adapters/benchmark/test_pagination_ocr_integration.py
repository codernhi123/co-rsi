import hashlib
import io
import time
import zipfile
from pathlib import Path

import pytest

from corsi.adapters.benchmark.judge.checks import evaluate
from corsi.adapters.benchmark.judge.collection import collect_artifacts
from corsi.adapters.benchmark.judge.render import convert_evidence, image_identity
from tests.support.office_artifacts import docx, package, pdf
from tests.unit_tests.adapters.benchmark.common.test_capabilities import check, plan, spec


@pytest.mark.live_env
def test_real_docx_render_page_break_and_archive(tmp_path):
    z = zipfile.ZipFile(io.BytesIO(docx()))
    parts = {n: z.read(n) for n in z.namelist()}
    parts["word/document.xml"] = parts["word/document.xml"].replace(
        b"</w:body>", b'<w:p><w:r><w:br w:type="page"/><w:t>Second page unique text</w:t></w:r></w:p></w:body>'
    )
    data = package(parts)

    def archive(path, raw):
        p = tmp_path / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        return dict(path=str(p), sha256=hashlib.sha256(raw).hexdigest())

    result = convert_evidence(
        data, "docx_pages", {}, image=image_identity("corsi-office-judge:20261210-v3"), timeout=60, archive=archive
    )
    assert result["content"]["page_count"] == 2
    assert [p["pages"] for p in result["content"]["paragraphs"]] == [[1], [2]]
    assert len(result["metadata"]["artifacts"]) == 2


@pytest.mark.live_env
def test_actual_pdf_ocr_and_low_confidence_unknown(tmp_path):
    def archive(path, raw):
        p = tmp_path / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        return dict(path=str(p), sha256=hashlib.sha256(raw).hexdigest())

    image = image_identity("corsi-office-judge:20261210-v3")
    result = convert_evidence(
        pdf(), "pdf_page_ocr", dict(page=1, language="eng", min_confidence=50), image=image, timeout=60, archive=archive
    )
    assert result["status"] == "ready" and "200" in result["content"]["text"]
    assert all(w["bbox"] for w in result["content"]["words"])
    raw = Path(result["metadata"]["artifacts"][0]["path"]).read_bytes()
    png = convert_evidence(
        raw, "png_ocr", dict(language="eng", min_confidence=50), image=image, timeout=60, archive=archive
    )
    assert png["status"] == "ready" and png["content"]["text"] == result["content"]["text"]
    evidence, refs = collect_artifacts(
        [spec("doc", "pdf_page_ocr", dict(page=1, language="eng", min_confidence=100))],
        lambda _: pdf(),
        renderer_image=image,
        deadline=time.monotonic() + 60,
        archive=archive,
    )
    assert evidence[0].status == "missing" and len(refs) == 2
    assert evaluate(plan(check("contains", text="200")), evidence)["checks"][0]["status"] == "unknown"
