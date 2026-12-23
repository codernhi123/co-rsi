import io
import zipfile

import pytest

from corsi.adapters.benchmark.judge.evidence import collect, extract
from corsi.adapters.benchmark.judge.office_data import S, W


def package(parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for path, raw in parts.items():
            z.writestr(path, raw)
    return out.getvalue()


def workbook(formula=False):
    return package(
        {
            "xl/workbook.xml": (
                f'<workbook xmlns="{S}" xmlns:r="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships"><sheets><sheet name="Metrics" r:id="s1"/'
                "></sheets></workbook>"
            ),
            "xl/_rels/workbook.xml.rels": (
                '<Relationships><Relationship Id="s1" Target="worksheets/sheet9.xml"/></Relationships>'
            ),
            "xl/worksheets/sheet9.xml": (
                f'<worksheet xmlns="{S}"><sheetData><row r="2"><c r="B2"><f>SUM(A1:A3)</f><v>'
                "999</v></c></row></sheetData></worksheet>"
            )
            if formula
            else f'<worksheet xmlns="{S}"><sheetData><row r="2"><c r="B2"><v>240</v></c></row></sheetData></worksheet>',
        }
    )


def test_docx_main_body_and_table_text_without_revision_guessing():
    raw = package(
        {
            "word/document.xml": (
                f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>Summary</w:t></w:r></w:p><'
                "w:tbl><w:tr><w:tc><w:p><w:r><w:t>240</w:t></w:r></w:p></w:tc></w:tr></"
                "w:tbl></w:body></w:document>"
            )
        }
    )
    assert extract(raw, "docx_text", {}) == ("Summary\n240", "text")
    revisions = package({"word/document.xml": f'<w:document xmlns:w="{W}"><w:body><w:del/></w:body></w:document>'})
    with pytest.raises(KeyError):
        extract(revisions, "docx_text", {})


def test_spreadsheet_declared_sheet_relationship_and_numeric_value():
    assert extract(workbook(), "xlsx_number", {"sheet": "Metrics", "cell": "B2"}) == (240, "number")
    with pytest.raises(KeyError):
        extract(workbook(), "xlsx_number", {"sheet": "Other", "cell": "B2"})


def test_cached_formula_is_not_independent_numeric_evidence():
    cell, kind = extract(workbook(True), "xlsx_cell", {"sheet": "Metrics", "cell": "B2"})
    assert cell["formula"] == "SUM(A1:A3)" and cell["value"] == 999
    assert cell["value_basis"] == "unverified_formula_cache"
    spec = dict(
        id="cell",
        source="artifact",
        name="book",
        format="xlsx_number",
        selector={"sheet": "Metrics", "cell": "B2"},
        public=True,
    )
    assert collect([spec], lambda _: workbook(True))[0].status == "missing"


def test_office_xml_entities_are_rejected():
    raw = package({"word/document.xml": f'<!DOCTYPE x><w:document xmlns:w="{W}"><w:body/></w:document>'})
    with pytest.raises(ValueError):
        extract(raw, "docx_text", {})


def ppt_objects(table=None, chart=None):
    from corsi.adapters.benchmark.judge.office import NS
    from corsi.adapters.benchmark.judge.office_data import C
    from tests.unit_tests.adapters.benchmark.common.test_composed_judge import deck

    with zipfile.ZipFile(io.BytesIO(deck())) as z:
        parts = {n: z.read(n) for n in z.namelist()}
    raw = parts["ppt/slides/slide7.xml"].decode()
    if table is not None:
        raw = raw.replace("</p:spTree>", table + "</p:spTree>")
    if chart is not None:
        raw = raw.replace("</p:spTree>", f'<c:chart xmlns:c="{C}" xmlns:r="{NS["r"]}" r:id="chart"/></p:spTree>')
        parts["ppt/slides/_rels/slide7.xml.rels"] = (
            '<Relationships><Relationship Id="chart" Target="../charts/chart9.xml"/></Relationships>'
        )
        parts["ppt/charts/chart9.xml"] = chart
    parts["ppt/slides/slide7.xml"] = raw
    return package(parts)


def test_ppt_table_preserves_cell_order_and_rejects_merged_ambiguity():
    table = (
        "<a:tbl><a:tr><a:tc><a:txBody><a:p><a:r><a:t>East</a:t></a:r></a:p></"
        "a:txBody></a:tc><a:tc><a:txBody><a:p><a:r><a:t>120</a:t></a:r></a:p></"
        "a:txBody></a:tc></a:tr></a:tbl>"
    )
    assert extract(ppt_objects(table=table), "pptx_table", {"slide": 1, "index": 1}) == (
        [["East", "120"]],
        "structured",
    )
    with pytest.raises(KeyError):
        extract(
            ppt_objects(table=table.replace("<a:tc>", '<a:tc gridSpan="2">', 1)), "pptx_table", {"slide": 1, "index": 1}
        )


def test_chart_cached_display_data_is_not_claimed_as_source_workbook_truth():
    from corsi.adapters.benchmark.judge.office_data import C

    chart = (
        f'<c:chartSpace xmlns:c="{C}"><c:chart><c:ser><c:cat><c:strRef><c:strCache><'
        'c:ptCount val="1"/><c:pt idx="0"><c:v>East</c:v></c:pt></c:strCache></'
        'c:strRef></c:cat><c:val><c:numRef><c:numCache><c:ptCount val="1"/><c:pt '
        'idx="0"><c:v>120</c:v></c:pt></c:numCache></c:numRef></c:val></c:ser></'
        "c:chart></c:chartSpace>"
    )
    value, kind = extract(ppt_objects(chart=chart), "pptx_chart", {"slide": 1, "index": 1})
    assert value == [dict(categories=["East"], values=[120], value_basis="cached_display")]
    with pytest.raises(ValueError):
        extract(ppt_objects(chart=chart.replace('idx="0"', 'idx="2"')), "pptx_chart", {"slide": 1, "index": 1})
