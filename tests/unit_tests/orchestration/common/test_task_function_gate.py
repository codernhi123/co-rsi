# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The task function filter publishes the Paper artifact decision."""

from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("change_bibliography", [False, True])
def test_task_filter_reports_frozen_bibliography(change_bibliography, tmp_path):
    from corsi.orchestration.operator.filter.task_function import TaskFunctionFilter
    from tests.support.paths import PROJECT

    root = PROJECT / "examples/paper_refinement/seed"
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    parent = SimpleNamespace(files=files)
    child = SimpleNamespace(files=dict(files))
    if change_bibliography:
        child.files["refs.bib"] += b"\n% changed"
    parameters = dict(compile_latex=False, cache_dir=str(tmp_path))
    generic = TaskFunctionFilter(dict(module="examples.paper_refinement.src.checks", name="check_artifact"), parameters)
    import json

    decision = generic.check(parent, child, [], {}, None)
    report = json.loads(decision.reason)
    assert decision.accepted is not change_bibliography
    assert report["stage"] == ("surface" if change_bibliography else "passed")
    assert report["failures"] == (["surface: refs.bib differs from parent"] if change_bibliography else [])
