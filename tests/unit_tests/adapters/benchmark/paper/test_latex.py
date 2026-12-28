# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""latex.build: cache by tree+image digest, timeouts not cached, sandboxed docker argv."""

from pathlib import Path

import pytest

from corsi.adapters.benchmark.paper import latex

LOG = (
    "LaTeX Warning: Reference `fig:x' on page 1 undefined on input line 3.\n"
    "Package natbib Warning: Citation `a,b' on page 2 undefined on input line 9.\n"
    "! Missing $ inserted.\nOutput written on main.pdf (4 pages, 1234 bytes).\n"
)


pytestmark = pytest.mark.unit


class Runner:
    def __init__(self, code=0, timed_out=False, security='["name=seccomp,profile=builtin"]'):
        self.code, self.timed_out, self.security, self.runs = code, timed_out, security, []

    def __call__(self, argv, *, timeout):
        if argv[1] == "image":
            return dict(code=0, stdout="sha256:img\n", stderr="", timed_out=False)
        if argv[1] == "info":
            return dict(code=0, stdout=self.security, stderr="", timed_out=False)
        self.runs.append(argv)
        source = argv[argv.index("--mount") + 1].removeprefix("type=bind,source=").removesuffix(",target=/work")
        work = Path(source)
        (work / "main.log").write_text(LOG)
        (work / "chktex.txt").write_text("Warning 24 in main.tex line 1\n\n")
        if self.code == 0 and not self.timed_out:
            (work / "main.pdf").write_bytes(b"%PDF-1.5")
        return dict(code=self.code, stdout="", stderr="", timed_out=self.timed_out)


@pytest.fixture
def src(tmp_path):
    d = tmp_path / "src"
    d.mkdir()
    (d / "main.tex").write_text("x")
    return d


def test_docker_argv_is_sandboxed(tmp_path):
    argv = latex.docker_argv("img", tmp_path, "main.tex", user="1000:1000")
    expected_flags = {
        "--network": "none",
        "--cap-drop": "ALL",
        "--security-opt": "no-new-privileges",
    }
    assert {flag: argv[argv.index(flag) + 1] for flag in expected_flags} == expected_flags
    assert "-no-shell-escape" in argv[-1] and "--rm" in argv
    assert argv[argv.index("--user") + 1] == "1000:1000"


def test_build_caches_and_does_not_touch_source(src, tmp_path):
    r = Runner()
    first = latex.build(src, image="img", timeout=5, cache_dir=tmp_path / "c", runner=r)
    assert first.ok and not first.cached and first.pages == 4 and Path(first.pdf_path).read_bytes() == b"%PDF-1.5"
    assert first.chktex_warnings == ["Warning 24 in main.tex line 1"] and first.undefined_citations == ["a", "b"]
    assert sorted(p.name for p in src.iterdir()) == ["main.tex"]
    again = latex.build(src, image="img", timeout=5, cache_dir=tmp_path / "c", runner=r)
    assert again.cached and again.key == first.key and len(r.runs) == 1
    (src / "main.tex").write_text("y")
    assert not latex.build(src, image="img", timeout=5, cache_dir=tmp_path / "c", runner=r).cached


def test_failures_and_timeouts(src, tmp_path):
    bad = latex.build(src, image="img", timeout=5, cache_dir=tmp_path / "c", runner=Runner(code=12))
    assert not bad.ok and bad.pdf_path is None and bad.errors == ["! Missing $ inserted."]
    r = Runner(timed_out=True)
    slow = latex.build(src, image="img", timeout=5, cache_dir=tmp_path / "t", runner=r)
    assert slow.timed_out and not slow.ok
    latex.build(src, image="img", timeout=5, cache_dir=tmp_path / "t", runner=r)
    assert len(r.runs) == 2  # timeouts are not pinned in the cache


def test_missing_image_is_a_clear_error(src, tmp_path):
    def runner(argv, *, timeout):
        return dict(code=1, stdout="", stderr="no such image", timed_out=False)

    with pytest.raises(RuntimeError, match="is not available; build or pull the LaTeX compiler image first"):
        latex.build(src, image="nope", timeout=5, cache_dir=tmp_path, runner=runner)
