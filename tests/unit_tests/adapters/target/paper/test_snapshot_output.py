# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Flattening and result identity for the Paper snapshot target."""

import pytest

from corsi.adapters.benchmark.paper.document import assemble, includes
from corsi.adapters.target.paper import PaperSnapshotTarget
from corsi.contracts.models import FileState
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.unit_tests.adapters.benchmark.paper.prepared_run import make_paper_run
from tests.unit_tests.examples.paper_refinement.seed_files import case_files

SECTIONS = [f"sections/{n}.tex" for n in ("introduction", "related", "method", "experiments", "conclusion")]


pytestmark = pytest.mark.unit


@pytest.fixture
def run(tmp_path):
    return make_paper_run(tmp_path)


def test_includes_and_assemble_flatten_without_file_names():
    files = case_files()
    assert includes(files) == SECTIONS
    doc = assemble(files)
    assert doc.startswith("\\title{Norm-Guided Token Pruning")
    assert "\\input" not in doc and "\\bibliography" not in doc and "\\maketitle" not in doc
    assert "sections/" not in doc and "\\usepackage" not in doc
    assert "Recent work has also" in doc  # section bodies are expanded inline


def test_target_reports_identity_or_failure(run):
    target = PaperSnapshotTarget(run["dir"])
    task = run["tasks"]["gate:paper"]
    out = target.execute(run["root"].snapshot_id, task, timeout=30)
    assert out["status"] == "completed"
    assert out["output"] == dict(
        snapshot_id=run["root"].snapshot_id,
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
    )
    assert target.execute("0" * 64, task, timeout=30)["status"] == "failed"
    store = SnapshotStore(run["dir"], FileRules(lambda _: True, "test"))
    bare = store.save(build_snapshot({"other.tex": FileState(b"x")}))
    out = PaperSnapshotTarget(run["dir"]).execute(bare.snapshot_id, task, timeout=30)
    assert out["status"] == "failed" and "main.tex" in out["reason"]
