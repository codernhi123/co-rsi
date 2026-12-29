# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Committed Filter recovery across changes to imported implementation code."""

import os
import shutil
import subprocess
import sys
from importlib import import_module
from pathlib import Path

import pytest

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe
from corsi.kernel.state.journal import Journal
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard
from corsi.substrate.storage.archive import Archive
from tests.support.paths import PROJECT

pytestmark = pytest.mark.replay_e2e


class SourceChangeResourceGuard(ResourceGuard):
    """Exercise an externally defined binding with the current resource guard."""

    execution_mode = "subprocess"


def prior_operator_dispatches(archive, stages):
    prefixes = tuple(f"attempt-0:{stage}:{phase}:" for stage in stages for phase in ("start", "execution"))
    return [
        row
        for row in archive.query(kind="runtime_recorded")
        if row["event"]["metadata"].get("key", "").startswith(prefixes)
    ]


@pytest.mark.usefixtures("direct_evaluation")
def test_resume_reuses_filter_across_source_changes(recipe_config, tmp_path):
    filter_module = "tests.system_tests.kernel.recovery.test_source_change"
    recipe_config["orchestrator"]["operators"]["filter"] = {
        "module": filter_module,
        "name": "SourceChangeResourceGuard",
        "config": {"backend": "jiuwenswarm"},
    }
    recipe_config["target"]["include"].append("agent.yaml")
    recipe_config["scope"]["readonly"] = ["agent.yaml"]
    (tmp_path / "seed/agent.yaml").write_text("mode: agent.work.normal\ntools: []\nskills: []\n")
    directory = tmp_path / "run"
    stages = ("select", "rollout", "diagnose", "optimize", "filter")
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=directory) as run:

        def interrupt(label):
            if label == "filter:committed":
                raise RuntimeError("interrupt after screening")

        run._kernel.checkpoint = interrupt
        with pytest.raises(RuntimeError, match="interrupt after screening"):
            run.run()
        root = run.root_id
        candidate = run.candidates()[1]["snapshot_id"]
        keys = ["attempt-0:filter", "attempt-0:filter:deadline"]
        keys.extend(f"call:attempt-0:{stage}:identity" for stage in stages)
        saved_calls = {key: run._kernel.journal.get(key) for key in keys}
        assert all(value is not None for value in saved_calls.values())
        dispatches = prior_operator_dispatches(run._kernel.archive, stages)
        assert any(":filter:start:" in row["event"]["metadata"]["key"] for row in dispatches)
        evaluations = run._kernel.archive.query(kind="evaluation_recorded")
        run_id = run.run_id
        snapshots = run._kernel.snapshots
        assert run._kernel.journal.get("call:attempt-0:gate:identity") is None
    model_log = (tmp_path / "model.jsonl").read_bytes()

    overlay = tmp_path / "overlay"
    changed_files = []
    for changed in (
        filter_module,
        "corsi.orchestration.operator.filter.resource_guard",
        "corsi.harness.jiuwenswarm",
    ):
        package_name = changed.split(".")[0]
        package = Path(import_module(package_name).__file__).parent
        if not (overlay / package_name).exists():
            shutil.copytree(package, overlay / package_name, ignore=shutil.ignore_patterns("__pycache__"))
        original = Path(import_module(changed).__file__)
        modified = overlay / package_name / original.relative_to(package)
        modified.write_bytes(original.read_bytes() + b"\n_SOURCE_CHANGE_MARKER = __name__\n")
        changed_files.extend((changed, str(modified)))
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from importlib import import_module
from pathlib import Path
import sys

from corsi.kernel.assembly import resume_run

directory, *changed_files = sys.argv[1:]
for module, modified in zip(changed_files[::2], changed_files[1::2], strict=True):
    loaded = import_module(module)
    assert Path(loaded.__file__).resolve() == Path(modified).resolve()
    assert loaded._SOURCE_CHANGE_MARKER == module
with resume_run(Path(directory)) as run:
    assert run.run()["reason"] == "attempt_limit"
""",
            str(directory),
            *changed_files,
        ],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (overlay, PROJECT)))),
        check=True,
    )
    archive = Archive(directory, run_id, snapshots={run_id: snapshots}, read_only=True)
    journal = Journal(archive)
    assert {key: journal.get(key) for key in keys} == saved_calls
    assert prior_operator_dispatches(archive, stages) == dispatches
    current = archive.query(kind="evaluation_recorded")
    assert current[: len(evaluations)] == evaluations
    assert [
        (row["event"]["evaluation_id"], row["event"]["purpose"], row["event"]["snapshot"]["snapshot_id"])
        for row in current[len(evaluations) :]
    ] == [
        ("attempt-0:parent-val", "val", root),
        ("attempt-0:candidate-val", "val", candidate),
    ]
    assert journal.get("call:attempt-0:gate:identity") is not None
    assert journal.get("call:attempt-0:gate:terminal") is not None
    assert journal.get("attempt-0:gate:start:1") is None
    assert (tmp_path / "model.jsonl").read_bytes() == model_log
