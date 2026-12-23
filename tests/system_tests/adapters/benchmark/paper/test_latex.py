# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build an actual paper in the local sandboxed TeX image."""

import shutil
import subprocess

import pytest

from corsi.adapters.benchmark.paper import latex

pytestmark = pytest.mark.live_env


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


@pytest.mark.skipif(not _image_ready(), reason="paper-tex:min docker image not built")
def test_real_docker_build(tmp_path):  # PAPER-V01 / V04 docker half
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}Hi \\cite{ghost} \\ref{nope}."
        "\\bibliographystyle{plain}\\bibliography{refs}\\end{document}\n"
    )
    (src / "refs.bib").write_text("@article{real, title={T}, author={A}, journal={J}, year={2020}}\n")
    r = latex.build(src, image="paper-tex:min", timeout=120, cache_dir=tmp_path / "c")
    assert r.ok and r.pages == 1 and r.undefined_citations == ["ghost"] and r.undefined_refs == ["nope"], r.log_tail
    (src / "main.tex").write_text("\\documentclass{article}\\begin{document}\\badmacro\\end{document}\n")
    r = latex.build(src, image="paper-tex:min", timeout=120, cache_dir=tmp_path / "c")
    assert not r.ok and any("Undefined control sequence" in e for e in r.errors)
    (src / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}\\immediate\\write18{touch pwned}ok\\end{document}\n"
    )
    r = latex.build(src, image="paper-tex:min", timeout=120, cache_dir=tmp_path / "c")
    assert r.ok and "runsystem(touch pwned)...disabled" in r.log_tail, r.log_tail
