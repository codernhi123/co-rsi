# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""case-0 fixture (I-03): planted defects present; L0 sees only the undefined citation; real
compile ~4 pages."""

import json
import shutil
import subprocess

import pytest

from corsi.adapters.benchmark.paper import latex
from corsi.adapters.benchmark.paper.evidence import EvidenceIndex
from corsi.contracts.models import FileChange, SurfaceView
from examples.paper_refinement.src import checks
from tests.support.paths import PROJECT
from tests.unit_tests.examples.paper_refinement.seed_files import case_files as load

SCENARIO = PROJECT / "examples" / "paper_refinement"


DEFECTS = json.loads((SCENARIO / "case-0.defects.json").read_text(encoding="utf-8"))["defects"]


pytestmark = pytest.mark.unit


def test_layout_and_no_private_files_in_target():
    files = load()
    assert {
        "main.tex",
        "refs.bib",
        "evidence/numbers.json",
        "evidence/citations.json",
        "evidence/claims.json",
    } <= set(files)
    assert not any(p.startswith("private/") or "defects" in p for p in files)


def test_planted_defects_present():
    files = load()
    for defect in DEFECTS:
        assert defect["snippet"] in files[defect["path"]].decode(), defect["id"]


def fixed(files):
    out = dict(files)
    intro = out["sections/introduction.tex"].decode()
    intro = intro[: intro.index("Recent work has also")].rstrip() + "\n"
    out["sections/introduction.tex"] = intro.encode()
    concl = out["sections/conclusion.tex"].decode().replace("$1.3\\times$ speedup", "$1.8\\times$ speedup")
    out["sections/conclusion.tex"] = concl.encode()
    return out


def test_l0_sees_only_the_undefined_citation():
    files = load()
    view = SurfaceView("p", files)
    index = EvidenceIndex.from_files(files)
    assert [(v.kind, v.value) for v in checks._citation_violations(view, index, "refs.bib")] == [
        ("citation_undefined", "zhang2024prune")
    ]
    empty = SurfaceView("e", {"main.tex": b""})
    assert checks._check_numbers(empty, view, index) == []  # every number in case-0 is whitelisted
    assert checks._figure_violations(view) == []
    assert checks._check_structure(view, view, "main.tex") == []
    # the planted abstract/conclusion mismatch uses whitelisted numbers: only a Judge can catch it
    assert not [d for d in DEFECTS if d["l0_detects"] and d["kind"] != "citation_undefined"]


def test_fix_passes_l0_and_new_number_is_rejected():
    parent, cand = load(), fixed(load())
    diff = tuple(FileChange(p, "modified") for p in cand if cand[p] != parent[p])
    d = checks.check_artifact(SurfaceView("p", parent), SurfaceView("c", cand), diff, None, None, compile_latex=False)
    assert d.accepted, d.reason
    assert json.loads(d.reason)["diff_ratio"] < 0.05
    bad = dict(cand, **{"sections/conclusion.tex": cand["sections/conclusion.tex"].replace(b"1.8", b"2.1")})
    d = checks.check_artifact(
        SurfaceView("p", parent),
        SurfaceView("c", bad),
        (FileChange("sections/conclusion.tex", "modified"),),
        None,
        None,
        compile_latex=False,
    )
    assert not d.accepted and json.loads(d.reason)["stage"] == "numbers"


def _image_ready():
    from pathlib import Path

    docker = shutil.which("docker")
    if docker is None:
        return False
    return (
        subprocess.run(
            [str(Path(docker).absolute()), "image", "inspect", "paper-tex:min"],
            capture_output=True,
        ).returncode
        == 0
    )


def _write(files, root):
    for p, b in files.items():
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_bytes(b)
    return root


@pytest.mark.skipif(not _image_ready(), reason="paper-tex:min docker image not built")
def test_case0_compiles(tmp_path):
    r = latex.build(
        _write(load(), tmp_path / "orig"),
        image="paper-tex:min",
        timeout=180,
        cache_dir=tmp_path / "c",
    )
    assert r.ok and 3 <= r.pages <= 5 and r.undefined_citations == ["zhang2024prune"], r.log_tail
    assert r.undefined_refs == []
    r = latex.build(
        _write(fixed(load()), tmp_path / "fixed"),
        image="paper-tex:min",
        timeout=180,
        cache_dir=tmp_path / "c",
    )
    assert r.ok and r.undefined_citations == [] and r.undefined_refs == [], r.log_tail
