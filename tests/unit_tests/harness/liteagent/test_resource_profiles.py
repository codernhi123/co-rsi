# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Supported LiteAgent profiles publish the files advertised to the planner."""

import asyncio

import pytest

from corsi.harness.liteagent import benchmark_files, materialize_benchmark
from corsi.harness.liteagent.runtime.process import execute_candidate


@pytest.mark.parametrize("profile", ["text", "benchmark-evolution"])
def test_profile_inventory_matches_materialized_files(tmp_path, profile):
    root = materialize_benchmark(tmp_path / "candidate", profile=profile)
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    assert actual == set(benchmark_files(profile))


@pytest.mark.parametrize("has_layout_marker", [True])
def test_isolated_entry_uses_snapshot_import_layout(tmp_path, has_layout_marker):
    root = materialize_benchmark(tmp_path / "candidate")
    if not has_layout_marker:
        (root / "runtime-layout.txt").unlink()
    working = tmp_path / "working"
    working.mkdir()
    (working / "candidate_root_helper.py").write_text("value = 'working'\n")
    (root / "candidate_root_helper.py").write_text("value = 'legacy'\n")
    (root / "runtime/helper.py").write_text("value = 'package'\n")
    (root / "runtime/agent.py").write_text(
        "import sys\n"
        "from importlib.util import find_spec\n"
        "from .helper import value\n"
        "async def run(question, emit, **kwargs):\n"
        "    assert sys.flags.isolated and sys.flags.dont_write_bytecode\n"
        "    assert 'corsi.harness.components' in sys.modules\n"
        "    assert find_spec('candidate_root_helper') is None\n"
        """    print('{"event":{"kind":"log_must_not_become_event"}}', flush=True)
    emit({"kind": "run_end"})
    return dict(stop_reason="completed", answer=f"{value}:{question}", messages=[], turns=0)
"""
    )
    events = []
    result = asyncio.run(
        execute_candidate(
            root,
            "snapshot question",
            working,
            {"timeout": 30},
            model_address="http://localhost",
            task_token="test-token",
            on_event=events.append,
        )
    )
    assert result.error_message is None
    assert result.output == "package:snapshot question"
    assert result.trace_events == events == [{"kind": "run_end"}]
