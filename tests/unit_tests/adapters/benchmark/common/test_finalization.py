import pytest

from corsi.adapters.benchmark.judge.evidence import validate_source
from corsi.adapters.benchmark.judge.gateway_usage import receipts
from corsi.adapters.benchmark.judge.pagination_ocr import page_map, parse_ocr
from corsi.kernel.evaluation.evaluator import _billing_receipt
from tests.support.office_artifacts import docx
from tests.unit_tests.adapters.benchmark.common.test_capabilities import spec
from tests.unit_tests.adapters.benchmark.common.test_completion import make_hybrid


def test_gateway_per_request_receipts_and_missing_usage():
    value = receipts(
        dict(
            records=[
                dict(model="m", usage=dict(prompt_tokens=10, completion_tokens=2, total_tokens=12)),
                dict(model="m", usage=None),
            ],
            settlement_complete=True,
        ),
        scope_id="grade",
        provider="gateway",
    )
    normalized, valid = _billing_receipt(value)
    assert valid and normalized["usage"] == dict(input_tokens=10, output_tokens=2) and not normalized["complete"]
    assert all(p["metering"] == "gateway" for p in normalized["components"])
    assert _billing_receipt(normalized) == (normalized, True)
    assert not _billing_receipt(dict(components=[dict(id="x", receipt={}, metering="invalid")]))[1]


def test_hybrid_gateway_receipts_no_aggregate_double_charge(tmp_path, monkeypatch):
    b, t, result = make_hybrid(tmp_path, monkeypatch, gateway=True)

    def grade(*a, **kw):
        return dict(
            scores=dict(required_pass=1, quality_lower_bound=1, coverage=1, judgment_ready=1),
            artifacts=[],
            token_usage=receipts(
                dict(
                    records=[dict(model="m", usage=dict(prompt_tokens=10, completion_tokens=2, total_tokens=12))],
                    settlement_complete=True,
                ),
                scope_id="native",
                provider="test",
            ),
        )

    b.instances["native"].grade = grade
    out = b.grade(t, result, timeout=10)
    r, valid = _billing_receipt(out["token_usage"])
    assert valid and r["usage"]["input_tokens"] == 10
    assert r["components"][0]["id"] == "native:request-0" and r["components"][0]["metering"] == "gateway"


def test_mapping_across_pages_and_no_ambiguous_guess():
    bbox = (
        b'<html><page><word xMin="1" yMin="2" xMax="8" yMax="9">Revenue:</word></'
        b'page><page><word xMin="1" yMin="2" xMax="8" yMax="9">200</word></page></html>'
    )
    value = page_map(docx(), bbox)
    assert value["paragraphs"][0]["pages"] == [1, 2]
    repeated = b'<html><page><word xMin="1" yMin="2" xMax="8" yMax="9">Revenue: 200 Revenue: 200</word></page></html>'
    value = page_map(docx(), repeated)
    assert value["paragraphs"][0]["status"] == "ambiguous" and not value["paragraphs"][0]["pages"]


def test_ocr_coordinates_and_low_confidence_explicit():
    raw = (
        b"level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        b"1\t1\t0\t0\t0\t0\t0\t0\t800\t600\t-1\t\n"
        b"5\t1\t1\t1\t1\t1\t10\t20\t40\t30\t45.0\t200\n"
    )
    value = parse_ocr(raw, 70)
    assert value["low_confidence_words"] == 1 and value["words"][0]["bbox"] == [10, 20, 40, 30]


@pytest.mark.parametrize("language", ["eng; cat /etc/passwd", "../eng"])
def test_ocr_rejects_invalid_language(language):
    with pytest.raises(ValueError):
        validate_source(spec("x", "pdf_page_ocr", dict(page=1, language=language, min_confidence=70)))
