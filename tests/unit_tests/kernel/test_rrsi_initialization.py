# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public initialization freezes RRSI bindings and reads legacy identities."""

import importlib
import json
import time
from copy import deepcopy
from pathlib import Path

import pytest

from corsi.kernel import assembly
from corsi.kernel.assembly import RunConflict, create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.kernel.state.journal import Journal
from tests.unit_tests.algorithm.rrsi.rrsi_recipe import recipe


def move_source(tmp_path, monkeypatch, module_name):
    module = importlib.import_module(module_name)
    original = Path(module.__file__)
    replacement = tmp_path / (original.stem + "-changed.py")
    replacement.write_bytes(original.read_bytes() + b"\n# alternate source contents\n")
    monkeypatch.setattr(module, "__file__", str(replacement))


@pytest.mark.usefixtures("local_component_checks")
def test_rrsi_initialization_freezes_bindings_across_source_changes(tmp_path, monkeypatch):
    directory = tmp_path / "run"
    value = recipe(tmp_path, attempts=2)
    resolved = normalize_recipe(value, base_dir=tmp_path)
    original_put = Journal.put

    def change_after_prepare(self, key, value):
        saved = original_put(self, key, value)
        if key == "recipe:prepared":
            move_source(tmp_path, preparation, "corsi.algorithm.rrsi.operators._rrsi")
        return saved

    identity_path = directory / assembly.recipe_identity_path()
    with monkeypatch.context() as preparation:
        preparation.setattr(Journal, "put", change_after_prepare)
        with create_run(resolved, run_dir=directory) as run:
            assert (tmp_path / "_rrsi-changed.py").is_file()
            assert run._kernel.journal.get("run") is None
            assert run.orchestrator_use == "rrsi"
            before = identity_path.read_bytes()
            saved = json.loads(before)
            assert saved["config"]["orchestrator"] == resolved.config["orchestrator"]
            assert saved["implementations"] == resolved.implementations
            assert "orchestrator_implementation" not in saved
            assert all("source_sha256" not in binding for binding in saved["implementations"].values())

    for module_name in ("corsi.algorithm.rrsi.operators._rrsi", "corsi.algorithm.rrsi.orchestrator"):  # test-lint: allow-loop (sequential resume checks against single initialized run)
        with monkeypatch.context() as source_change:
            move_source(tmp_path, source_change, module_name)
            with resume_run(directory) as run:
                assert run._kernel.journal.get("recipe:identity") == saved
                assert run._kernel.journal.get("run") is None
        assert identity_path.read_bytes() == before

    changed = deepcopy(value)
    changed["orchestrator"]["config"]["stall_window"] = 2
    assert changed["orchestrator"]["config"] != value["orchestrator"]["config"]
    with pytest.raises(RunConflict, match="orchestrator.config.stall_window"):
        with resume_run(directory, recipe=normalize_recipe(changed, base_dir=tmp_path)):
            pytest.fail("A changed RRSI policy configuration must not resume")
    assert identity_path.read_bytes() == before
    assert not (tmp_path / "worker.jsonl").exists()


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize("legacy_digests", [False, True], ids=["without-digests", "with-digests"])
def test_rrsi_legacy_initialization_preserves_original_identity(tmp_path, legacy_digests):
    resolved = normalize_recipe(recipe(tmp_path, attempts=2), base_dir=tmp_path)
    directory = tmp_path / "run"
    (directory / "runtime").mkdir(parents=True)
    started = time.time()
    expected = dict(
        run_id="legacy-rrsi-initialization",
        config=resolved.config,
        implementations=resolved.implementations,
        started_at=started,
        deadline=started + 180,
        expected_root=assembly._source_snapshot(resolved.config["target"]).snapshot_id,
    )
    legacy = deepcopy(expected)
    if legacy_digests:
        legacy["orchestrator_implementation"] = dict(policy="1" * 64, controller="2" * 64)
        for binding in legacy["implementations"].values():
            binding["source_sha256"] = "3" * 64
    identity_path = directory / assembly.recipe_identity_path()
    before = json.dumps(legacy).encode()
    identity_path.write_bytes(before)
    with resume_run(directory) as run:
        assert run._kernel.journal.get("recipe:identity") == expected
        assert run._kernel.journal.get("run") is None
        assert run.root_id == expected["expected_root"]
    assert identity_path.read_bytes() == before
    assert not (tmp_path / "worker.jsonl").exists()
