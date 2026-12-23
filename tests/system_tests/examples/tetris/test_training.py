# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the Tetris case training entry point with PyTorch."""

import json
from argparse import Namespace

import pytest

from tests.support.paths import PROJECT

pytestmark = pytest.mark.live_env


@pytest.mark.parametrize("mode", ["distill", "self-play"])
def test_tetris_training_rejects_missing_feature_rows(mode, tmp_path, monkeypatch):
    pytest.importorskip("torch")
    import shutil

    arena = tmp_path / "context/tools/tetris_arena"
    formal = PROJECT / "corsi/adapters/benchmark/games/tetris/context/tools"
    case = PROJECT / "examples/tetris_group/seed/context/tools"
    shutil.copytree(formal / "tetris_arena", arena)
    shutil.copytree(formal / "tetris_battle", arena.parent / "tetris_battle")
    shutil.copytree(case / "tetris_arena", arena, dirs_exist_ok=True)
    monkeypatch.syspath_prepend(str(arena))
    import learning

    args = Namespace(
        mode=mode,
        output=tmp_path / "output",
        policy=tmp_path / "policy.mjs",
        engine=tmp_path / "engine.mjs",
        teacher=tmp_path / "policy.mjs" if mode == "distill" else None,
        opponents=[],
        checkpoint=None,
        episodes=1,
        epochs=1,
        threads=1,
        seed=1,
    )
    args.policy.write_text("export function decide() { return 0; }")
    args.engine.write_text("")
    decisions = [{"player": "p0", "index": 0}, {"player": "p0", "index": 0}]
    game = {
        "invalid": [],
        "decisions": decisions,
        "record": {"durationTicks": 6, "result": {"winnerId": "p0"}},
        "eliminations": {f"p{i}": i if i else None for i in range(6)},
    }

    def features_for_one_decision(actual_decisions):
        assert actual_decisions == decisions
        return [[[0.0] * 7]]

    monkeypatch.setattr(learning, "match", lambda *_: game)
    monkeypatch.setattr(learning, "feature_rows", features_for_one_decision)

    with pytest.raises(ValueError, match="zip.*longer"):
        learning.execute(args)

    report = json.loads((args.output / "report.json").read_text())
    assert report["complete"] is False
    assert report["losses"] == []
    assert not (args.output / "dataset.json").exists()
