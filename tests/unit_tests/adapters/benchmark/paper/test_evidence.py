# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evidence whitelists: number extraction ignores non-prose spans; citations split undefined vs
not whitelisted."""

import json

import pytest

from corsi.adapters.benchmark.paper.evidence import (
    EvidenceIndex,
    bib_keys,
    check_citations,
    check_numbers,
    normalize_number,
    prose,
)

pytestmark = pytest.mark.unit


def index(**numbers):
    return EvidenceIndex(
        {"numbers": [{"id": "acc", "value": "91.2", "aliases": ["0.912"]}], **numbers},
        {"citations": [{"key": "smith2020", "supports": "baseline"}]},
        {"claims": [{"id": "c1", "text": "we beat the baseline"}]},
    )


def test_normalize_number():
    assert normalize_number("1{,}000") == normalize_number("1,000") == "1000"
    assert normalize_number("91.20") == "91.2"
    assert normalize_number("0.9120") == "0.912"


def test_non_prose_spans_are_blank_and_keep_lines():
    tex = (
        "\\documentclass[11pt]{article}\\usepackage{amsmath2}\n"
        "\\label{sec:3} \\vspace{12pt} width=0.5\\linewidth \\section2 % 77 in comment\n"
        "accuracy 91.2\\% \\cite{a1}\n"
    )
    body = prose(tex)
    assert len(body) == len(tex) and body.count("\n") == tex.count("\n")
    assert check_numbers(tex, index()) == []


def test_numbers_outside_whitelist_report_line_and_path():
    tex = "intro\nWe reach 91.2\\% (or 0.912) and 95.7\\% on 3 sets.\n"
    out = check_numbers(tex, index(), "sections/intro.tex")
    assert [(v.kind, v.value, v.line, v.path) for v in out] == [
        ("number", "95.7", 2, "sections/intro.tex"),
        ("number", "3", 2, "sections/intro.tex"),
    ]
    assert [v.value for v in check_numbers(tex, index(allow_integers_upto=10))] == ["95.7"]
    assert check_numbers(tex, index(allow=["95.7"], allow_integers_upto=3)) == []
    assert "sections/intro.tex:2" in str(out[0])


def test_citations_undefined_vs_not_whitelisted():
    bib = "@article{smith2020, title={A}}\n% @article{commented, title={C}}\n@inproceedings{ other2019 ,title={B}}"
    assert bib_keys(bib) == {"smith2020", "other2019"}
    tex = "x \\cite{smith2020}\n\\citep[p.~2]{other2019, ghost}\n% \\cite{hidden}\n"
    out = check_citations(tex, bib, index())
    assert [(v.kind, v.value, v.line) for v in out] == [
        ("citation_not_whitelisted", "other2019", 2),
        ("citation_undefined", "ghost", 2),
    ]


def test_from_files_and_summary():
    files = {
        "evidence/numbers.json": json.dumps({"numbers": [{"id": "n", "value": 3.5}]}).encode(),
        "evidence/citations.json": json.dumps(["k1"]).encode(),
    }
    idx = EvidenceIndex.from_files(files)
    assert idx.number_allowed("3.5") and not idx.number_allowed("4")
    assert idx.citation_keys == {"k1"} and idx.claims == []
    assert "k1" in idx.summary() and idx.summary(max_chars=10).endswith("[truncated]")
    empty = EvidenceIndex.from_files({})
    assert empty.allowed_numbers == frozenset() and empty.citation_keys == frozenset()
