from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_prepare_hybrid_workspace_bfcl_v3_validates_all_recipes(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from tests.acceptance.hybrid_coevolution.prepare_hybrid_workspace import main

    ws_dir = tmp_path / "ws_bfcl"
    pool_path = tmp_path / "missing-pool.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prepare_hybrid_workspace.py",
            "--work-dir",
            str(ws_dir),
            "--benchmark",
            "bfcl_v3_multi_turn",
            "--strategy",
            "p2",
            "--pool-path",
            str(pool_path),
            "--cache-root",
            str(tmp_path / "cache"),
            "--offline",
            "--mock-datasets-for-validation",
            "--validate-recipes",
        ],
    )
    main()
    output = capsys.readouterr().out
    manifest = json.loads((ws_dir / "ablation_manifest.json").read_text(encoding="utf-8"))
    assert manifest["benchmark"] == "bfcl_v3_multi_turn"
    assert set(manifest["recipes"]) == {
        "G0_NO_JEV",
        "G0",
        "G1",
        "G2",
        "G3",
        "G3_SMOKE",
        "G4",
        "G4_ROUTER",
    }
    for group, path in manifest["recipes"].items():
        assert Path(path).is_file()
        assert f"[VALIDATED] {group}: {path} " in output
