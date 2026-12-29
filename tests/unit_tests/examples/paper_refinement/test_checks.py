# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Paper L0 checks through TaskFunctionFilter, with a replaceable LaTeX process."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from corsi.adapters.benchmark.paper import latex
from corsi.contracts.models import FileChange, SurfaceView
from corsi.orchestration.operator.filter.task_function import TaskFunctionFilter
from corsi.substrate.configuration import ConfigurationError

MAIN = """\\documentclass{article}
\\usepackage{graphicx}
\\begin{document}
\\begin{abstract}
We reach 91.2\\% accuracy \\cite{smith2020}.
\\end{abstract}
\\input{sections/intro}
\\end{document}
"""
INTRO = """\\section{Introduction}\\label{sec:intro}
Our method improves accuracy to 91.2\\% on 3 datasets, see Section~\\ref{sec:intro}.
"""
BIB = "@article{smith2020, title={A}}\n@article{other2019, title={B}}\n"


pytestmark = pytest.mark.unit

FILTER = dict(
    module="examples.paper_refinement.src.checks",
    name="check_artifact",
    normalize_parameters="normalize_parameters",
)


def files(**over):
    base = {
        "main.tex": MAIN,
        "sections/intro.tex": INTRO,
        "refs.bib": BIB,
        "evidence/numbers.json": json.dumps({"numbers": [{"id": "acc", "value": "91.2"}], "allow_integers_upto": 10}),
        "evidence/citations.json": json.dumps(["smith2020"]),
        "private/notes.txt": "secret",
    }
    base.update(over)
    return {k: v.encode() for k, v in base.items() if v is not None}


class Builder:
    def __init__(self, **result):
        self.calls, self.result = [], result

    def __call__(self, root, *, image, timeout, cache_dir, main):
        self.calls.append(sorted(p.relative_to(root).as_posix() for p in Path(root).rglob("*") if p.is_file()))
        return latex.BuildResult(**{"ok": True, "key": "k", "log_tail": "", "pages": 4, **self.result})


def check(cand, parent=None, builder=None, **cfg):
    parent = SurfaceView("p", parent or files())
    cand = SurfaceView("c", cand)
    diff = tuple(
        FileChange(p, "modified" if p in parent.files else "added")
        for p in sorted(set(parent.files) | set(cand.files))
        if parent.files.get(p) != cand.files.get(p) and p in cand.files
    ) + tuple(FileChange(p, "deleted") for p in sorted(set(parent.files) - set(cand.files)))
    builder = builder or Builder()
    guard = TaskFunctionFilter(FILTER, dict(cache_dir="unused", **cfg))
    with patch.object(latex, "build", builder):
        d = guard.check(parent, cand, diff, None, None)
    return d.accepted, json.loads(d.reason), builder


def test_legal_edit_passes_and_compiles_without_private_files():
    ok, rep, b = check(files(**{"sections/intro.tex": INTRO.replace("improves", "clearly improves")}))
    assert ok and rep["stage"] == "passed" and rep["build"]["pages"] == 4 and rep["diff_ratio"] > 0
    assert len(b.calls) == 1 and not any(p.startswith("private/") for p in b.calls[0])
    assert "main.tex" in b.calls[0] and "evidence/numbers.json" in b.calls[0]


def test_readonly_surface_rejected():  # PAPER-V02
    path = "private/notes.txt"
    ok, rep, b = check(files(**{path: "{}"}))
    assert not ok and rep["stage"] == "surface" and any(path in f for f in rep["failures"])
    assert b.calls == []


def test_new_unlisted_number_rejected_without_compile():  # PAPER-V03
    ok, rep, b = check(files(**{"sections/intro.tex": INTRO.replace("datasets", "datasets (95.7\\% F1)")}))
    assert not ok and rep["stage"] == "numbers" and b.calls == []
    assert rep["failures"] == ["number: number '95.7' at sections/intro.tex:2"]


def test_undefined_citation_rejected_with_file_and_line():  # PAPER-V04
    ok, rep, b = check(files(**{"sections/intro.tex": INTRO + "As shown \\cite{ghost2021}.\n"}))
    assert not ok and rep["stage"] == "citations" and b.calls == []
    assert rep["failures"] == ["citation: citation_undefined 'ghost2021' at sections/intro.tex:3"]


def test_inherited_defects_do_not_block_unrelated_edits():
    bad = INTRO + "Prior work \\cite{ghost2021} got 77.7 and Fig.~\\ref{fig:none}.\n"
    parent = files(**{"sections/intro.tex": bad})
    b = Builder(undefined_citations=["ghost2021"], undefined_refs=["fig:none"])
    ok, rep, _ = check(files(**{"sections/intro.tex": bad.replace("improves", "lifts")}), parent=parent, builder=b)
    assert ok, rep
    b2 = Builder(undefined_citations=["ghost2021", "fresh"])
    ok, rep, _ = check(files(**{"sections/intro.tex": bad.replace("improves", "lifts")}), parent=parent, builder=b2)
    assert not ok and rep["stage"] == "compile" and rep["failures"] == ["compile: undefined citation fresh"]


def test_compile_failures():
    cand = files(**{"sections/intro.tex": INTRO.replace("improves", "lifts")})
    ok, rep, _ = check(cand, builder=Builder(ok=False, errors=["! Undefined control sequence."]))
    assert not ok and rep["failures"] == ["compile: failed: ! Undefined control sequence."]
    ok, rep, _ = check(cand, builder=Builder(ok=False, timed_out=True), build_timeout=5)
    assert not ok and rep["failures"] == ["compile: timed out after 5s"]
    ok, rep, _ = check(cand, builder=Builder(chktex_warnings=["Warning 24 in main.tex line 3"]))
    assert ok and rep["warnings"] == ["Warning 24 in main.tex line 3"]
    ok, rep, b = check(cand, compile_latex=False)
    assert ok and b.calls == [] and "build" not in rep


def test_normalize_config(tmp_path):
    def normalize(parameters):
        return TaskFunctionFilter.normalize_config(dict(function=FILTER, parameters=parameters), base_dir=tmp_path)[
            "parameters"
        ]

    r = normalize({})
    assert r["cache_dir"] == str((tmp_path / ".paper_cache").resolve()) and r["max_diff_ratio"] == 0.3
    old = normalize({"compile": False})
    new = normalize({"compile_latex": False})
    assert old == new and old["compile_latex"] is False
    with patch.object(latex, "build", side_effect=AssertionError("unexpected compile")):
        parent = SurfaceView("p", files())
        decision = TaskFunctionFilter(FILTER, old).check(parent, parent, (), None, None)
    assert decision.accepted and "build" not in json.loads(decision.reason)
    with pytest.raises(ConfigurationError):
        normalize({"compile": False, "compile_latex": True})


@pytest.mark.parametrize("bad", [{"max_diff_ratio": 1.5}, {"compile": "yes"}, {"image": 3}, {"nope": 1}])
def test_normalize_config_rejects_invalid_values(tmp_path, bad):
    with pytest.raises(ConfigurationError):
        TaskFunctionFilter.normalize_config(dict(function=FILTER, parameters=bad), base_dir=tmp_path)
